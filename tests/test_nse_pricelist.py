"""Tests for the NSE daily price-list parser.

Every fixture line below is copied verbatim from tesseract's output for the real list
dated 11-NOV-26, OCR noise included. Inventing clean input would test a scan that does
not exist: the mangled ISINs, the comma-for-decimal and the split volume column are the
actual conditions this parser has to survive.
"""
import unittest

from nse_scraper.nse_pricelist import (
    INDEX_ORDER,
    normalise_company,
    out_of_scope_reason,
    parse_index_block,
    parse_line,
    parse_pricelist,
    resolve_ticker,
    to_number,
    validate,
)

# Verbatim OCR, 11-NOV-26.
KCB = "101.00 35.00 KCB Group Plc Ord 1.00 KE0000000315 91.00 89.50 89.75 89.75 768,131"
# Volume split into two tokens by the scan: "166 895".
EQTY = (
    "109.00 41.20 Equity Group Holdings Plc Ord 0.50 KE0000000554 "
    "100.00 99.00 99.50 99.25 166 895"
)
# ISIN mangled past any digit-confusion allow-list ("oovo"), comma used as a decimal.
DTB = (
    "198.50 66.00 Diamond Trust Bank Kenya Ltd Ord 4.00 KEoovo000158 "
    "190,00 186.50 187.75 188.00 15,603"
)
# Dropped decimal points: the day's low 1.36 read as 136, previous 1.34 as 134.
NBV = (
    "5.00 114 Nairobi Business Ventures Ple Ord. 0.50sue KE5000000090 "
    "1.47 136 1.40 134 65,574"
)
# Suspended: a status flag and only two numbers, so no day's range at all.
DEACONS = "0.45 0.45 Deacons (East Africa) Ple Ord 2.50 KE5000005438 s 0.45 0.45"
LEGEND = "Low: The lowest transaction price inthe last 12 months"
DISCLAIMER = "| DISCLAIMER: Utmost care has been taken in the preparation of this report."


class TestToNumber(unittest.TestCase):
    def test_thousands_separator_is_removed(self):
        self.assertEqual(to_number("768,131"), 768131.0)

    def test_comma_with_two_digits_is_a_decimal_point(self):
        """The scan renders 554.00 as 554,00. Reading it as 55400 is a 100x error."""
        self.assertEqual(to_number("554,00"), 554.0)
        self.assertEqual(to_number("23,35"), 23.35)

    def test_a_letter_in_the_number_is_not_a_number(self):
        """OCR reads 1,741 as L741. Guessing at it would invent a price."""
        self.assertIsNone(to_number("L741"))

    def test_spaces_inside_a_number_are_closed_up(self):
        self.assertEqual(to_number("166 895"), 166895.0)


class TestParseLine(unittest.TestCase):
    def test_a_clean_row(self):
        row = parse_line(KCB)
        self.assertEqual(row.name, "KCB Group Plc Ord 1.00")
        self.assertEqual((row.wk52_high, row.wk52_low), (101.0, 35.0))
        self.assertEqual((row.high, row.low, row.vwap), (91.0, 89.5, 89.75))
        self.assertEqual(row.previous, 89.75)
        self.assertEqual(row.volume, 768131.0)

    def test_a_split_volume_does_not_shift_the_price_columns(self):
        """Anchoring on the ISIN rather than counting back from the end.

        With a "last five tokens" rule, "166 895" makes 99.25 look like the volume and
        every price shifts one column left - silently, with plausible numbers.
        """
        row = parse_line(EQTY)
        self.assertEqual(row.previous, 99.25)
        self.assertEqual(row.volume, 166895.0)

    def test_a_stray_letter_before_the_isin_still_anchors_the_row(self):
        """The 2026-01 to 2026-07 scans routinely prefix the ISIN with a letter.

        "kKE2000002192". Demanding exactly twelve characters dropped those rows without
        a word, so on the 2026-04-15 list British American Tobacco, Britam, Bamburi and
        Carbacid all looked absent when they are plainly printed on it - about a tenth
        of the instruments, every day of the backfill period.
        """
        row = parse_line(
            "13.40 5.92 Britam Holdings Plc Ord 0.10 kKE2000002192 "
            "12.40 12.10 12.15 12.15 20,932"
        )
        self.assertIsNotNone(row)
        self.assertEqual(row.name, "Britam Holdings Plc Ord 0.10")
        self.assertEqual(row.previous, 12.15)
        self.assertEqual(row.volume, 20932.0)

    def test_a_trading_status_flag_between_the_isin_and_the_prices(self):
        """"ed" for ex-dividend sits where a number is expected and must be stepped over."""
        row = parse_line(
            "629.00 345.00 British American Tobacco Kenya Plc Ord 10.00 kKE0000000075 ed "
            "574.00 568.00 570.00 570.00 3,881"
        )
        self.assertIsNotNone(row)
        self.assertEqual((row.high, row.low, row.vwap, row.previous), (574.0, 568.0, 570.0, 570.0))

    def test_a_badly_mangled_isin_still_anchors_the_row(self):
        row = parse_line(DTB)
        self.assertEqual(row.name, "Diamond Trust Bank Kenya Ltd Ord 4.00")
        self.assertEqual(row.high, 190.0)  # "190,00"
        self.assertEqual(row.previous, 188.0)

    def test_a_suspended_row_without_a_day_range_is_not_a_row(self):
        self.assertIsNone(parse_line(DEACONS))

    def test_legend_and_disclaimer_lines_are_not_rows(self):
        self.assertIsNone(parse_line(LEGEND))
        self.assertIsNone(parse_line(DISCLAIMER))


class TestValidate(unittest.TestCase):
    def test_a_sound_row_passes(self):
        self.assertIsNone(validate(parse_line(KCB)))

    def test_a_dropped_decimal_point_is_refused(self):
        """1.36 read as 136 cannot sit inside a 1.40-1.47 day range.

        This is the check that makes OCR safe to store: the error is loud instead of
        becoming a hundredfold-wrong close price.
        """
        reason = validate(parse_line(NBV))
        self.assertIsNotNone(reason)
        self.assertIn("136", reason)

    def test_a_close_outside_its_own_52_week_band_is_refused(self):
        row = parse_line(KCB)
        row.previous = 4200.0  # a misread, not a move
        self.assertIn("52-week band", validate(row))

    def test_a_vwap_outside_the_day_range_is_refused(self):
        row = parse_line(KCB)
        row.vwap = 427.5
        self.assertIn("outside the day's range", validate(row))

    def test_a_row_that_lost_its_volume_column_is_refused(self):
        """Four numbers after the ISIN where the list prints five.

        On the 29-JUN-26 list Africa Mega Agricorp reads
        "111.75 105.00 111.25 35" - one short. Read left to right, PREVIOUS becomes 35
        on a share that closed at 110.75 the session before and 111.25 the session
        after. Every other check passes: 35 sits inside the 10.40-125.00 year band and
        the day's own range is self-consistent. Only the missing column gives it away.
        """
        row = parse_line(
            "125.00 10.40 Africa Mega Agricorp Plc Ord 5.00sme KE0000000331 "
            "111.75 105.00 111.25 35"
        )
        self.assertEqual(row.previous, 35.0)
        self.assertIsNone(row.volume)
        self.assertIn("volume column is missing", validate(row))

    def test_the_same_row_with_all_five_numbers_passes(self):
        """The 30-JUN-26 printing of the line above, which OCR read intact."""
        row = parse_line(
            "125.00 10.40 Africa Mega Agricorp Plc Ord 5.00sme KE0000000331 "
            "111.75 108.25 111.25 111.25 112"
        )
        self.assertEqual((row.previous, row.volume), (111.25, 112.0))
        self.assertIsNone(validate(row))


class TestResolveTicker(unittest.TestCase):
    """The list prints company names; stock_observations keys on tickers."""

    UNIVERSE = {
        "KCB": "KCB Group Plc",
        "CGEN": "Car and General (K) Ltd",
        "COOP": "Co-operative Bank of Kenya Ltd",
        "CIC": "CIC Insurance Group Ltd",
        "TPSE": "TPS Eastern Africa (Serena) Ltd",
        "CTUM": "Centum Investment Company Plc",
        "ICDC": "Centum Investment",
    }

    def resolve(self, printed):
        return resolve_ticker(printed, self.UNIVERSE)

    def test_the_share_class_is_not_part_of_the_name(self):
        self.assertEqual(self.resolve("KCB Group Plc Ord 1.00"), "KCB")

    def test_ampersand_matches_the_word_and(self):
        """The exchange prints "Car & General", the master "Car and General"."""
        self.assertEqual(self.resolve("Car & General (K) Ltd Ord 5.00"), "CGEN")

    def test_a_leading_the_is_ignored(self):
        self.assertEqual(
            self.resolve("The Co-operative Bank of Kenya Ltd Ord 1.00"), "COOP"
        )

    def test_the_corporate_form_need_not_agree(self):
        """The list prints CIC as Plc - and the scan as "Ple" - the master holds Ltd."""
        self.assertEqual(self.resolve("CIC Insurance Group Ple Ord.1.00"), "CIC")

    def test_the_master_may_hold_the_longer_name(self):
        """"TPS Eastern Africa" on the list, "(Serena)" only in the master."""
        self.assertEqual(self.resolve("TPS Eastern Africa Ltd Ord 1.00"), "TPSE")

    def test_an_unknown_company_resolves_to_nothing(self):
        self.assertIsNone(self.resolve("Some Unlisted Holdings Plc Ord 1.00"))

    def test_two_equally_good_candidates_resolve_to_nothing(self):
        """Guessing would put a real price against the wrong instrument."""
        self.assertIsNone(
            resolve_ticker(
                "Example Holdings Plc Ord 1.00",
                {"AAA": "Example Holdings Plc", "BBB": "Example Holdings Ltd"},
            )
        )

    def test_an_alias_outranks_an_ambiguous_master(self):
        """CTUM and ICDC both carry "Centum Investment" and both are active ordinary
        lines, so token matching cannot separate them and would refuse the row. The
        alias is how that is settled - explicitly, and visible in review.
        """
        ambiguous = {"CTUM": "Centum Investment Company Plc", "ICDC": "Centum Investment"}
        self.assertEqual(resolve_ticker("Centum Investment Co Plc Ord 0.50", ambiguous), "CTUM")

    def test_an_alias_settles_what_the_scan_corrupted(self):
        """The scan reads HF Group as "HFCB Group"; no token match can recover that."""
        self.assertEqual(resolve_ticker("HFCB Group Plc Ord 5.00", self.UNIVERSE), "HFCK")
        self.assertEqual(resolve_ticker("Brita Holdings Ple Ord 0.10", self.UNIVERSE), "BRIT")

    def test_a_rights_line_cannot_absorb_an_ordinary_price(self):
        """Callers pass ordinary lines only; a rights line shares the whole name.

        Included so the constraint is recorded where it is relied upon: with the rights
        line present there is no unique answer, which is why the runner filters on
        instrument_type before it ever gets here.
        """
        with_rights = dict(self.UNIVERSE)
        with_rights["TPSE-R"] = "TPS Eastern Africa (Serena) (Rights)"
        self.assertIsNone(resolve_ticker("TPS Eastern Africa Ltd Ord 1.00", with_rights))


class TestOutOfScope(unittest.TestCase):
    """Lines on the list that are not ordinary equities.

    The exchange's list covers the whole market; stock_observations holds ordinary
    equities. Skipping the rest is correct - reporting it as a resolution failure is
    not, and a count that is never zero stops being read.
    """

    def test_the_two_that_arrive_every_single_day(self):
        self.assertEqual(
            out_of_scope_reason("Wall Street Africa Banking ETF"), "an exchange-traded fund"
        )
        self.assertEqual(
            out_of_scope_reason("Dangote PRP GDR"), "a global depositary receipt"
        )

    def test_a_rights_line_is_caught_despite_the_share_class_split(self):
        """normalise_company drops everything from "Ord" on, taking "Rights" with it.

        So this has to match the printed name, not the normalised tokens - otherwise a
        rights line reaches validation and is refused only by the accident of having a
        degenerate 52-week band.
        """
        self.assertEqual(
            out_of_scope_reason("Express Kenya Plc Ord 5.00 Rights"),
            "a rights line, not the ordinary share",
        )
        self.assertEqual(normalise_company("Express Kenya Plc Ord 5.00 Rights"),
                         ("express", "kenya"))

    def test_a_reit_however_the_scan_hyphenates_it(self):
        self.assertEqual(
            out_of_scope_reason("ILAM Fahari I-REIT Ord 20.00"),
            "a real estate investment trust",
        )

    def test_an_ordinary_equity_is_not_excluded(self):
        for name in (KCB, "Kakuzi Plc Ord.5.00", "Quick Mart Plc Ord.0.20"):
            self.assertIsNone(out_of_scope_reason(name), name)

    def test_a_company_merely_named_for_one_is_not_excluded(self):
        """Word boundaries: a name containing the letters is not the instrument type."""
        self.assertIsNone(out_of_scope_reason("Retfield Holdings Plc Ord 1.00"))


class TestParsePricelist(unittest.TestCase):
    def test_accepted_and_rejected_are_reported_separately(self):
        """A caller must be able to say how much of the scan was unreadable."""
        accepted, rejected = parse_pricelist(
            "\n".join([LEGEND, KCB, EQTY, NBV, DISCLAIMER, DEACONS])
        )
        self.assertEqual([row.name for row in accepted],
                         ["KCB Group Plc Ord 1.00", "Equity Group Holdings Plc Ord 0.50"])
        self.assertEqual(len(rejected), 1)
        self.assertIn("Nairobi Business Ventures", rejected[0][0].name)


if __name__ == "__main__":
    unittest.main()


# Verbatim OCR of the index box on the list dated 02-JAN-26, cropped and read at 600 dpi.
INDEX_BOX = """Up 0.77 points to close at 187.35

Up 1.74 points to close at 3140.93

Up 22.64 points to close at 5119.32
Up 10. 30 points to close at 1975.50
Up 0.73 points to close at 204.38
"""


class TestParseIndexBlock(unittest.TestCase):
    """The index box, which is not an instrument row and cannot be checked like one."""

    def test_the_five_levels_in_printed_order(self):
        levels, reason = parse_index_block(INDEX_BOX)
        self.assertIsNone(reason)
        self.assertEqual([level.ticker for level in levels], list(INDEX_ORDER))
        self.assertEqual([level.close for level in levels],
                         [187.35, 3140.93, 5119.32, 1975.50, 204.38])

    def test_the_implied_previous_is_the_archive_close(self):
        """Why these rows carry the list's own date and not the previous session's.

        Every line on the 02-JAN-26 list reproduces the stored 2025-12-31 close once its
        move is subtracted. The equity rows on the same sheet are the previous session's
        close; the index box is not, and these five numbers are the measurement that
        says so.
        """
        levels, _ = parse_index_block(INDEX_BOX)
        self.assertEqual([level.implied_previous for level in levels],
                         [186.58, 3139.19, 5096.68, 1965.20, 203.65])

    def test_a_space_inside_the_move_is_closed_up(self):
        """"Up 10. 30 points" is one number the scan broke, not ten point three zero."""
        levels, _ = parse_index_block(INDEX_BOX)
        self.assertEqual(levels[3].change, 10.30)

    def test_a_fall_is_signed(self):
        levels, reason = parse_index_block(
            INDEX_BOX.replace("Up 22.64", "Down 22.64")
        )
        self.assertIsNone(reason)
        self.assertEqual(levels[2].change, -22.64)
        self.assertEqual(levels[2].implied_previous, 5141.96)

    def test_four_lines_are_refused_rather_than_stored_shifted(self):
        """A clipped crop is the common failure, and it is silent if you let it through.

        The lines are identified by position, because the headers are white on green and
        OCR reads them unreliably. So a missing line does not cost one index - it moves
        every index below it onto the wrong series.
        """
        clipped = "\n".join(INDEX_BOX.strip().splitlines()[:-1])
        levels, reason = parse_index_block(clipped)
        self.assertEqual(levels, [])
        self.assertIn("found 4 index lines", reason)

    def test_prose_mentioning_an_index_is_not_an_index_block(self):
        levels, reason = parse_index_block(
            "NSE ALL SHARE INDEX (NASI) - 01st Jan 2008 = 100\n"
            "NSE 20-SHARE INDEX - (1966 = 100 )\n"
        )
        self.assertEqual(levels, [])
        self.assertIn("expected 5", reason)
