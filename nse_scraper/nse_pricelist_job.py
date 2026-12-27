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

from nse_scraper.nse_pricelist import (
    INDEX_ORDER,
    out_of_scope_reason,
    parse_index_block,
    parse_pricelist,
    resolve_ticker,
)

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

#: An index row declares less. It is OCR'd like everything else here, but it carries no
#: lag: the box prints the level for the list's own date, which is measured in
#: ``nse_pricelist`` and is the opposite of the PREVIOUS PRICE convention the equity rows
#: follow. Claiming the lag flag on these rows would be a false statement about the data.
INDEX_QUALITY_FLAGS = ["ocr_extracted"]

#: Added when the day had no previous session to check the move against, so the level
#: went in on the strength of the scan alone.
CHAIN_UNANCHORED = "index_chain_unanchored"

#: Added when the move reconciled only with the opposite sign to the one printed. The
#: box gets the direction word wrong often enough to matter - on 19-JAN-26 it printed
#: "Up 0.33 points to close at 213.29" against a stored 213.62, where 213.29 + 0.33 is
#: 213.62 to the cent. The magnitude and the level are both confirmed; only the word is
#: wrong, and taking the word over the arithmetic threw away a sound reading.
SIGN_CORRECTED = "index_move_sign_corrected"

#: How far the published move may miss the stored previous close. The exchange rounds
#: what it prints: on 03 -> 04 March 2026 three of the five lines reconciled to the cent
#: and two were a cent out. A single mis-OCR'd digit moves the implied previous by at
#: least a tenth of a point, so this stays well inside what matters.
CHAIN_TOLERANCE = 0.02

#: Beyond this many calendar days the previous stored close is not the previous session,
#: so subtracting one session's move from this level cannot be expected to reach it. Four
#: covers a weekend with a public holiday on either side.
CHAIN_MAX_GAP_DAYS = 4

OBSERVATION_COLUMNS = (
    "ticker_symbol", "trade_date", "source_ticker", "company_name",
    "close_price", "day_low", "day_high", "year_low", "year_high", "volume",
    "trading_marker",
    "data_source", "source_file", "source_date_raw", "quality_flags",
    "created_at", "updated_at",
)

_INSERT = "INSERT OR IGNORE INTO stock_observations ({}) VALUES ({})".format(
    ", ".join(OBSERVATION_COLUMNS), ", ".join("?" for _ in OBSERVATION_COLUMNS)
)

#: An index row carries no intraday range and no 52-week band - the box prints a level
#: and a move, nothing else - so those columns stay NULL rather than echoing the close.
#: The 2025 archive rows set day_low = day_high = close, which reads as a range the
#: exchange never published.
INDEX_COLUMNS = (
    "ticker_symbol", "trade_date", "source_ticker", "company_name",
    "close_price", "previous_close", "change_abs", "change_pct",
    "data_source", "source_file", "source_date_raw", "quality_flags",
    "created_at", "updated_at",
)

_INSERT_INDEX = "INSERT OR IGNORE INTO stock_observations ({}) VALUES ({})".format(
    ", ".join(INDEX_COLUMNS), ", ".join("?" for _ in INDEX_COLUMNS)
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
        #: Rows whose trading-status flag was read, and the distinct flags seen. A scan
        #: that suddenly reads none is an OCR regression, not a quiet day on the market.
        self.markers_read = 0
        self.markers_seen = []
        self.refusals = []
        self.unresolved = []
        self.out_of_scope = []
        self.indices_accepted = 0
        self.indices_refused = 0
        self.indices_inserted = 0
        self.index_refusals = []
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
            "markers_read": self.markers_read,
            "markers_seen": sorted(set(self.markers_seen)),
            "indices_accepted": self.indices_accepted,
            "indices_refused": self.indices_refused,
            "indices_inserted": self.indices_inserted,
            "index_refusals": self.index_refusals[:20],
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


#: Where the index box sits relative to the "NSE ALL SHARE INDEX" header, in the units
#: of the locating render (300 dpi). The box drifts - about 70 px down over 2026 as rows
#: are added above it, and on some lists (01-JUL-26) the whole page sits 150 px further
#: left - so every offset here is measured from the header tesseract found, never from
#: the page edge.
#:
#: The bottom margin has to clear the *value* line under the Banking header, which is
#: the last line in the box. Too tight and every day quietly yields four lines instead
#: of five, which ``parse_index_block`` then refuses - correctly, but for the wrong
#: reason, and the whole backfill reads as a parsing failure.
INDEX_CROP_LEFT = 45
INDEX_CROP_WIDTH = 500
INDEX_CROP_ABOVE = 12
INDEX_CROP_BELOW = 70

#: Page 2 on every list seen so far; the others are tried in case that changes.
INDEX_PAGES = (2, 1, 3)

INDEX_LOCATE_DPI = 300
INDEX_READ_DPI = 600


def _tsv_words(tsv_path, min_conf=30):
    """Every confident word tesseract placed, as ``(text, left, top, height, line)``."""
    import csv

    words = []
    with open(tsv_path, encoding="utf-8", errors="replace") as handle:
        for row in csv.DictReader(handle, delimiter="\t", quoting=csv.QUOTE_NONE):
            try:
                if float(row["conf"]) < min_conf or not row["text"].strip():
                    continue
                words.append((
                    row["text"].strip(), int(row["left"]), int(row["top"]),
                    int(row["height"]),
                    (row["block_num"], row["par_num"], row["line_num"]),
                ))
            except (KeyError, TypeError, ValueError):
                continue
    return words


def locate_index_block(words):
    """``(left, top, bottom)`` of the index box, or None when it is not on this page.

    Anchored on the *line* that reads "NSE ALL SHARE INDEX ...", not on a single word.
    The bottom is the first "BANKING" that sits **below** that line: the December lists
    print a "Banking" sector header in the equities table above the box, and taking the
    first match on the page instead gives a bottom above the top - an inverted crop that
    reads as a day with no index block at all.
    """
    lines = {}
    for word in words:
        lines.setdefault(word[4], []).append(word)

    header = None
    for group in sorted(lines.values(), key=lambda g: min(w[2] for w in g)):
        text = " ".join(w[0] for w in group).upper()
        if "ALL" in text and "SHARE" in text and "INDEX" in text:
            header = (min(w[1] for w in group), min(w[2] for w in group))
            break
    if header is None:
        return None

    below = [w for w in words if w[0].upper() == "BANKING" and w[2] > header[1]]
    if not below:
        return None
    last = min(below, key=lambda w: w[2])
    return header[0], header[1], last[2] + last[3]


def ocr_index_block(pdf_path, locate_dpi=INDEX_LOCATE_DPI, read_dpi=INDEX_READ_DPI):
    """The index box as text, or None when the box cannot be found.

    Two passes on purpose. The box will not read out of a whole-page ``--psm 6`` sweep:
    that treats the page as one uniform block and interleaves the market-statistics
    column on the right into the corporate-actions prose on the left, and the index
    value lines are lost outright - which is why the cached full-page transcript these
    runs already hold is no use here. Cropped to the box alone, the same settings read
    all five lines cleanly.
    """
    for binary in ("pdftoppm", "tesseract"):
        if shutil.which(binary) is None:
            raise RuntimeError(
                "{} is not installed; the exchange publishes this list only as a scan "
                "(apt-get install tesseract-ocr poppler-utils)".format(binary)
            )
    workdir = tempfile.mkdtemp(prefix="nse-index-")
    try:
        for page in INDEX_PAGES:
            page_prefix = os.path.join(workdir, "locate")
            subprocess.run(
                ["pdftoppm", "-r", str(locate_dpi), "-png", "-f", str(page), "-l",
                 str(page), pdf_path, page_prefix],
                check=True, capture_output=True,
            )
            image = "{}-{}.png".format(page_prefix, page)
            if not os.path.exists(image):
                continue
            tsv_prefix = os.path.join(workdir, "locate")
            subprocess.run(
                ["tesseract", image, tsv_prefix, "--psm", "6", "tsv"],
                check=True, capture_output=True,
            )
            found = locate_index_block(_tsv_words(tsv_prefix + ".tsv"))
            if found is None:
                continue
            left, top, bottom = found
            scale = read_dpi // locate_dpi
            crop_prefix = os.path.join(workdir, "crop")
            subprocess.run(
                ["pdftoppm", "-r", str(read_dpi), "-png", "-f", str(page), "-l", str(page),
                 "-x", str(max(0, (left - INDEX_CROP_LEFT) * scale)),
                 "-y", str(max(0, (top - INDEX_CROP_ABOVE) * scale)),
                 "-W", str(INDEX_CROP_WIDTH * scale),
                 "-H", str((bottom - top + INDEX_CROP_ABOVE + INDEX_CROP_BELOW) * scale),
                 pdf_path, crop_prefix],
                check=True, capture_output=True,
            )
            done = subprocess.run(
                ["tesseract", "{}-{}.png".format(crop_prefix, page), "stdout", "--psm", "6"],
                check=True, capture_output=True,
            )
            return done.stdout.decode("utf-8", errors="replace")
        return None
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def read_index_block(pdf_path):
    """The index box as text, reading a cached transcript when one exists.

    Same rule as ``read_list``: written beside the PDF, ignored when older than it. The
    locating pass is a full-page OCR, so without this a second run over a year of lists
    costs as much as the first.
    """
    cached = pdf_path + ".index.txt"
    try:
        if os.path.getmtime(cached) >= os.path.getmtime(pdf_path):
            with open(cached, encoding="utf-8") as handle:
                return handle.read() or None
    except OSError:
        pass
    text = ocr_index_block(pdf_path)
    if text is None:
        return None
    try:
        with open(cached, "w", encoding="utf-8") as handle:
            handle.write(text)
    except OSError:
        logger.warning("could not cache the index transcript beside %s", pdf_path)
    return text


def index_instruments(connection):
    """Ticker -> company name for the indices the price list prints."""
    placeholders = ", ".join("?" for _ in INDEX_ORDER)
    rows = connection.execute(
        "SELECT ticker_symbol, company_name FROM instruments "
        "WHERE ticker_symbol IN ({})".format(placeholders),
        INDEX_ORDER,
    ).fetchall()
    return {row[0]: row[1] for row in rows}


def previous_close(connection, ticker, day):
    """``(close, date)`` of the newest stored observation before ``day``, or None."""
    row = connection.execute(
        "SELECT close_price, trade_date FROM stock_observations "
        "WHERE ticker_symbol = ? AND trade_date < ? "
        "ORDER BY trade_date DESC LIMIT 1",
        (ticker, day.isoformat()),
    ).fetchone()
    if row is None or row[0] is None:
        return None
    return float(row[0]), datetime.strptime(row[1], "%Y-%m-%d").date()


def session_anchor(connection, ticker, day, carried=None):
    """The previous session's close for ``ticker``, from the best source available.

    The move printed on a list is against the session before it, so that session's close
    is the only valid thing to check it against. The store is a *proxy* for it: usually
    right, but wrong exactly when the previous day's row was not written - and then the
    comparison is against the wrong session and fails, which refuses a sound row, which
    removes another row from the store, which breaks the next day too. One misread digit
    took out three days of the NSE 10-Share Index that way before this existed.

    ``carried`` is what the previous list in this run actually printed, whether or not
    it was stored, and it is preferred because it *is* the previous session rather than
    a guess at it. A run that starts cold - the daily job - has none and falls back to
    the store.
    """
    stored = previous_close(connection, ticker, day)
    if carried is None:
        return stored
    if stored is None or carried[1] > stored[1]:
        return carried
    return stored


def reconcile(level, anchor, day, tolerance=CHAIN_TOLERANCE,
              max_gap_days=CHAIN_MAX_GAP_DAYS):
    """Check one level against the previous session, and settle the sign of its move.

    An index line has nothing inside it to check. An instrument row is caught out by its
    own columns - a dropped decimal cannot sit inside the day's range - but an index
    publishes a level with nothing to bracket it. What it publishes besides is the move,
    and the move is against the previous session, so ``close -/+ change`` has to land on
    the close already known for that session. That check reaches outside the scan
    entirely, which is what makes it worth having.

    The *sign* is settled here rather than taken from the page. The box prints the
    direction word wrong often enough to matter - three of the first four disagreements
    in the 2026 backfill reconciled exactly once the sign was flipped - and the word is
    the one part of the line with no arithmetic behind it. Reading it from the chain
    instead costs nothing: the magnitude still has to land on the previous close to the
    cent, and a sign that was ambiguous either way would need a move of under a cent, in
    which case it does not matter.

    Returns ``(change, flags, reason)``. ``reason`` is set only when the level cannot be
    reconciled at all, which means the level itself is suspect and the row is dropped.
    """
    if anchor is None:
        return level.change, [CHAIN_UNANCHORED], None
    close, when = anchor
    if (day - when).days > max_gap_days:
        return level.change, [CHAIN_UNANCHORED], None

    for change in (level.change, -level.change):
        if abs(round(level.close - change, 2) - close) <= tolerance:
            flags = [] if change == level.change else [SIGN_CORRECTED]
            return change, flags, None

    # Say what the move would have had to be. In practice that is the whole diagnosis:
    # across the 2026 backfill every one of these was a misread move on a sound level -
    # 28-JAN-26 printed the NSE 10-Share move as 4.08 where 4.80 reconciles - and ten of
    # the eleven were confirmed by the following session's own move. The level is still
    # dropped, because confirming it needs the next day and this check only has the
    # previous one; a number nothing has corroborated does not go in.
    return None, [], (
        "{}: close {} needs a move of {} against {} on {}, but the list prints {}"
        .format(
            level.ticker, level.close, round(level.close - close, 2), close,
            when.isoformat(), level.change,
        )
    )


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


def import_indices(connection, day, index_text, source_file, source_date_raw, now, result,
                   carried=None):
    """Store the day's index levels, as far as they can be reconciled.

    A level that cannot be reconciled with the previous session at all is dropped and
    reported; the other four still go in. Refusing the whole box for one bad line would
    cost four sound series, and - because the next day's move is measured against this
    one - would turn a single misread digit into a hole that keeps widening.

    ``carried`` maps ticker to ``(close, day)`` as the previous list in this run printed
    it; it is updated in place with what this one prints, so a run walking a date range
    always checks against the real previous session. See ``session_anchor``.
    """
    levels, reason = parse_index_block(index_text)
    if reason is not None:
        result.indices_refused += 1
        result.index_refusals.append(reason)
        return

    names = index_instruments(connection)
    payload = []
    for level in levels:
        anchor = session_anchor(
            connection, level.ticker, day,
            None if carried is None else carried.get(level.ticker),
        )
        change, flags, broken = reconcile(level, anchor, day)
        # Carry what the list printed either way: the next day's move is against this
        # level, and a line we could not reconcile is still what the exchange published.
        if carried is not None:
            carried[level.ticker] = (level.close, day)
        if broken is not None:
            result.indices_refused += 1
            result.index_refusals.append(broken)
            continue
        previous = round(level.close - change, 2)
        change_pct = round(change / previous * 100, 4) if previous else None
        payload.append((
            level.ticker, day.isoformat(), level.ticker, names.get(level.ticker),
            level.close, previous, change, change_pct,
            DATA_SOURCE, source_file, source_date_raw,
            json.dumps(INDEX_QUALITY_FLAGS + flags), now, now,
        ))
    result.indices_accepted = len(payload)
    with connection:
        before = connection.total_changes
        connection.executemany(_INSERT_INDEX, payload)
        result.indices_inserted = connection.total_changes - before


def import_day(db_path, day, cache_dir, ocr_text=None, index_text=None,
               indices_only=False, carried=None):
    """Fetch, read and store one day.

    ``ocr_text`` and ``index_text`` bypass the network, for tests. ``indices_only``
    skips the whole-page 600 dpi pass the instrument rows need - about fifty seconds a
    day against twenty for the index box alone, which over a year of lists is the
    difference between one afternoon and three.
    """
    result = ImportResult(day)
    path = None
    try:
        if ocr_text is None and index_text is None:
            path, not_modified = fetch_list(day, cache_dir)
            if path is None:
                return result
            result.fetched = True
            result.not_modified = not_modified
            if not indices_only:
                ocr_text = read_list(path)
            index_text = read_index_block(path)
        else:
            result.fetched = True
    except Exception as exc:  # noqa: BLE001 - reported, never silently swallowed
        result.error = "{}: {}".format(type(exc).__name__, exc)
        logger.exception("price list for %s could not be read", day)
        return result

    if index_text is None and not indices_only:
        result.indices_refused += 1
        result.index_refusals.append("the index block was not found on any page")

    if indices_only:
        _import_indices_only(db_path, day, index_text, result, carried)
        logger.info("price list %s: %s", day, result.as_dict())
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
            if row.marker:
                result.markers_read += 1
                result.markers_seen.append(row.marker)
            payload.append((
                ticker, day.isoformat(), ticker, row.name,
                row.previous, row.low, row.high, row.wk52_low, row.wk52_high, row.volume,
                row.marker,
                DATA_SOURCE, source_file, source_date_raw, flags, now, now,
            ))
        with connection:
            before = connection.total_changes
            connection.executemany(_INSERT, payload)
            result.inserted = connection.total_changes - before
        result.already_present = len(payload) - result.inserted
        if index_text is not None:
            import_indices(
                connection, day, index_text, source_file, source_date_raw, now, result,
                carried,
            )
    finally:
        connection.close()

    logger.info("price list %s: %s", day, result.as_dict())
    return result


def _import_indices_only(db_path, day, index_text, result, carried=None):
    """The index half on its own, for a run that does not need the instrument rows."""
    if index_text is None:
        result.indices_refused += 1
        result.index_refusals.append("the index block was not found on any page")
        return
    connection = sqlite3.connect(db_path)
    try:
        import_indices(
            connection, day, index_text, list_filename(day), None,
            datetime.now(timezone.utc).isoformat(), result, carried,
        )
    finally:
        connection.close()


#: Name this import reports under, alongside the spiders, in reports/stats. It is not a
#: Scrapy spider, but it is now the source of the canonical close, so it has to be
#: gateable the same way or a failed import reads as a quiet day.
GATE_NAME = "nse_pricelist"

#: Below this many stored instruments a run is not a thin day, it is a broken read. The
#: list carries about 63 and a healthy OCR pass resolves around 50.
MIN_INSTRUMENTS = 30


def quality_report(result, min_instruments=MIN_INSTRUMENTS, indices_only=False):
    """The run's verdict, in the shape ``scripts/run_daily_job.sh`` already reads."""
    failures = []
    if result.error:
        failures.append(result.error)
    elif result.fetched:
        stored = result.inserted + result.already_present
        if stored < min_instruments and not indices_only:
            failures.append(
                "stored {} instruments, below the minimum of {} "
                "({} rows refused by validation, {} unresolved)".format(
                    stored, min_instruments, result.rows_refused, result.rows_unresolved
                )
            )
        # The index box is the only source of a current NSE index level, and the
        # dashboard calls one more than a fortnight old unavailable. A day that reads
        # the instrument table but not the box has to be loud, or the index series goes
        # stale again exactly as quietly as it did the first time.
        if result.indices_accepted == 0:
            failures.append(
                "no index level stored: {}".format(
                    "; ".join(result.index_refusals[:3]) or "the box was not read"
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
        "indices_accepted": result.indices_accepted,
        "indices_refused": result.indices_refused,
        "indices_inserted": result.indices_inserted,
        "index_refusals": result.index_refusals[:5],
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
    parser.add_argument(
        "--indices-only", action="store_true",
        help="store only the index levels, skipping the whole-page pass the "
             "instrument rows need (about 20 seconds a day instead of 50)",
    )
    parser.add_argument(
        "--no-stats", action="store_true",
        help="do not write a quality report; for a hand-run backfill that must not "
             "overwrite the daily job's verdict",
    )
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
    # What the previous list printed, so each day is checked against the real previous
    # session rather than against whatever happens to be in the store.
    carried = {}
    while day <= end:
        result = import_day(
            args.db, day, args.cache_dir,
            indices_only=args.indices_only, carried=carried,
        )
        print(json.dumps(result.as_dict()))
        results.append(result)
        if result.error:
            worst = 1
        day = day.fromordinal(day.toordinal() + 1)

    gated = gated_result(results)
    if gated is not None:
        report = quality_report(gated, indices_only=args.indices_only)
    elif asked_for_a_range:
        # A hand-run backfill may legitimately cover only days the exchange never
        # published - a weekend, a holiday week. Report it, do not fail on it.
        report = (quality_report(results[-1], indices_only=args.indices_only)
                  if results else None)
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
    if report is not None and not args.no_stats:
        write_quality_report(args.stats_dir, report)
        if not report["quality_ok"]:
            worst = 1
    return worst


if __name__ == "__main__":
    raise SystemExit(main())
