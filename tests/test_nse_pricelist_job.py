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
    DATA_SOURCE,
    GATE_NAME,
    ImportResult,
    gated_result,
    import_day,
    list_filename,
    list_url,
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
        report = self.report(fetched=True, rows_accepted=51, inserted=50)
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
        report = self.report(fetched=True, rows_accepted=51, inserted=0, already_present=50)
        self.assertTrue(report["quality_ok"])

    def test_the_report_is_written_where_the_shell_and_nse_be_look(self):
        with tempfile.TemporaryDirectory() as stats_dir:
            write_quality_report(stats_dir, self.report(fetched=True, inserted=50))
            written = os.listdir(stats_dir)
            self.assertIn("{}-latest.json".format(GATE_NAME), written)
            self.assertTrue(
                any(name.startswith("{}-2".format(GATE_NAME)) for name in written),
                "expected a timestamped report alongside -latest, got {}".format(written),
            )


if __name__ == "__main__":
    unittest.main()
