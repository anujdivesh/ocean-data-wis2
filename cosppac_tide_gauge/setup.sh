#!/usr/bin/env bash
# One-time setup: Python environment and (with --cron) the hourly cron job at :15.
#   ./setup.sh            # create .venv
#   ./setup.sh --cron     # same, plus the cron entry
set -euo pipefail
cd "$(dirname "$0")"
HERE="$(pwd)"
[ -x .venv/bin/python ] || python3 -m venv .venv
.venv/bin/python -m pip install --quiet --upgrade pip
.venv/bin/python -m pip install --quiet pandas pyarrow
.venv/bin/python -c 'import pandas, pyarrow; print("python packages OK")'
if [ "${1:-}" = "--cron" ]; then
  line="15 * * * * $HERE/.venv/bin/python $HERE/fetch_cosppac.py >> $HERE/fetch.log 2>&1"
  if crontab -l 2>/dev/null | grep -Fq "$HERE/fetch_cosppac.py"; then echo "cron entry already present"
  else ( crontab -l 2>/dev/null || true; echo "$line" ) | crontab -; echo "added cron entry: $line"; fi
fi
