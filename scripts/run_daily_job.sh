#!/usr/bin/env bash

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REPORTS_DIR="${REPO_ROOT}/reports"
mkdir -p "${REPORTS_DIR}"

RUN_STAMP="$(date +"%Y-%m-%d_%H%M%S")"
RUN_LOG_PATH="${REPORTS_DIR}/run-${RUN_STAMP}.log"
TASK_LOG_PATH="${REPORTS_DIR}/task-runner.log"

log() {
  local message="$1"
  printf '[%s] %s\n' "$(date +"%Y-%m-%dT%H:%M:%S%z")" "${message}" | tee -a "${RUN_LOG_PATH}" >> "${TASK_LOG_PATH}"
}

STATS_DIR="${REPORTS_DIR}/stats"
mkdir -p "${STATS_DIR}"

# Scrapy exits 0 even when a spider scrapes nothing, so the exit code alone cannot
# tell a healthy run from a silently empty one. The DataQualityGate extension writes
# reports/stats/<spider>-latest.json; this reads its quality_ok flag.
check_quality() {
  local spider_name="$1"
  local stats_path="${STATS_DIR}/${spider_name}-latest.json"

  if [[ ! -f "${stats_path}" ]]; then
    log "QUALITY ${spider_name} MISSING report=${stats_path}"
    return 1
  fi

  local summary
  summary="$(python - "${stats_path}" <<'PY'
import json, sys

with open(sys.argv[1], encoding="utf-8") as handle:
    report = json.load(handle)

# Whichever counters this producer reports. The spiders carry db_upsert_*; the price-list
# import carries inserted/refused/unresolved instead, and printing None for the keys it
# does not have made its verdict harder to read than the failure it was reporting.
FIELDS = (
    ("item_scraped_count", "items"),
    ("min_items", "min"),
    ("db_upsert_ok", "db_ok"),
    ("db_upsert_failed", "db_failed"),
    ("inserted", "inserted"),
    ("already_present", "present"),
    ("rows_refused", "refused"),
    ("rows_unresolved", "unresolved"),
    ("rows_out_of_scope", "out_of_scope"),
    ("indices_accepted", "indices"),
    ("indices_refused", "indices_refused"),
)
parts = ["OK" if report.get("quality_ok") else "FAILED"]
parts += [
    "{}={}".format(label, report[key]) for key, label in FIELDS if report.get(key) is not None
]
parts.append("; ".join(report.get("failures") or []))
print(" ".join(parts).rstrip())
sys.exit(0 if report.get("quality_ok") else 1)
PY
)"
  local code=$?
  log "QUALITY ${spider_name} ${summary}"
  return "${code}"
}

run_spider() {
  local spider_name="$1"
  shift || true

  # Drop any stale report so a crash cannot leave yesterday's verdict behind.
  rm -f "${STATS_DIR}/${spider_name}-latest.json"

  log "START ${spider_name}"
  local code=0
  python -m scrapy crawl "${spider_name}" -s LOG_LEVEL=INFO "$@" >> "${RUN_LOG_PATH}" 2>&1 || code=$?
  log "END ${spider_name} exit=${code}"

  if [[ "${code}" -ne 0 ]]; then
    return "${code}"
  fi

  check_quality "${spider_name}" || return 2
  return 0
}

# The exchange's daily price list. Not a Scrapy spider, but since 2026-11-06 it is the
# only source of the canonical close: stockanalysis.com serves every NSE listing with a
# null price, and afx.kwayisi.org has not answered this host since 2026-10-24. It writes
# its verdict in the same shape, so check_quality gates it like the rest - a failed
# import must fail the run rather than read as a quiet day.
#
# The same run stores the index levels from the box the list prints below the table. It
# is their only source - the archive CSVs ended with 2025 and no scrape has ever carried
# an index - and the dashboard calls a level more than a fortnight old unavailable, so
# the gate fails a day that reads the table but not the box.
run_pricelist() {
  local name="nse_pricelist"
  rm -f "${STATS_DIR}/${name}-latest.json"

  log "START ${name}"
  local code=0
  python -m nse_scraper.nse_pricelist_job \
    --db "${SQLITE_DB_PATH:-data/nse_scraper.sqlite3}" \
    --stats-dir "${STATS_DIR}" >> "${RUN_LOG_PATH}" 2>&1 || code=$?
  log "END ${name} exit=${code}"

  # The module already exits non-zero on a bad verdict; check_quality logs why.
  check_quality "${name}" || return 2
  return 0
}

cd "${REPO_ROOT}"
log "RUN_START"

# Caching is disabled for both spiders so the quality gate measures a live fetch
# rather than a replay of an earlier cached response.
set +e
run_spider "afx_scraper" -s HTTPCACHE_ENABLED=False
AFX_EXIT=$?
run_spider "stockanalysis_scraper" -s HTTPCACHE_ENABLED=False
STOCKANALYSIS_EXIT=$?
# Runs whatever the spiders did: it is a separate source, and the day's closes should
# not be lost because an unrelated spider failed.
run_pricelist
PRICELIST_EXIT=$?
set -e

if [[ "${AFX_EXIT}" -eq 0 && "${STOCKANALYSIS_EXIT}" -eq 0 && "${PRICELIST_EXIT}" -eq 0 ]]; then
  log "RUN_STATUS SUCCESS"
  exit 0
fi

log "RUN_STATUS FAILED afx_exit=${AFX_EXIT} stockanalysis_exit=${STOCKANALYSIS_EXIT} pricelist_exit=${PRICELIST_EXIT}"
exit 1
