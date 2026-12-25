"""Tests for the price-list import.

``import_day`` takes OCR text directly, so the storage behaviour is testable without a
network, a PDF or tesseract. The fixture rows are verbatim scan output.
"""
import os
import sqlite3
import tempfile
import time
import unittest
from unittest import mock
from datetime import date

from nse_scraper import nse_pricelist_job
from nse_scraper.db.canonical_schema import CANONICAL_SCHEMA_SQL
from nse_scraper.nse_pricelist_job import (
    CHAIN_UNANCHORED,
    DATA_SOURCE,
    GATE_NAME,
    ImportResult,
    gated_result,
    import_day,
    list_filename,
    list_url,
    locate_index_block,
    ordinary_instruments,
    quality_report,
    write_quality_report,
)

SCAN = "\n".join([
    "NSE Bectrities paILy price List November 11, 2026",
    "101.00 35.00 KCB Group Plc Ord 1.00 KE0000000315 91.00 89.50 89.75 89.75 768,131",
    "109.00 41.20 Equity Group Holdings Plc Ord 0.50 KE0000000554 "
    "100.00 99.00 99.50 99.25 166 895",
    # A dropped decimal: refused, never stored.
    "5.00 114 Nairobi Business Ventures Ple Ord. 0.50sue KE5000000090 "
    "1.47 136 1.40 134 65,574",
    # Not in the instrument master: reported as unresolved.
    "10.00 1.00 Entirely Unknown Holdings Plc Ord 1.00 KE9999999999 "
    "9.00 8.00 8.50 8.25 1,000",
])


class TestListNaming(unittest.TestCase):
    def test_filename_follows_the_exchange(self):
        self.assertEqual(list_filename(date(2026, 11, 11)), "11-NOV-26.pdf")
        self.assertEqual(list_filename(date(2026, 1, 5)), "05-JAN-26.pdf")

    def test_url_is_under_the_dataservices_uploads(self):
        self.assertTrue(
            list_url(date(2026, 11, 11)).endswith(
                "/dataservices/wp-content/uploads/11-NOV-26.pdf"
            )
        )


class TestImportDay(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = os.path.join(self._tmp.name, "store.sqlite3")
        self.cache = os.path.join(self._tmp.name, "cache")
        connection = sqlite3.connect(self.db)
        connection.executescript(CANONICAL_SCHEMA_SQL)
        connection.executemany(
            "INSERT INTO instruments (ticker_symbol, company_name, instrument_type, "
            "created_at, updated_at) VALUES (?,?,?,datetime(),datetime())",
            [
                ("KCB", "KCB Group Plc", "ordinary"),
                ("EQTY", "Equity Group Holdings Plc", "ordinary"),
                ("TPSE", "TPS Eastern Africa (Serena) Ltd", "ordinary"),
                ("TPSE-R", "TPS Eastern Africa (Serena) (Rights)", "rights"),
            ],
        )
        connection.commit()
        connection.close()

    def rows(self):
        connection = sqlite3.connect(self.db)
        try:
            return {
                row[0]: row[1:]
                for row in connection.execute(
                    "SELECT ticker_symbol, trade_date, close_price, day_low, day_high, "
                    "year_low, year_high, volume, data_source FROM stock_observations"
                )
            }
        finally:
            connection.close()

    def test_the_stored_close_is_the_previous_price_column(self):
        """Measured, not chosen: this is the column the existing series matches."""
        import_day(self.db, date(2026, 11, 11), self.cache, ocr_text=SCAN)
        stored = self.rows()["KCB"]
        self.assertEqual(stored[0], "2026-11-11")
        self.assertEqual(stored[1], 89.75)          # close = PREVIOUS
        self.assertEqual((stored[2], stored[3]), (89.5, 91.0))   # day low/high
        self.assertEqual((stored[4], stored[5]), (35.0, 101.0))  # 52-week band
        self.assertEqual(stored[6], 768131)
        self.assertEqual(stored[7], DATA_SOURCE)

    def test_a_row_whose_numbers_failed_validation_is_not_stored(self):
        result = import_day(self.db, date(2026, 11, 11), self.cache, ocr_text=SCAN)
        self.assertNotIn("NBV", self.rows())
        self.assertEqual(result.rows_refused, 1)
        self.assertIn("Nairobi Business Ventures", result.refusals[0])

    def test_an_unknown_company_is_reported_not_guessed(self):
        result = import_day(self.db, date(2026, 11, 11), self.cache, ocr_text=SCAN)
        self.assertEqual(result.rows_unresolved, 1)
        self.assertIn("Entirely Unknown Holdings", result.unresolved[0])
        self.assertEqual(result.inserted, 2)  # KCB and EQTY only

    def test_a_second_run_of_the_same_day_stores_nothing_new(self):
        """Idempotency comes from the UNIQUE (ticker, trade_date) key, not bookkeeping."""
        first = import_day(self.db, date(2026, 11, 11), self.cache, ocr_text=SCAN)
        second = import_day(self.db, date(2026, 11, 11), self.cache, ocr_text=SCAN)
        self.assertEqual(first.inserted, 2)
        self.assertEqual(second.inserted, 0)
        self.assertEqual(second.already_present, 2)

    def test_the_run_declares_how_the_numbers_were_obtained(self):
        import_day(self.db, date(2026, 11, 11), self.cache, ocr_text=SCAN)
        connection = sqlite3.connect(self.db)
        flags = connection.execute(
            "SELECT quality_flags FROM stock_observations WHERE ticker_symbol = 'KCB'"
        ).fetchone()[0]
        connection.close()
        self.assertIn("ocr_extracted", flags)
        self.assertIn("previous_close_as_observation", flags)

    def test_only_ordinary_instruments_are_offered_for_matching(self):
        """A rights line carries its parent's whole name and would make it ambiguous."""
        connection = sqlite3.connect(self.db)
        try:
            universe = ordinary_instruments(connection)
        finally:
            connection.close()
        self.assertIn("TPSE", universe)
        self.assertNotIn("TPSE-R", universe)


class TestReadList(unittest.TestCase):
    """The OCR transcript is cached beside the PDF.

    Rendering and reading a scan is about fifty seconds, and the 2026-01 to 2026-07
    backfill is 147 of them. A scan never changes once published, so re-reading a
    period should not cost the same hours twice.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.pdf = os.path.join(self._tmp.name, "11-NOV-26.pdf")
        with open(self.pdf, "wb") as handle:
            handle.write(b"%PDF-1.4 not really a pdf")
        self.calls = []

    def _ocr(self, path, dpi=600, psm=6):
        self.calls.append(path)
        return "transcribed once"

    def test_the_scan_is_read_once_and_reused(self):
        with mock.patch.object(nse_pricelist_job, "ocr_pdf", self._ocr):
            first = nse_pricelist_job.read_list(self.pdf)
            second = nse_pricelist_job.read_list(self.pdf)
        self.assertEqual(first, "transcribed once")
        self.assertEqual(second, "transcribed once")
        self.assertEqual(len(self.calls), 1, "the second read should have used the cache")

    def test_a_replaced_pdf_is_read_again(self):
        """A transcript older than its scan is not the transcript of that scan."""
        with mock.patch.object(nse_pricelist_job, "ocr_pdf", self._ocr):
            nse_pricelist_job.read_list(self.pdf)
            os.utime(self.pdf, (time.time() + 10, time.time() + 10))
            nse_pricelist_job.read_list(self.pdf)
        self.assertEqual(len(self.calls), 2)


class TestGatedResult(unittest.TestCase):
    """Which day's result the run's verdict comes from.

    The list for day D is published on the afternoon of D and the daily job runs that
    morning, so the last day in the window is normally a 404. Taking it would report
    published: false, which passes - a gate that cannot fail.
    """

    def result(self, day, fetched):
        r = ImportResult(day)
        r.fetched = fetched
        return r

    def test_the_newest_published_day_is_gated_not_the_last_day(self):
        results = [
            self.result(date(2026, 11, 23), True),
            self.result(date(2026, 11, 24), True),
            self.result(date(2026, 11, 25), False),  # not published yet at run time
        ]
        self.assertEqual(gated_result(results).day, date(2026, 11, 24))

    def test_a_weekend_tail_does_not_become_the_verdict(self):
        results = [
            self.result(date(2026, 11, 20), True),   # Friday
            self.result(date(2026, 11, 21), False),  # Saturday
            self.result(date(2026, 11, 22), False),  # Sunday
        ]
        self.assertEqual(gated_result(results).day, date(2026, 11, 20))

    def test_nothing_published_in_the_window_has_no_verdict_to_take(self):
        results = [self.result(date(2026, 11, 21), False), self.result(date(2026, 11, 22), False)]
        self.assertIsNone(gated_result(results))


class TestQualityReport(unittest.TestCase):
    """The verdict scripts/run_daily_job.sh gates the run on.

    This import is now the source of the canonical close, so a failed one has to fail
    the run - otherwise it reads as a quiet day, which is exactly how three weeks of
    no market data went unnoticed.
    """

    def report(self, **attrs):
        result = ImportResult(date(2026, 11, 11))
        for name, value in attrs.items():
            setattr(result, name, value)
        return quality_report(result)

    def test_a_healthy_import_passes(self):
        report = self.report(
            fetched=True, rows_accepted=51, inserted=50, indices_accepted=5
        )
        self.assertTrue(report["quality_ok"])
        self.assertEqual(report["failures"], [])
        self.assertEqual(report["spider"], GATE_NAME)

    def test_a_day_the_exchange_published_nothing_is_not_a_failure(self):
        """No list on a weekend or a public holiday, or the gate cries wolf twice a week."""
        report = self.report(fetched=False)
        self.assertTrue(report["quality_ok"])
        self.assertFalse(report["published"])

    def test_a_thin_read_fails(self):
        """The list carries about 63 names; four means the scan was unreadable."""
        report = self.report(fetched=True, rows_accepted=44, inserted=4, rows_refused=40)
        self.assertFalse(report["quality_ok"])
        self.assertIn("below the minimum", report["failures"][0])

    def test_missing_ocr_tooling_fails_rather_than_passing_quietly(self):
        report = self.report(error="RuntimeError: tesseract is not installed")
        self.assertFalse(report["quality_ok"])
        self.assertIn("tesseract", report["failures"][0])

    def test_rows_already_present_still_count_as_stored(self):
        """A re-run inserts nothing and must not therefore look like a broken read."""
        report = self.report(
            fetched=True, rows_accepted=51, inserted=0, already_present=50,
            indices_accepted=5,
        )
        self.assertTrue(report["quality_ok"])

    def test_a_day_that_read_the_table_but_not_the_index_box_fails(self):
        """The box is the only source of a current index level.

        The dashboard calls a level more than a fortnight old unavailable, so a run that
        stores fifty instruments and no index has to be loud. Passing it would let the
        index series go stale again exactly as quietly as it did the first time.
        """
        report = self.report(
            fetched=True, rows_accepted=51, inserted=50,
            indices_accepted=0, indices_refused=1,
            index_refusals=["found 4 index lines, expected 5"],
        )
        self.assertFalse(report["quality_ok"])
        self.assertIn("no index level stored", report["failures"][0])
        self.assertIn("found 4 index lines", report["failures"][0])

    def test_an_indices_only_run_is_not_failed_by_an_empty_instrument_table(self):
        """--indices-only never reads the instrument rows, so their absence is the point."""
        result = ImportResult(date(2026, 11, 11))
        result.fetched = True
        result.indices_accepted = 5
        report = quality_report(result, indices_only=True)
        self.assertTrue(report["quality_ok"])
        self.assertEqual(report["indices_accepted"], 5)

    def test_the_report_is_written_where_the_shell_and_nse_be_look(self):
        with tempfile.TemporaryDirectory() as stats_dir:
            write_quality_report(
                stats_dir, self.report(fetched=True, inserted=50, indices_accepted=5)
            )
            written = os.listdir(stats_dir)
            self.assertIn("{}-latest.json".format(GATE_NAME), written)
            self.assertTrue(
                any(name.startswith("{}-2".format(GATE_NAME)) for name in written),
                "expected a timestamped report alongside -latest, got {}".format(written),
            )


if __name__ == "__main__":
    unittest.main()


# Verbatim OCR of the index box on the list dated 02-JAN-26.
INDEX_BOX = """Up 0.77 points to close at 187.35
Up 1.74 points to close at 3140.93
Up 22.64 points to close at 5119.32
Up 10.30 points to close at 1975.50
Up 0.73 points to close at 204.38
"""


class TestLocateIndexBlock(unittest.TestCase):
    """Finding the box on the page, which fixed coordinates cannot do.

    It drifts about 70 px down over 2026 as rows are added above it, and on some lists
    the whole page sits 150 px further left, so every offset is taken from the header
    tesseract found.
    """

    @staticmethod
    def word(text, left, top, line, height=11):
        return (text, left, top, height, ("1", "1", str(line)))

    def box(self, extra=()):
        """Word positions read off the real 08-DEC-26 page at 300 dpi."""
        return list(extra) + [
            self.word("NSE", 500, 1157, 10), self.word("ALL", 540, 1157, 10),
            self.word("SHARE", 582, 1157, 10), self.word("INDEX", 640, 1157, 10),
            self.word("BANKING", 516, 1438, 20),
            self.word("SECTOR", 600, 1438, 20),
        ]

    def test_the_header_line_gives_the_left_edge_and_the_top(self):
        found = locate_index_block(self.box())
        self.assertEqual(found, (500, 1157, 1449))

    def test_a_banking_sector_header_above_the_box_is_not_the_bottom(self):
        """The December lists print one in the equities table, at top 983.

        Taking the first "BANKING" on the page put the bottom above the top, and the
        inverted crop read as a day with no index box at all - three of ten sampled days
        failed this way before the anchor was tied to the header line.
        """
        decoy = [self.word("Banking", 664, 983, 5)]
        self.assertEqual(locate_index_block(self.box(decoy)), (500, 1157, 1449))

    def test_a_page_without_the_header_is_not_the_index_page(self):
        self.assertIsNone(locate_index_block([self.word("BANKING", 516, 1438, 1)]))


class TestIndexImport(unittest.TestCase):
    """Storing the index levels, and the chain that is the only check on them."""

    ARCHIVE = {
        "^NASI": 186.58, "^N20I": 3139.19, "^N25I": 5096.68,
        "^N10I": 1965.20, "^NBSI": 203.65,
    }

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = os.path.join(self._tmp.name, "store.sqlite3")
        self.cache = os.path.join(self._tmp.name, "cache")
        connection = sqlite3.connect(self.db)
        connection.executescript(CANONICAL_SCHEMA_SQL)
        connection.executemany(
            "INSERT INTO instruments (ticker_symbol, company_name, instrument_type, "
            "created_at, updated_at) VALUES (?,?,?,datetime(),datetime())",
            [
                ("^NASI", "NSE All-Share Index", "index"),
                ("^N20I", "NSE 20-Share Index", "index"),
                ("^N25I", "NSE 25-Share Index", "index"),
                ("^N10I", "NSE 10-Share Index", "index"),
                ("^NBSI", "NSE Banking Sector Index", "index"),
            ],
        )
        connection.commit()
        connection.close()

    def seed_archive(self, day="2025-12-31"):
        """The last archive session, which the first backfilled day chains onto."""
        connection = sqlite3.connect(self.db)
        connection.executemany(
            "INSERT INTO stock_observations (ticker_symbol, trade_date, source_ticker, "
            "close_price, data_source, quality_flags, created_at, updated_at) "
            "VALUES (?,?,?,?,'nse_archive:2025','[]',datetime(),datetime())",
            [(t, day, t, c) for t, c in self.ARCHIVE.items()],
        )
        connection.commit()
        connection.close()

    def stored(self):
        connection = sqlite3.connect(self.db)
        try:
            return {
                row[0]: row[1:]
                for row in connection.execute(
                    "SELECT ticker_symbol, close_price, previous_close, change_abs, "
                    "change_pct, day_low, day_high, quality_flags FROM stock_observations "
                    "WHERE data_source = ?", (DATA_SOURCE,)
                )
            }
        finally:
            connection.close()

    def run_day(self, box=INDEX_BOX, day=date(2026, 1, 2)):
        return import_day(self.db, day, self.cache, index_text=box, indices_only=True)

    def test_a_level_that_chains_onto_the_archive_is_stored(self):
        self.seed_archive()
        result = self.run_day()
        self.assertEqual(result.indices_accepted, 5)
        self.assertEqual(result.indices_inserted, 5)
        self.assertEqual(result.index_refusals, [])
        nasi = self.stored()["^NASI"]
        self.assertEqual(nasi[0], 187.35)   # close, the list's own date
        self.assertEqual(nasi[1], 186.58)   # previous = close - move
        self.assertEqual(nasi[2], 0.77)

    def test_the_intraday_range_stays_missing(self):
        """The box prints a level and a move, no high and no low.

        The 2025 archive rows set day_low = day_high = close, which reads as a range the
        exchange never published. A missing number is the honest answer.
        """
        self.seed_archive()
        self.run_day()
        _, _, _, _, low, high, _ = self.stored()["^NASI"]
        self.assertIsNone(low)
        self.assertIsNone(high)

    def test_an_index_row_does_not_claim_the_equity_lag(self):
        """previous_close_as_observation is true of the instrument rows, not of these."""
        self.seed_archive()
        self.run_day()
        flags = self.stored()["^NASI"][-1]
        self.assertIn("ocr_extracted", flags)
        self.assertNotIn("previous_close_as_observation", flags)

    def test_a_level_that_contradicts_the_stored_session_is_refused(self):
        """A misread digit in the close moves the implied previous off the chain.

        This is the only check an index line can be given: it has no high and low to
        bracket it, so the arithmetic has to reach outside the scan.
        """
        self.seed_archive()
        wrong = INDEX_BOX.replace("close at 187.35", "close at 787.35")
        result = self.run_day(box=wrong)
        self.assertEqual(result.indices_accepted, 4)
        self.assertEqual(result.indices_refused, 1)
        self.assertIn("^NASI", result.index_refusals[0])
        self.assertIn("needs a move of 600.77", result.index_refusals[0])
        self.assertIn("but the list prints 0.77", result.index_refusals[0])
        self.assertNotIn("^NASI", self.stored())

    def test_one_bad_line_does_not_cost_the_other_four(self):
        self.seed_archive()
        result = self.run_day(box=INDEX_BOX.replace("close at 187.35", "close at 787.35"))
        self.assertEqual(sorted(self.stored()), ["^N10I", "^N20I", "^N25I", "^NBSI"])
        self.assertEqual(result.indices_inserted, 4)

    def test_a_cent_of_rounding_is_tolerated(self):
        """The exchange rounds the move it prints.

        On 03 -> 04 March 2026 three of the five lines reconciled to the cent and two
        were a cent out. Demanding exactness would refuse two sound levels a day.
        """
        self.seed_archive()
        result = self.run_day(box=INDEX_BOX.replace("Up 0.77", "Up 0.78"))
        self.assertEqual(result.indices_accepted, 5)

    def test_a_first_day_with_nothing_to_chain_onto_says_so(self):
        """Refusing instead would mean one unreadable day stopping every day after it."""
        result = self.run_day()
        self.assertEqual(result.indices_accepted, 5)
        self.assertIn(CHAIN_UNANCHORED, self.stored()["^NASI"][-1])

    def test_a_predecessor_too_far_back_is_not_the_previous_session(self):
        """A move is against the last session, so it cannot reach a close months old."""
        self.seed_archive(day="2025-10-01")
        result = self.run_day()
        self.assertEqual(result.indices_accepted, 5)
        self.assertIn(CHAIN_UNANCHORED, self.stored()["^NASI"][-1])

    def test_a_clipped_box_stores_nothing_at_all(self):
        self.seed_archive()
        clipped = "\n".join(INDEX_BOX.strip().splitlines()[:-1])
        result = self.run_day(box=clipped)
        self.assertEqual(result.indices_accepted, 0)
        self.assertEqual(self.stored(), {})
        self.assertIn("found 4 index lines", result.index_refusals[0])

    def test_the_printed_direction_loses_to_the_arithmetic(self):
        """The box gets the direction word wrong often enough to matter.

        On 19-JAN-26 it printed "Up 0.33 points to close at 213.29" where the previous
        session closed at 213.62 - the magnitude is exact and only the word is wrong.
        The word is the one part of the line with no arithmetic behind it, so it is the
        part that gives way.
        """
        self.seed_archive()
        flipped = INDEX_BOX.replace("Up 0.77 points to close at 187.35",
                                    "Down 0.77 points to close at 187.35")
        result = self.run_day(box=flipped)
        self.assertEqual(result.indices_accepted, 5)
        close, previous, change = self.stored()["^NASI"][:3]
        self.assertEqual((close, previous, change), (187.35, 186.58, 0.77))
        self.assertIn("index_move_sign_corrected", self.stored()["^NASI"][-1])

    def test_a_refused_day_does_not_take_the_next_one_with_it(self):
        """The cascade this check used to cause, and the reason for the carry.

        The move is against the previous *session*. When that session's row was not
        written, the store answers with an older one and the comparison is against the
        wrong day - so a sound row is refused, which removes another row, which breaks
        the day after. One misread digit cost three days of the NSE 10-Share Index.
        """
        self.seed_archive()
        carried = {}
        # Day one: the move is misread, so the level cannot be reconciled and is dropped.
        broken = import_day(
            self.db, date(2026, 1, 2), self.cache, indices_only=True, carried=carried,
            index_text=INDEX_BOX.replace("Up 0.77", "Up 7.70"),
        )
        self.assertEqual(broken.indices_refused, 1)
        self.assertNotIn("^NASI", self.stored())
        # Day two's move is against day one's level, which the run still remembers -
        # every index a point up on what day one printed.
        next_box = "\n".join(
            "Up 1.00 points to close at {:.2f}".format(close + 1)
            for close in (187.35, 3140.93, 5119.32, 1975.50, 204.38)
        )
        follows = import_day(
            self.db, date(2026, 1, 5), self.cache, indices_only=True, carried=carried,
            index_text=next_box,
        )
        self.assertEqual(follows.index_refusals, [])
        self.assertEqual(self.stored()["^NASI"][:2], (188.35, 187.35))

    def test_a_re_run_stores_nothing_twice(self):
        self.seed_archive()
        self.run_day()
        again = self.run_day()
        self.assertEqual(again.indices_inserted, 0)
        self.assertEqual(len(self.stored()), 5)
