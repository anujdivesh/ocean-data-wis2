#!/usr/bin/env bash
# WIS2 ocean observations -> ERDDAP, hourly (modelled on shipbased_obs/auto-ship/push_erddap.sh).
#
#   1. update_store.py    decode files the WIS2 downloader saved since the last run (BUFR, CREX, SHIP/BUOY/...,
#                         raw DCP) into the rolling store; delete days older than WIS2_KEEP_DAYS (default 30)
#   2. erddap_export.py   one CF NetCDF file per dataset holding the whole window (only changed files rewritten)
#   3. upload             changed files -> ERDDAP Push API (overwrite: the server keeps exactly one file each)
#   4. (optional)         delete download-day folders older than the window (WIS2_CLEAN_DOWNLOADS=1)
#
# Usage:
#   ./push_erddap.sh                 # new files since the last run - this is what cron runs
#   ./push_erddap.sh --backfill      # (re)decode every downloaded file of the last WIS2_KEEP_DAYS days
#   ./push_erddap.sh --rebuild       # rewrite every NetCDF file
#   ./push_erddap.sh --all           # upload every file, even ones already sent
#   ./push_erddap.sh --dry-run       # update + export, then only list what would be uploaded
#   ./push_erddap.sh --upload-only   # skip decoding/export, just upload changed files
#   ./push_erddap.sh --mark-sent     # record current files as already uploaded
#   ./push_erddap.sh -v              # show everything (normally the details go to data/last_run.log)
#
# Settings: push.env next to this script (chmod 600; see push.env.example), or environment variables:
#   WIS2_DOWNLOADS        the downloader's downloads/ocean folder   (default ../downloads/ocean, next to this folder)
#   ERDDAP_PUSH_USER, ERDDAP_PUSH_PASSWORD   Push API login (asked for if missing and run by hand)
#   ERDDAP_PUSH_URL       default https://ocean-erddap.spc.int/api
#   WIS2_KEEP_DAYS        retention window in days                  (default 30)
#   WIS2_CLEAN_DOWNLOADS  1 = also delete downloads/ocean/.../YYYY/MM/DD folders older than the window (default 0)
#   WIS2_DATA_DIR         store, registry, upload record            (default ./data)
#   ERDDAP_REPO           NetCDF files in $ERDDAP_REPO/datasets/wis2_ocean, datasets.xml in
#                         $ERDDAP_REPO/erddap/content/datasets.xml  (default ./erddap_out)
#   WIS2_ERDDAP_FILE_DIR  the data folder as the ERDDAP server sees it, used in datasets.xml (default /datasets/wis2_ocean)
#   WIS2_REGION           area published to ERDDAP: min_lon,max_lon (0-360),min_lat,max_lat (default 100,300,-45,45)
#   WIS2_ERDDAP_EXTRAS    1 = also the profiles + stations companion datasets (default), 0 = only wis2_ocean_pacific
#   WIS2_EXCLUDE_TYPES    platform types left out of ERDDAP, comma-separated (default "Tide gauge"; empty = none)
#   PYTHON                default ./.venv/bin/python (made by setup_erddap.sh)
#
# Cron, hourly at :25 (crontab -e):
#   25 * * * * /path/to/wis2_ocean/push_erddap.sh >> /path/to/wis2_ocean/push.log 2>&1
set -euo pipefail

CALLER_PWD="$(pwd)"
cd "$(dirname "$0")"
HERE="$(pwd)"
SELF="$HERE/$(basename "$0")"

log() { echo "$(date -u '+%Y-%m-%d %H:%M') UTC  $*"; }
die() { log "ERROR: $*" >&2; exit 1; }

# --- settings: environment wins over push.env --------------------------------------------------------------
SETTINGS=(WIS2_DOWNLOADS ERDDAP_PUSH_USER ERDDAP_PUSH_PASSWORD ERDDAP_PUSH_URL WIS2_KEEP_DAYS WIS2_CLEAN_DOWNLOADS
          WIS2_DATA_DIR ERDDAP_REPO WIS2_ERDDAP_FILE_DIR WIS2_REGION WIS2_ERDDAP_EXTRAS WIS2_EXCLUDE_TYPES PYTHON)
ENVFILE="${WIS2_PUSH_ENV:-$HERE/push.env}"
if [ -f "$ENVFILE" ]; then
  case "$(ls -l "$ENVFILE")" in -???r?????*|-??????r???*) log "WARNING: $ENVFILE is readable by others: chmod 600 $ENVFILE" ;; esac
  for v in "${SETTINGS[@]}"; do eval "_pre_$v=\${$v-}"; done
  # shellcheck disable=SC1090
  . "$ENVFILE"
  for v in "${SETTINGS[@]}"; do eval "[ -z \"\$_pre_$v\" ] || $v=\"\$_pre_$v\""; done
fi

API="${ERDDAP_PUSH_URL:-https://ocean-erddap.spc.int/api}"; API="${API%/}"
DOWNLOADS="${WIS2_DOWNLOADS:-$HERE/../downloads/ocean}"
export WIS2_KEEP_DAYS="${WIS2_KEEP_DAYS:-30}"
export WIS2_DATA_DIR="${WIS2_DATA_DIR:-$HERE/data}"
export ERDDAP_REPO="${ERDDAP_REPO:-$HERE/erddap_out}"
export WIS2_ERDDAP_FILE_DIR="${WIS2_ERDDAP_FILE_DIR:-/datasets/wis2_ocean}"
export WIS2_REGION="${WIS2_REGION:-100,300,-45,45}"
export WIS2_ERDDAP_EXTRAS="${WIS2_ERDDAP_EXTRAS:-1}"
export WIS2_EXCLUDE_TYPES="${WIS2_EXCLUDE_TYPES-Tide gauge}"
if [ -z "${PYTHON:-}" ]; then
  for p in "$HERE/.venv/bin/python"; do
    [ -x "$p" ] && { PYTHON="$p"; break; }
  done
fi
PY="${PYTHON:-python3}"
case "$PY" in */*) [ "${PY#/}" = "$PY" ] && PY="$CALLER_PWD/$PY" ;; esac   # a relative PYTHON is relative to where we were run
SRC="$ERDDAP_REPO/datasets/wis2_ocean"
HOST="$(printf '%s' "$API" | sed -E 's#^[a-z]+://##; s#[/:].*##')"
STATE="$WIS2_DATA_DIR/erddap_pushed_${HOST}.tsv"
CACERT="${ERDDAP_CACERT:-}"   # optional CA bundle (e.g. behind TLS inspection)

# --- options ------------------------------------------------------------------------------------------------
FETCH=true; ALL=false; DRY=false; MARK=false; VERBOSE=false; STORE_ARGS=(); EXPORT_ARGS=()
while [ $# -gt 0 ]; do
  case "$1" in
    -v|--verbose) VERBOSE=true ;;
    --upload-only) FETCH=false ;;
    --all) ALL=true ;;
    --dry-run) DRY=true ;;
    --mark-sent) MARK=true; FETCH=false ;;
    --backfill) STORE_ARGS+=(--backfill) ;;
    --rebuild) EXPORT_ARGS+=(--rebuild) ;;
    -h|--help) sed -n '2,34p' "$SELF" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "unknown option: $1 (see --help)" ;;
  esac
  shift
done

# --- one run at a time (a lock left by a killed run is detected and removed) ---------------------------------
mkdir -p "$WIS2_DATA_DIR"
LOCK="$WIS2_DATA_DIR/.push_erddap_${HOST}.lock"
if ! mkdir "$LOCK" 2>/dev/null; then
  old="$(cat "$LOCK/pid" 2>/dev/null || true)"
  if [ -n "$old" ] && kill -0 "$old" 2>/dev/null; then log "previous run (pid $old) still in progress; exiting"; exit 0; fi
  log "removing stale lock from an interrupted run"; rm -rf "$LOCK"; mkdir "$LOCK" || exit 0
fi
echo $$ > "$LOCK/pid"
WORK="$(mktemp -d)"
trap 'rm -rf "$LOCK" "$WORK"' EXIT

# --- 1-2: downloads -> store -> NetCDF ------------------------------------------------------------------------
if $FETCH; then
  [ -d "$DOWNLOADS" ] || die "downloads folder not found: $DOWNLOADS (set WIS2_DOWNLOADS)"
  "$PY" -c 'import eccodes, pymetdecoder, pandas, pyarrow, netCDF4' 2>/dev/null \
    || die "$PY is missing packages: run ./setup_erddap.sh (or set PYTHON)"
  RUNLOG="$WIS2_DATA_DIR/last_run.log"; : > "$RUNLOG"
  export PYTHONUNBUFFERED=1
  step() {
    if $VERBOSE; then "$PY" "$@" 2>&1 | grep -v -e '^ECCODES' -e 'Hint:' | tee -a "$RUNLOG"
    else "$PY" "$@" >> "$RUNLOG" 2>&1; fi
  }
  fail() { log "ERROR: $1 failed. Last lines of $RUNLOG:" >&2; grep -v '^ECCODES' "$RUNLOG" | tail -15 >&2; exit 1; }

  step "$HERE/update_store.py" "$DOWNLOADS" ${STORE_ARGS[@]+"${STORE_ARGS[@]}"} || fail "decode / store update"
  log "store: $(grep -m1 '^new files' "$RUNLOG" || echo 'new files: ?')$(grep -m1 '^records:' "$RUNLOG" | sed 's/^/, /' || true)"
  grep -m1 '^retention' "$RUNLOG" | sed "s/^/$(date -u '+%Y-%m-%d %H:%M') UTC  /" || true
  step "$HERE/erddap_export.py" ${EXPORT_ARGS[@]+"${EXPORT_ARGS[@]}"} || fail "NetCDF export"
  log "export: $(grep -m1 '^rewritten' "$RUNLOG" || echo 'rewritten: ?')"

  # --- 4: optional clean-up of old raw downloads (the store already holds everything still in the window)
  if [ "${WIS2_CLEAN_DOWNLOADS:-0}" = 1 ]; then
    n=$("$PY" - "$DOWNLOADS" "$WIS2_KEEP_DAYS" <<'EOF'
import datetime as dt, os, re, shutil, sys
root, keep = sys.argv[1], int(sys.argv[2])
first = dt.date.today() - dt.timedelta(days=keep + 1)   # one spare day for late arrivals
n = 0
for dp, dirs, _ in os.walk(root):
    m = re.search(r"(\d{4})/(\d{2})/(\d{2})$", dp.replace(os.sep, "/"))
    if m:
        dirs[:] = []
        if dt.date(*map(int, m.groups())) < first:
            shutil.rmtree(dp, ignore_errors=True); n += 1
print(n)
EOF
)
    [ "$n" != 0 ] && log "downloads: deleted $n day folder(s) older than $WIS2_KEEP_DAYS days"
  fi
fi
[ -d "$SRC" ] || die "no ERDDAP files in $SRC (run without --upload-only first)"

# --- file list + change detection ---------------------------------------------------------------------------
# The state file is an append-only list of "path<TAB>size:mtime" lines that were uploaded successfully.
touch "$STATE"
if stat -c '%n' "$STATE" >/dev/null 2>&1; then STATFMT=(-c '%n	%s:%Y'); else STATFMT=(-f '%N	%z:%m'); fi
( cd "$SRC" && find . -path './wis2_ocean_*/*.nc' | grep -v '/\.' | sed 's#^\./##' \
    | tr '\n' '\0' | xargs -0 stat "${STATFMT[@]}" ) | sort > "$WORK/current" || true
NFILES=$(wc -l < "$WORK/current" | tr -d ' ')
[ "$NFILES" -gt 0 ] || die "no .nc files under $SRC"

if $MARK; then
  cat "$WORK/current" >> "$STATE"
  awk -F'\t' '{ s[$1] = $2 } END { for (k in s) print k "\t" s[k] }' "$STATE" | sort > "$STATE.tmp" && mv "$STATE.tmp" "$STATE"
  log "ERDDAP: marked $NFILES files as already uploaded"
  exit 0
fi

# --- login --------------------------------------------------------------------------------------------------
if [ -z "${ERDDAP_PUSH_USER:-}" ] || [ -z "${ERDDAP_PUSH_PASSWORD:-}" ]; then
  [ -t 0 ] || die "no login: put ERDDAP_PUSH_USER / ERDDAP_PUSH_PASSWORD in $ENVFILE"
  read -r -p "ERDDAP username: " ERDDAP_PUSH_USER
  read -r -s -p "ERDDAP password: " ERDDAP_PUSH_PASSWORD; echo
fi
# curl reads the login from a private config file, so it is not visible in `ps`
CURLCFG="$WORK/curl.cfg"
( umask 077
  esc="${ERDDAP_PUSH_USER}:${ERDDAP_PUSH_PASSWORD}"; esc="${esc//\\/\\\\}"; esc="${esc//\"/\\\"}"
  printf 'user = "%s"\n' "$esc" > "$CURLCFG" )
CURL=(curl -sS -K "$CURLCFG" --connect-timeout 30)
[ -n "$CACERT" ] && [ -f "$CACERT" ] && CURL+=(--cacert "$CACERT")

code="$("${CURL[@]}" --max-time 60 -o "$WORK/datasets.json" -w "%{http_code}" "$API/datasets" 2>/dev/null || true)"; code="${code:-000}"
case "$code" in
  200) ;;
  401) die "login rejected by $API (wrong username or password)" ;;
  429) die "too many failed logins from this address; wait 15 minutes" ;;
  000) die "cannot reach $API" ;;
  *)   die "$API/datasets returned HTTP $code: $(head -c 300 "$WORK/datasets.json")" ;;
esac
grep -o '"datasetID": *"[^"]*"' "$WORK/datasets.json" | sed 's/.*"\([^"]*\)"$/\1/' > "$WORK/remote" || true

# --- 3: upload ----------------------------------------------------------------------------------------------
if $ALL; then cp "$WORK/current" "$WORK/changed"; else awk 'FILENAME == ARGV[1] { s[$0]; next } !($0 in s)' "$STATE" "$WORK/current" > "$WORK/changed"; fi
awk -F'\t' -v ok="$WORK/todo" -v miss="$WORK/missing" '
  FILENAME == ARGV[1] { r[$1]; next }
  { n = split($1, p, "/"); if (p[n-1] in r) print > ok; else print p[n-1] > miss }' \
  "$WORK/remote" "$WORK/changed"
touch "$WORK/todo" "$WORK/missing"
ntodo=$(wc -l < "$WORK/todo" | tr -d ' ')
mb=$(awk -F'\t' '{ split($2, s, ":"); t += s[1] } END { printf "%.1f", t / 1e6 }' "$WORK/todo")

sent=0; failed=0
while IFS="$(printf '\t')" read -r key sig; do
  ds="$(basename "$(dirname "$key")")"; f="$SRC/$key"
  if $DRY; then log "would upload $key"; sent=$((sent + 1)); continue; fi
  code="$("${CURL[@]}" --max-time 1800 --retry 2 --retry-delay 15 -o "$WORK/resp" -w '%{http_code}' \
          -F "file=@$f;type=application/x-netcdf" "$API/datasets/$ds/files?overwrite=true" < /dev/null 2>/dev/null || true)"; code="${code:-000}"
  if [ "$code" = 201 ]; then
    printf '%s\t%s\n' "$key" "$sig" >> "$STATE"; sent=$((sent + 1))
    $VERBOSE && log "uploaded $key"
  else
    failed=$((failed + 1)); log "failed: $key (HTTP $code)"
    $VERBOSE && head -c 300 "$WORK/resp" 2>/dev/null && echo
    { [ "$code" = 401 ] || [ "$code" = 429 ]; } && die "login no longer accepted (HTTP $code); stopping"
  fi
done < "$WORK/todo"
awk -F'\t' '{ s[$1] = $2 } END { for (k in s) print k "\t" s[k] }' "$STATE" | sort > "$STATE.tmp" && mv "$STATE.tmp" "$STATE"

# datasets the server does not have yet: their <dataset> blocks, ready to paste into its datasets.xml
nmiss=$(sort -u "$WORK/missing" | wc -l | tr -d ' ')
NEWXML="$ERDDAP_REPO/new_datasets.xml"
if [ "$nmiss" -gt 0 ]; then
  sort -u "$WORK/missing" > "$WORK/missing_ids"
  { echo "<!-- $nmiss new dataset(s), $(date -u +%Y-%m-%dT%H:%MZ). Paste into the server's datasets.xml (or replace its"
    echo "     BEGIN/END wis2_ocean block with $ERDDAP_REPO/wis2_ocean_block.xml). Their data uploads on the next run. -->"
    awk 'FILENAME == ARGV[1] { want["datasetID=\"" $1 "\""]; next }
         /^<dataset / { on = 0; for (k in want) if (index($0, k)) { on = 1; break } }
         on { print } /^<\/dataset>/ { on = 0 }' "$WORK/missing_ids" "$ERDDAP_REPO/erddap/content/datasets.xml"
  } > "$NEWXML"
else
  rm -f "$NEWXML"
fi
if $DRY; then log "ERDDAP (dry run): would upload $sent files ($mb MB)"
elif [ "$ntodo" -eq 0 ]; then log "ERDDAP: up to date"
elif [ "$failed" -eq 0 ]; then log "ERDDAP: uploaded $sent files ($mb MB)"
else log "ERDDAP: uploaded $sent files, $failed FAILED (they are retried next run)"; fi
[ "$nmiss" -gt 0 ] && log "ACTION: $nmiss dataset(s) not on ERDDAP yet - paste $NEWXML into the server's datasets.xml"
[ "$failed" -eq 0 ]
