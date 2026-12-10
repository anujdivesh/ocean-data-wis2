#!/usr/bin/env bash
# Local / website build: decode everything under downloads/ocean, build the station list and outputs, and
# export the static files the maplibre-parquet /wis2 page reads.
#
#   ./build_wis2_ocean.sh [downloads/ocean] [--web DIR] [--refresh-metadata]
#
#   downloads/ocean   default: ../downloads/ocean (this repo's downloader output)
#   --web DIR         where the /wis2 page reads its data
#                     (default: $WIS2_WEB_OUT, else ~/Desktop/Foss/maplibre-parquet/public/wis2-ocean)
#   --refresh-metadata  re-download the WMO OSCAR / IOC station lists
set -euo pipefail
cd "$(dirname "$0")"
SRC="../downloads/ocean"
WEB="${WIS2_WEB_OUT:-$HOME/Desktop/Foss/maplibre-parquet/public/wis2-ocean}"
REFRESH=false
while [ $# -gt 0 ]; do
  case "$1" in
    --web) WEB="$2"; shift ;;
    --refresh-metadata) REFRESH=true ;;
    -h|--help) sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) SRC="$1" ;;
  esac
  shift
done
[ -d "$SRC" ] || { echo "downloads folder not found: $SRC"; exit 1; }
PY="${PYTHON:-.venv/bin/python}"
[ -x "$PY" ] || { echo "no Python env: run ./setup_erddap.sh first"; exit 1; }
W=work
mkdir -p "$W"
if $REFRESH || [ ! -f "$W/metadata/oscar.json" ]; then
  $PY fetch_metadata.py "$W/metadata"                       # WMO OSCAR + IOC station lists
fi
$PY decode_bufr.py "$SRC" "$W/obs.jsonl" 2> /dev/null      # BUFR: wis2, gts/IO, gts/ISS, marine-weather
$PY decode_crex.py "$SRC" "$W/obs_crex.jsonl" | head -1    # CREX sea level / DART: gts/SZ
$PY decode_tac.py "$SRC" "$W/obs_tac.jsonl" | head -1      # SHIP, SYNOP, BUOY, TESAC, BATHY, TRACKOB
$PY decode_dcp.py "$SRC" "$W/metadata" "$W/obs_dcp.jsonl" | head -1   # raw satellite sea level + DART
$PY build_products.py --metadata "$W/metadata" \
    "$W/obs.jsonl" "$W/obs_crex.jsonl" "$W/obs_tac.jsonl" "$W/obs_dcp.jsonl" out > /dev/null
$PY export_web.py out "$WEB"
$PY -c "import json; s=json.load(open('out/summary.json')); print('stations by type:', s['stations_by_group'])"
