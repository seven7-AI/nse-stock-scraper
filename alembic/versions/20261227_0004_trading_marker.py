"""the price list's trading-status flag, stored verbatim

Revision ID: 20261227_0004
Revises: 20260913_0003
Create Date: 2026-12-27

Purely additive. Adds stock_observations.trading_marker, the token the NSE daily price
list prints between the ISIN and the day's prices - "xd" for ex dividend, "cd" for cum
dividend, "s" for suspended, and the rest of the legend printed on the sheet itself.

The parser has always skipped this column. It is the exchange's own published statement
that an instrument is trading ex dividend, and it is the only observable source for that
fact we have; deriving an ex-date from a settlement convention the exchange does not
publish is the alternative, and a worse one.

Stored verbatim and interpreted nowhere. What a run of marked days means for an ex-date
is not settled, so this revision records the observation and leaves the question open.

NULL carries two cases that must not be conflated with a third: the row printed no flag,
or OCR mangled one past recognition. It never means "this instrument is not ex dividend".

The ALTER lives in nse_scraper.db.canonical_schema so the runtime open() path and this
revision add the column the same way; tests/test_sqlite_backend.py asserts the shipped
DDL, the runtime schema and this chain still describe one table.
"""

from alembic import op

from nse_scraper.db.canonical_schema import apply_canonical_upgrades

# revision identifiers, used by Alembic.
revision = "20261227_0004"
down_revision = "20260913_0003"
branch_labels = None
depends_on = None


def upgrade():
    apply_canonical_upgrades(op.get_bind())


def downgrade():
    # SQLite gained DROP COLUMN in 3.35. Dropping it would discard observations that
    # cannot be re-read without the original scans, so this revision does not go back.
    pass
