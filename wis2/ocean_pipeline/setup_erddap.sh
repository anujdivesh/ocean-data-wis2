#!/usr/bin/env bash
# One-time setup on the server: Python environment, settings file, and (optionally) the hourly cron job.
#   ./setup_erddap.sh            # create .venv and push.env
#   ./setup_erddap.sh --cron     # same, plus add the hourly cron entry (at :25)
set -euo pipefail
cd "$(dirname "$0")"
HERE="$(pwd)"
PY="${PYTHON_BOOTSTRAP:-python3}"
"$PY" -c 'import sys; assert sys.version_info >= (3, 10), "Python 3.10+ needed"'
[ -x .venv/bin/python ] || { echo "creating .venv with $("$PY" --version)"; "$PY" -m venv .venv; }
.venv/bin/python -m pip install --quiet --upgrade pip
.venv/bin/python -m pip install --quiet -r requirements_erddap.txt
.venv/bin/python -c 'import eccodes, pymetdecoder, pandas, pyarrow, netCDF4; print("python packages OK")'
if [ ! -f push.env ]; then
  ( umask 077; cp push.env.example push.env )
  echo "created push.env - put the Push API username/password and WIS2_DOWNLOADS in it"
fi
chmod 600 push.env
mkdir -p data erddap_out
if [ "${1:-}" = "--cron" ]; then
  line="25 * * * * $HERE/push_erddap.sh >> $HERE/push.log 2>&1"
  if crontab -l 2>/dev/null | grep -Fq "$HERE/push_erddap.sh"; then echo "cron entry already present"
  else ( crontab -l 2>/dev/null || true; echo "$line" ) | crontab -; echo "added cron entry: $line"; fi
fi
