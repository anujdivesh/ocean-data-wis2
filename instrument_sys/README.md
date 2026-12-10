# WIS2 stations → instrument_sys

`sync_stations.py` keeps the WIS2 stations in instrument_sys (https://ocean-obs-api.spc.int/insitu, `project=WIS2`)
in step with the WIS2 ocean data on ERDDAP (`wis2_ocean_stations`, refreshed hourly by `../wis2/ocean_pipeline`).
Run it from cron. Nothing runs unless a type is named with `--type`; **for now only `--type Ship` is used**.
Simple steps: `INSTRUCTIONS.txt`.

## Types

Set in `TYPES` at the top of `sync_stations.py`:

| ERDDAP platform_type | API type | enabled | on ERDDAP now |
| --- | --- | --- | --- |
| Ship | Ships (id 12) | no (use `--type Ship`) | 1,080 |
| Drifting buoy | Drifting Buoy (created on first run) | no | 712 |
| Moored buoy | Moored Buoy (created on first run) | no | 458 |
| Wave buoy | Wave Buoy (id 1) | no | 53 |
| Coastal station | Coastal Station (created on first run) | no | 41 |
| DART tsunami buoy | DART Buoy (id 3) | no | 11 |

To add a type:

```bash
python3 sync_stations.py --type "Moored buoy" --dry-run    # check
python3 sync_stations.py --type "Moored buoy" -v           # load once by hand
```

then add `--type "Moored buoy"` to the cron line, so cron keeps it up to date. All WIS2 stations share
`station_id` `WIS2_<WIS2 station id>`, and are matched on it across types, so a platform that ERDDAP moves to
another type is updated, not duplicated. Not covered: Argo floats (profiles; separate dataset) and tide gauges
(not in `wis2_ocean_stations`).

## What each run does

| Situation | Change in instrument_sys |
| --- | --- |
| On ERDDAP but not in instrument_sys | created (`station_id` `WIS2_<call sign or WIGOS id>`) |
| Last report within 30 days | `is_active` true (set back to true if it was false) |
| No report for 30 days (gone from ERDDAP) | `is_active` false; the station is kept |
| Position, variables or name changed | updated |

- Nothing is ever deleted, and stations are matched on `station_id`, so runs never create duplicates.
- Only one run at a time: a run that starts while another is still going prints a message and exits.
- If ERDDAP lists fewer than a type's `min_count` (ships: 50), that type is skipped for the run, so an outage
  upstream never deactivates everything.
- Only the types being synced are deactivated; the others are left alone.

## Setup

```bash
cd /Users/anujdivesh/Desktop/django/wis2downloader/instrument_sys
printf '%s\n' 'PASTE_TOKEN_HERE' > insitu.token && chmod 600 insitu.token
python3 sync_stations.py --type Ship --dry-run   # what would change
python3 sync_stations.py --type Ship -v          # apply, listing each change
```

`insitu.token` is git-ignored. You can set `INSITU_TOKEN` (or `INSITU_TOKEN_FILE`) instead.

## Cron

ERDDAP is updated hourly at :25 by `push_erddap.sh`, so run this after that, e.g. at :45:

```
45 * * * * cd /Users/anujdivesh/Desktop/django/wis2downloader/instrument_sys && /usr/bin/python3 sync_stations.py --type Ship >> sync_stations.log 2>&1
```

Each run writes one summary line to `sync_stations.log`, e.g.

```
2026-12-10 03:30:35Z Ship: ERDDAP 1080 (active in 30 d: 1080), instrument_sys 1080; activate 2, deactivate 3, update 133
```

## Options

| Command | What it does |
| --- | --- |
| `python3 sync_stations.py --type Ship --dry-run` | list what would change, change nothing |
| `python3 sync_stations.py --type Ship -v` | apply and list every change |
| `python3 sync_stations.py --type Ship --days 14` | count a station as active if it reported in the last 14 days |
| `python3 sync_stations.py --type Ship --type "Drifting buoy"` | sync several types |

Settings: `INSITU_API` (default `https://ocean-obs-api.spc.int/insitu`), `ERDDAP_URL`
(default `https://ocean-erddap.spc.int/erddap`), `SSL_CERT_FILE` behind TLS inspection.
