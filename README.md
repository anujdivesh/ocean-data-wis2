# Ocean data downloads → ocean-erddap

Download platforms that feed https://ocean-erddap.spc.int. Each platform lives in its own folder with its own
setup, data and push job.

| Folder | Source | What runs |
|---|---|---|
| [wis2/](wis2/) | WMO WIS2 global brokers (ocean subscriptions) | Docker downloader (always on) + hourly ERDDAP push (cron) |
| [cosppac_tide_gauge/](cosppac_tide_gauge/) | COSPPAC sea level API (46 tide gauges, 1-minute) | hourly fetch at :15 (cron); published inside `wis2_ocean_pacific` by the WIS2 push - see [SETUP.txt](cosppac_tide_gauge/SETUP.txt) |

---

# WIS2 downloads

## How it works

```
WIS2 global brokers ──► downloader (Docker, runs all the time) ──► wis2/downloads/ocean/...   raw files, kept 3 days
                                                                          │
                              cron, hourly at :25: ocean_pipeline/push_erddap.sh
                                                                          ▼
                     decode → wis2/ocean_pipeline/data/store (30 days) → NetCDF → ERDDAP Push API
```

| Part | Schedule | Set by |
|---|---|---|
| Downloader (2 broker subscribers, download workers, subscription API) | continuous, restarts on reboot | Docker (`restart: always`) |
| Delete raw downloads older than 3 days | daily 00:15 UTC | `DOWNLOAD_RETENTION_PERIOD=3` in `wis2/.env` |
| Decode new files, update ERDDAP | hourly at :25 | cron → `push_erddap.sh` |
| Delete decoded data older than 30 days | every push run | `WIS2_KEEP_DAYS` (default 30) in `push.env` |

Run the push on **one machine only**: two machines pushing would overwrite each other's files on ERDDAP.

## Requirements

- Linux server with Docker and the Compose plugin (`docker compose version`), Docker enabled at boot
  (`sudo systemctl enable docker`)
- Python 3.10+ (for the ERDDAP push)
- Outbound HTTPS to `globalbroker.meteo.fr`, `globalbroker.inmet.gov.br`, the WIS2 download servers and
  `ocean-erddap.spc.int`
- The ERDDAP Push API login (same account as auto-ship)

The commands below use `docker compose`; with the older standalone tool, type `docker-compose` instead.

## 1. Get the code

```bash
git clone https://github.com/anujdivesh/ocean-data-wis2.git /data/ocean-data-wis2
cd /data/ocean-data-wis2/wis2
```

## 2. Settings (`wis2/.env`)

**Moving from an existing server** — copy these from the old one instead of creating new ones:

```bash
# on the old server (stop it first: comment out its cron line, then `docker compose down`)
cd <old>/wis2      # on opmthredds: /data/wis2downloader
tar -czpf ~/wis2-state.tar.gz .env subscriptions ocean_pipeline/push.env ocean_pipeline/data ocean_pipeline/erddap_out
# on the new server
cd /data/ocean-data-wis2/wis2 && tar -xzpf ~/wis2-state.tar.gz
```

Then in `.env` check `WIS2DOWNLOADER_UID` / `WIS2DOWNLOADER_GID` (`id -u`, `id -g` of the user that owns
`wis2/downloads`) and `WIS2DOWNLOADER_BASE_URL`. Keep `SUBSCRIPTIONS_ENCRYPTION_KEY` as it is.

**New install:**

```bash
./setup.sh       # creates .env with generated secrets, asks for download path and UID/GID (needs GNU sed: Linux)
```

Settings worth knowing in `.env`:

| Setting | Default | Meaning |
|---|---|---|
| `DOWNLOAD_RETENTION_PERIOD` | `3` | days of raw downloads to keep |
| `HOST_DATA_PATH` | `./downloads` | where files are saved |
| `WIS2DOWNLOADER_BIND_ADDRESS` | `127.0.0.1` | address the subscription API listens on (port 5002) |
| `SUBSCRIPTIONS_ENCRYPTION_KEY` | generated | back it up: needed to restore subscriptions with credentials |

After changing `.env`, apply it with `docker compose up -d` (a plain `restart` does not reload it).

## 3. Start the downloader

```bash
cd wis2
docker compose up -d --build
docker compose ps                                        # all services "Up (healthy)" after a minute
docker compose logs subscription-manager | grep Restored # "Restored N subscription(s)" if you copied subscriptions/
```

Containers restart by themselves after a crash or reboot; nothing needs scheduling for this part.

## 4. Subscriptions

The subscription API runs on `http://127.0.0.1:5002` (interactive docs at `/swagger`). Every change is saved to
`wis2/subscriptions/subscriptions.json`, and an empty downloader restores from that file on start.

```bash
curl -s http://127.0.0.1:5002/subscriptions | python3 -m json.tool          # list

curl -s -X POST http://127.0.0.1:5002/subscriptions -H 'Content-Type: application/json' \
     -d '{"topic": "cache/a/wis2/+/data/core/ocean/surface-based-observations/#", "target": "ocean/wis2"}'

curl -s -X DELETE http://127.0.0.1:5002/subscriptions/<id>                    # remove
```

- `target` is the folder under `wis2/downloads/`. Keep ocean data under `ocean/...`: the ERDDAP push reads
  `wis2/downloads/ocean`.
- Optional `"queue"`: `small_files` (default), `large_files` or `high_priority`.

## 5. ERDDAP push

```bash
cd wis2/ocean_pipeline
./setup_erddap.sh            # creates .venv (ecCodes, pandas, netCDF4, ...) and push.env if missing
nano push.env                # ERDDAP_PUSH_USER / ERDDAP_PUSH_PASSWORD (already there if you copied it)
chmod 600 push.env
```

`push.env` finds the downloads by itself (`../downloads/ocean`); set `WIS2_DOWNLOADS` only if they are elsewhere.

First run:

- **Moved from another server** (you copied `ocean_pipeline/data`): nothing to prepare, ERDDAP keeps its
  30-day history.
- **New install where the ERDDAP datasets already exist and no `data/` to copy**: the first runs only hold
  the new downloads, so ERDDAP's window restarts and fills back up over 30 days.
- **ERDDAP datasets not created yet**: follow "First install" in
  [wis2/ocean_pipeline/README.md](wis2/ocean_pipeline/README.md) (datasets.xml block, first files).

Test, then schedule:

```bash
./push_erddap.sh --dry-run -v    # decodes and lists what would be uploaded, uploads nothing
./push_erddap.sh -v              # one real run: ends with "ERDDAP: uploaded N files" or "up to date"
./setup_erddap.sh --cron         # adds: 25 * * * * .../push_erddap.sh >> .../push.log 2>&1
crontab -l                       # check the line is there
```

Or add the line yourself with `crontab -e`:

```
25 * * * * /data/ocean-data-wis2/wis2/ocean_pipeline/push_erddap.sh >> /data/ocean-data-wis2/wis2/ocean_pipeline/push.log 2>&1
```

## 6. Check it is working

```bash
cd wis2
docker compose ps                                  # services up
find downloads/ocean -type f -mmin -60 | wc -l     # files downloaded in the last hour (should be > 0)
tail -20 ocean_pipeline/push.log                   # one block per hour: store / export / ERDDAP lines
cat ocean_pipeline/data/last_run.log               # details of the last push run
du -sh downloads ocean_pipeline/data               # disk use (raw: ~3 days, store: ~30 days)
```

A line starting with `ACTION:` in `push.log` means a new dataset appeared (e.g. the first glider): paste
`ocean_pipeline/erddap_out/new_datasets.xml` into the server's `datasets.xml`.

## Day-to-day

| Task | Command (in `wis2/`) |
|---|---|
| Stop everything | comment out the cron line (`crontab -e`), then `docker compose down` |
| Start again | `docker compose up -d`, uncomment the cron line |
| Update the code | `git pull` (or rsync), `docker compose up -d --build`, `ocean_pipeline/setup_erddap.sh` |
| Logs of a service | `docker compose logs -f --tail 100 subscriber-france` |
| Re-upload every file | `ocean_pipeline/push_erddap.sh --all` |
| Re-decode the downloads still on disk | `ocean_pipeline/push_erddap.sh --backfill` (only the last 3 days exist) |
| All push options | `ocean_pipeline/push_erddap.sh --help` |

Back up `wis2/.env`, `wis2/subscriptions/` and `wis2/ocean_pipeline/push.env` + `data/`: everything else can
be rebuilt. `.env`, `push.env`, downloads and data are git-ignored.
