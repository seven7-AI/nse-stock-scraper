"""Fetch, OCR and store one day of the NSE daily price list.

The I/O half of ``nse_scraper.nse_pricelist``, kept apart from it so the parsing and
validation rules stay pure and testable without a network or a database.

Shape of a run: resolve the day's URL, fetch it conditionally, render the pages to
images, OCR them, parse and validate the rows, resolve each company name to a ticker,
and insert what survives. Every stage reports what it dropped, because the failure this
whole effort came from was a pipeline that reported success while delivering nothing.

Conditional fetching is not an optimisation. The list is about a megabyte and does not
change after it is published, so re-downloading it on every run is load the exchange
has no reason to carry - and asking for less is this project's recorded answer to being
rate-limited, rather than disguising the client.
"""

import json
import logging
import os
import re
import shutil
import subprocess
import sqlite3
import tempfile
import urllib.error
import urllib.request
from datetime import datetime, timezone

from nse_scraper.nse_pricelist import out_of_scope_reason, parse_pricelist, resolve_ticker

logger = logging.getLogger(__name__)

BASE_URL = "https://www.nse.co.ke/dataservices/wp-content/uploads/"

#: Identifies this client and gives an operator somewhere to look before blocking it.
USER_AGENT = "nse-stock-scraper/1.0 (+https://github.com/seven7-AI/nse-stock-scraper)"

DATA_SOURCE = "nse_pricelist"

#: What a stored row declares about itself. ``ocr_extracted`` because the exchange
#: publishes only a scan; ``previous_close_as_observation`` because the value kept is
#: the list's PREVIOUS PRICE stamped with the list's own date - the same one-day lag the
#: rows from the daily scrape already carry, continued deliberately so the series does
#: not change convention halfway through.
QUALITY_FLAGS = ["ocr_extracted", "previous_close_as_observation"]

OBSERVATION_COLUMNS = (
    "ticker_symbol", "trade_date", "source_ticker", "company_name",
    "close_price", "day_low", "day_high", "year_low", "year_high", "volume",
    "data_source", "source_file", "source_date_raw", "quality_flags",
    "created_at", "updated_at",
)

_INSERT = "INSERT OR IGNORE INTO stock_observations ({}) VALUES ({})".format(
    ", ".join(OBSERVATION_COLUMNS), ", ".join("?" for _ in OBSERVATION_COLUMNS)
)

#: "Statistics as of 11-Nov-2026" / "November 11, 2026" on the sheet itself. Used only
#: to record what the scan claimed; the filename is what dates the rows.
PRINTED_DATE = re.compile(r"([A-Z][a-z]+ \d{1,2},? \d{4})")


class ImportResult:
    """What one day's import did, in enough detail to explain a thin run."""

    def __init__(self, day):
        self.day = day
        self.fetched = False
        self.not_modified = False
        self.rows_accepted = 0
        self.rows_refused = 0
        self.rows_unresolved = 0
        self.rows_out_of_scope = 0
        self.inserted = 0
        self.already_present = 0
        self.refusals = []
        self.unresolved = []
        self.out_of_scope = []
        self.error = None

    def as_dict(self):
        return {
            "day": self.day.isoformat(),
            "fetched": self.fetched,
            "not_modified": self.not_modified,
            "rows_accepted": self.rows_accepted,
            "rows_refused": self.rows_refused,
            "rows_unresolved": self.rows_unresolved,
            "rows_out_of_scope": self.rows_out_of_scope,
            "inserted": self.inserted,
            "already_present": self.already_present,
            "refusals": self.refusals[:20],
            "unresolved": self.unresolved[:20],
            "out_of_scope": self.out_of_scope[:20],
            "error": self.error,
        }

    def __repr__(self):
        return "ImportResult({})".format(self.as_dict())


def list_filename(day):
    """``2026-11-11`` -> ``11-NOV-26.pdf``, the exchange's own naming."""
    return "{:02d}-{}-{:02d}.pdf".format(
        day.day, day.strftime("%b").upper(), day.year % 100
    )


def list_url(day):
    return BASE_URL + list_filename(day)


def fetch_list(day, cache_dir, timeout=60):
    """The day's PDF on disk, fetched only when we do not already hold it.

    Returns ``(path, not_modified)``. A 404 is not an error worth raising: the exchange
    publishes nothing on a weekend or a public holiday, and a caller walking a date
    range needs to step over those quietly.
    """
    os.makedirs(cache_dir, exist_ok=True)
    name = list_filename(day)
    path = os.path.join(cache_dir, name)
    meta_path = path + ".meta.json"

    headers = {"User-Agent": USER_AGENT}
    if os.path.exists(path) and os.path.exists(meta_path):
        try:
            with open(meta_path, encoding="utf-8") as handle:
                last_modified = json.load(handle).get("last_modified")
            if last_modified:
                headers["If-Modified-Since"] = last_modified
        except (OSError, ValueError):
            pass

    request = urllib.request.Request(list_url(day), headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
            last_modified = response.headers.get("Last-Modified")
    except urllib.error.HTTPError as exc:
        if exc.code == 304:
            logger.info("price list for %s unchanged, using the cached copy", day)
            return path, True
        if exc.code == 404:
            logger.info("no price list published for %s", day)
            return None, False
        raise

    with open(path, "wb") as handle:
        handle.write(body)
    if last_modified:
        with open(meta_path, "w", encoding="utf-8") as handle:
            json.dump({"last_modified": last_modified}, handle)
    return path, False


def ocr_pdf(pdf_path, dpi=600, psm=6):
    """The scan as text.

    ``--psm 6`` - a single uniform block - keeps the columns in reading order; the
    default segmentation interleaves them and the price columns end up shuffled between
    instruments.

    600 dpi rather than the more usual 300, measured on the list dated 05-NOV-26: 300
    yields 45 usable rows and 7 refusals, 600 yields 50 and 2, because what the scan
    loses first is the decimal point. It costs about 48 seconds and 390 MB for the
    whole list, once a day.
    """
    for binary in ("pdftoppm", "tesseract"):
        if shutil.which(binary) is None:
            raise RuntimeError(
                "{} is not installed; the exchange publishes this list only as a scan "
                "(apt-get install tesseract-ocr poppler-utils)".format(binary)
            )
    workdir = tempfile.mkdtemp(prefix="nse-pricelist-")
    try:
        prefix = os.path.join(workdir, "page")
        subprocess.run(
            ["pdftoppm", "-r", str(dpi), "-png", pdf_path, prefix],
            check=True, capture_output=True,
        )
        pages = sorted(
            os.path.join(workdir, name)
            for name in os.listdir(workdir)
            if name.endswith(".png")
        )
        chunks = []
        for page in pages:
            done = subprocess.run(
                ["tesseract", page, "stdout", "--psm", str(psm)],
                check=True, capture_output=True,
            )
            chunks.append(done.stdout.decode("utf-8", errors="replace"))
        return "\n".join(chunks)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def read_list(pdf_path, dpi=600, psm=6):
    """The scan as text, reading a cached transcript when one exists.

    Rendering and OCR is about fifty seconds a day, so re-reading a period costs hours:
    the 2026-01 to 2026-07 backfill is 147 days. The scan for a given day never changes
    once published - the PDF itself is already fetched conditionally - so the transcript
    is written beside it and reused. That makes a second pass, after adding an alias for
    a name the first pass could not resolve, a matter of minutes instead of a repeat of
    the whole run.

    A transcript older than its PDF is ignored, so replacing the file re-reads it.
    """
    cached = pdf_path + ".ocr.txt"
    try:
        if os.path.getmtime(cached) >= os.path.getmtime(pdf_path):
            with open(cached, encoding="utf-8") as handle:
                return handle.read()
    except OSError:
        pass
    text = ocr_pdf(pdf_path, dpi=dpi, psm=psm)
    try:
        with open(cached, "w", encoding="utf-8") as handle:
            handle.write(text)
    except OSError:
        logger.warning("could not cache the transcript beside %s", pdf_path)
    return text


def ordinary_instruments(connection):
    """Ticker -> company name for ordinary lines only.

    A rights line carries its parent's whole name, so leaving those in makes every such
    row ambiguous and drops a real price.
    """
    rows = connection.execute(
        "SELECT ticker_symbol, company_name FROM instruments "
        "WHERE instrument_type = 'ordinary'"
    ).fetchall()
    return {row[0]: row[1] for row in rows}


def import_day(db_path, day, cache_dir, ocr_text=None):
    """Fetch, read and store one day. ``ocr_text`` bypasses the network, for tests."""
    result = ImportResult(day)
    try:
        if ocr_text is None:
            path, not_modified = fetch_list(day, cache_dir)
            if path is None:
                return result
            result.fetched = True
            result.not_modified = not_modified
            ocr_text = read_list(path)
        else:
            result.fetched = True
    except Exception as exc:  # noqa: BLE001 - reported, never silently swallowed
        result.error = "{}: {}".format(type(exc).__name__, exc)
        logger.exception("price list for %s could not be read", day)
        return result

    accepted, refused = parse_pricelist(ocr_text)
    result.rows_accepted = len(accepted)
    result.rows_refused = len(refused)
    result.refusals = ["{}: {}".format(row.name, why) for row, why in refused]

    printed = PRINTED_DATE.search(ocr_text)
    source_date_raw = printed.group(1) if printed else None
    now = datetime.now(timezone.utc).isoformat()
    flags = json.dumps(QUALITY_FLAGS)
    source_file = list_filename(day)

    connection = sqlite3.connect(db_path)
    try:
        universe = ordinary_instruments(connection)
        payload = []
        for row in accepted:
            # Not every line on the list is an ordinary equity. An ETF, a depositary
            # receipt or a rights line is skipped by design, and saying so separately
            # keeps rows_unresolved meaning "an equity we could not place" - a number
            # that should normally be zero, and is worth reading when it is not.
            skip = out_of_scope_reason(row.name)
            if skip is not None:
                result.rows_out_of_scope += 1
                result.out_of_scope.append("{}: {}".format(row.name, skip))
                continue
            ticker = resolve_ticker(row.name, universe)
            if ticker is None:
                result.rows_unresolved += 1
                result.unresolved.append(row.name)
                continue
            payload.append((
                ticker, day.isoformat(), ticker, row.name,
                row.previous, row.low, row.high, row.wk52_low, row.wk52_high, row.volume,
                DATA_SOURCE, source_file, source_date_raw, flags, now, now,
            ))
        with connection:
            before = connection.total_changes
            connection.executemany(_INSERT, payload)
            result.inserted = connection.total_changes - before
        result.already_present = len(payload) - result.inserted
    finally:
        connection.close()

    logger.info("price list %s: %s", day, result.as_dict())
    return result


#: Name this import reports under, alongside the spiders, in reports/stats. It is not a
#: Scrapy spider, but it is now the source of the canonical close, so it has to be
#: gateable the same way or a failed import reads as a quiet day.
GATE_NAME = "nse_pricelist"

#: Below this many stored instruments a run is not a thin day, it is a broken read. The
#: list carries about 63 and a healthy OCR pass resolves around 50.
MIN_INSTRUMENTS = 30


def quality_report(result, min_instruments=MIN_INSTRUMENTS):
    """The run's verdict, in the shape ``scripts/run_daily_job.sh`` already reads."""
    failures = []
    if result.error:
        failures.append(result.error)
    elif result.fetched:
        stored = result.inserted + result.already_present
        if stored < min_instruments:
            failures.append(
                "stored {} instruments, below the minimum of {} "
                "({} rows refused by validation, {} unresolved)".format(
                    stored, min_instruments, result.rows_refused, result.rows_unresolved
                )
            )
    return {
        "spider": GATE_NAME,
        "finish_reason": "finished",
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "day": result.day.isoformat(),
        # No list on a weekend or a public holiday is not a failure, and must not be
        # reported as one, or the gate cries wolf two days in seven.
        "published": result.fetched,
        "item_scraped_count": result.rows_accepted,
        "rows_refused": result.rows_refused,
        "rows_unresolved": result.rows_unresolved,
        "rows_out_of_scope": result.rows_out_of_scope,
        "inserted": result.inserted,
        "already_present": result.already_present,
        "min_items": min_instruments,
        "quality_ok": not failures,
        "failures": failures,
    }


def write_quality_report(stats_dir, report):
    os.makedirs(stats_dir, exist_ok=True)
    payload = json.dumps(report, indent=2, default=str)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d_%H%M%S")
    for name in ("{}-{}.json".format(GATE_NAME, stamp), "{}-latest.json".format(GATE_NAME)):
        with open(os.path.join(stats_dir, name), "w", encoding="utf-8") as handle:
            handle.write(payload + "\n")


#: How far back a routine run looks. The list for day D is published on the afternoon of
#: D, while the daily job runs that morning, so "today" is a 404 at run time and the
#: newest list available is the previous trading day's. A window also closes the gap left
#: by a missed run, a public holiday or a late publication, and costs nothing: the insert
#: is idempotent on (ticker, trade_date), and an unchanged list returns 304 with no body.
DEFAULT_LOOKBACK_DAYS = 4


def gated_result(results):
    """The result a run's verdict is taken from: the newest day that published a list.

    Deliberately not the last day in the window. At run time the newest list is usually
    yesterday's, so taking "today" would report ``published: false`` and pass - a gate
    that cannot fail, which is precisely the failure this import exists to stop
    repeating. Returns None when nothing in the window published at all.
    """
    published = [result for result in results if result.fetched]
    return published[-1] if published else None


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--date", help="YYYY-MM-DD; a single day")
    parser.add_argument("--from", dest="start", help="YYYY-MM-DD, start of a backfill")
    parser.add_argument("--to", dest="end", help="YYYY-MM-DD, end of a backfill")
    parser.add_argument("--db", default="data/nse_scraper.sqlite3")
    parser.add_argument("--cache-dir", default="data/pricelist-cache")
    parser.add_argument("--stats-dir", default="reports/stats")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    asked_for_a_range = bool(args.start or args.date)
    if args.start:
        day = datetime.strptime(args.start, "%Y-%m-%d").date()
        end = datetime.strptime(args.end or args.start, "%Y-%m-%d").date()
    elif args.date:
        day = end = datetime.strptime(args.date, "%Y-%m-%d").date()
    else:
        end = datetime.now(timezone.utc).date()
        day = end.fromordinal(end.toordinal() - DEFAULT_LOOKBACK_DAYS)

    results = []
    worst = 0
    while day <= end:
        result = import_day(args.db, day, args.cache_dir)
        print(json.dumps(result.as_dict()))
        results.append(result)
        if result.error:
            worst = 1
        day = day.fromordinal(day.toordinal() + 1)

    gated = gated_result(results)
    if gated is not None:
        report = quality_report(gated)
    elif asked_for_a_range:
        # A hand-run backfill may legitimately cover only days the exchange never
        # published - a weekend, a holiday week. Report it, do not fail on it.
        report = quality_report(results[-1]) if results else None
    else:
        # A routine run found no list across the whole window. Four days without one is
        # not a holiday; it is the source having gone away again.
        report = {
            "spider": GATE_NAME,
            "finish_reason": "finished",
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "published": False,
            "quality_ok": False,
            "failures": [
                "no price list published in the {} days to {}".format(
                    DEFAULT_LOOKBACK_DAYS, end.isoformat()
                )
            ],
        }
    if report is not None:
        write_quality_report(args.stats_dir, report)
        if not report["quality_ok"]:
            worst = 1
    return worst


if __name__ == "__main__":
    raise SystemExit(main())
