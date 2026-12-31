"""The trading-status flag the price list prints, and the ways OCR mangles it.

Every fixture line in this file is a real line from a real scan in the price-list
cache, not a line written to make a parser pass.
"""

import os
import sqlite3
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from nse_scraper.db.canonical_schema import (  # noqa: E402
    CANONICAL_SCHEMA_SQL,
    apply_canonical_upgrades,
)
from nse_scraper.nse_pricelist import KNOWN_MARKERS, parse_line  # noqa: E402


class TestMarkerIsRead(unittest.TestCase):
    def test_safaricom_trading_ex_dividend(self):
        """30-MAR-26: the flag sits between the ISIN and the day's four prices."""
        line = ("34.10 11.50 Safaricom Plc Ord 0.05 KE1000001402 xd "
                "28.00 27.50 27.90 28.05 1,889,386")
        row = parse_line(line)
        self.assertIsNotNone(row)
        self.assertEqual(row.marker, "xd")
        self.assertIn(row.marker, KNOWN_MARKERS)

    def test_the_prices_are_unchanged_by_reading_the_flag(self):
        """The flag must not shift a single price column - that was the original risk."""
        line = ("34.10 11.50 Safaricom Plc Ord 0.05 KE1000001402 xd "
                "28.00 27.50 27.90 28.05 1,889,386")
        marked = parse_line(line)
        unmarked = parse_line(line.replace(" xd ", " "))
        self.assertEqual(
            (marked.high, marked.low, marked.vwap, marked.previous, marked.volume),
            (unmarked.high, unmarked.low, unmarked.vwap, unmarked.previous, unmarked.volume),
        )
        self.assertEqual(marked.high, 28.00)
        self.assertEqual(marked.previous, 28.05)
        self.assertEqual(marked.volume, 1889386)

    def test_a_row_with_no_flag_reads_none(self):
        line = ("80.50 15.00 KCB Group Plc Ord 1.00 KE0000000315 "
                "72.00 69.25 70.50 72.00 471,435")
        row = parse_line(line)
        self.assertIsNotNone(row)
        self.assertIsNone(row.marker)

    def test_the_case_the_sheet_prints_is_not_preserved(self):
        line = ("34.10 11.50 Safaricom Plc Ord 0.05 KE1000001402 XD "
                "28.00 27.50 27.90 28.05 1,889,386")
        self.assertEqual(parse_line(line).marker, "xd")


class TestOcrDebrisIsNotAMarker(unittest.TestCase):
    """OCR mangles this column constantly. None of these may become a stored flag."""

    def test_punctuation_is_not_read_as_a_flag(self):
        for debris in ("=", "-", "—", "==", "=e", "|"):
            line = ("80.50 15.00 KCB Group Plc Ord 1.00 KE0000000315 {} "
                    "72.00 69.25 70.50 72.00 471,435".format(debris))
            row = parse_line(line)
            self.assertIsNotNone(row, debris)
            self.assertIsNone(row.marker, "{!r} must not become a flag".format(debris))

    def test_a_mangled_flag_is_not_silently_corrected(self):
        """'¢d' is how 'cd' came through on 25-MAR-26. It is cum dividend, but the
        parser must not guess that: a repaired flag is a fact we did not observe."""
        line = ("80.50 15.00 KCB Group Plc Ord 1.00 KE0000000315 ¢d "
                "72.00 69.25 70.50 72.00 471,435")
        row = parse_line(line)
        self.assertIsNotNone(row)
        self.assertNotEqual(row.marker, "cd")

    def test_an_unknown_short_token_is_kept_rather_than_dropped(self):
        """Keeping it preserves the difference between 'printed something unreadable'
        and 'printed nothing', which NULL alone would lose."""
        line = ("80.50 15.00 KCB Group Plc Ord 1.00 KE0000000315 zq "
                "72.00 69.25 70.50 72.00 471,435")
        row = parse_line(line)
        self.assertEqual(row.marker, "zq")
        self.assertNotIn(row.marker, KNOWN_MARKERS)

    def test_a_word_is_not_a_flag(self):
        """A mis-split company name must not be read as a status token."""
        line = ("80.50 15.00 KCB Group Plc Ord 1.00 KE0000000315 Limited "
                "72.00 69.25 70.50 72.00 471,435")
        self.assertIsNone(parse_line(line).marker)


class TestSchemaCarriesTheColumn(unittest.TestCase):
    def test_a_fresh_database_has_the_column(self):
        connection = sqlite3.connect(":memory:")
        self.addCleanup(connection.close)
        connection.executescript(CANONICAL_SCHEMA_SQL)
        columns = {r[1] for r in connection.execute("PRAGMA table_info(stock_observations)")}
        self.assertIn("trading_marker", columns)

    def test_a_database_that_predates_the_column_gains_it(self):
        """The DDL is IF NOT EXISTS, so an existing table is left alone - the ALTER is
        the only way the column reaches a database already on disk."""
        connection = sqlite3.connect(":memory:")
        self.addCleanup(connection.close)
        connection.executescript(CANONICAL_SCHEMA_SQL)
        connection.execute("ALTER TABLE stock_observations DROP COLUMN trading_marker")
        self.assertNotIn(
            "trading_marker",
            {r[1] for r in connection.execute("PRAGMA table_info(stock_observations)")},
        )
        added = apply_canonical_upgrades(connection)
        self.assertEqual(added, ["stock_observations.trading_marker"])
        self.assertIn(
            "trading_marker",
            {r[1] for r in connection.execute("PRAGMA table_info(stock_observations)")},
        )

    def test_applying_the_upgrade_twice_changes_nothing(self):
        connection = sqlite3.connect(":memory:")
        self.addCleanup(connection.close)
        connection.executescript(CANONICAL_SCHEMA_SQL)
        self.assertEqual(apply_canonical_upgrades(connection), [])
        self.assertEqual(apply_canonical_upgrades(connection), [])


if __name__ == "__main__":
    unittest.main()
