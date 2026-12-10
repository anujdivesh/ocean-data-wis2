# Ocean pipeline: WIS2 downloads → /wis2 map page and ERDDAP

Decodes everything the WIS2 Downloader saves under `downloads/ocean/` (BUFR, CREX, SHIP/SYNOP/BUOY/TESAC/
BATHY/TRACKOB text, raw satellite sea-level messages), builds a station list, and produces:

- **Local / website:** static files for the `/wis2` page of `maplibre-parquet` (`build_wis2_ocean.sh`).
- **Production:** an hourly job that keeps a rolling 30-day store and pushes one NetCDF file per dataset
  to ERDDAP (`push_erddap.sh`, modelled on `shipbased_obs/auto-ship`).

All generated folders (`.venv/`, `work/`, `out/`, `data/`, `erddap_out/`) and `push.env` are git-ignored.

---

## 1. Local (your Mac)

One-time setup:

```bash
cd /Users/anujdivesh/Desktop/django/wis2downloader/wis2/ocean_pipeline
./setup_erddap.sh          # creates .venv (ecCodes, pymetdecoder, pandas, pyarrow, netCDF4) and push.env
```

Get fresh data from the server (the downloader runs on opmthredds):

```bash
# on opmthredds
cd /data/wis2downloader/downloads && tar -czf ~/ocean-$(date +%Y%m%d).tar.gz ocean
# on the Mac
cd /Users/anujdivesh/Desktop/django/wis2downloader/wis2
scp <user>@opmthredds:~/ocean-YYYYMMDD.tar.gz . && tar -xzf ocean-YYYYMMDD.tar.gz -C downloads/
```

Decode and build (≈90 s per day of data):

```bash
cd ocean_pipeline
./build_wis2_ocean.sh                      # reads ../downloads/ocean, writes the /wis2 page data
./build_wis2_ocean.sh /other/downloads/ocean --web /some/folder   # other locations
./build_wis2_ocean.sh --refresh-metadata   # also re-download the WMO OSCAR / IOC station lists
```

Outputs: `out/` (station list, reports per platform type, profiles, `summary.json`; JSON in ERDDAP table
layout + GeoJSON) and the page data in `~/Desktop/Foss/maplibre-parquet/public/wis2-ocean/`.

To try the ERDDAP export locally without uploading:

```bash
export WIS2_KEEP_DAYS=400                   # only if your sample is more than 30 days old
.venv/bin/python update_store.py ../downloads/ocean --backfill
.venv/bin/python erddap_export.py           # -> erddap_out/datasets/wis2_ocean/*/ and erddap_out/wis2_ocean_block.xml
```

---

## 2. Website (`maplibre-parquet`, page `/wis2`)

The page reads `public/wis2-ocean/` (written by step 1). After building the data:

```bash
cd /Users/anujdivesh/Desktop/Foss/maplibre-parquet
npm install                 # first time only
npm run dev                 # http://localhost:3000/wis2
```

- `/wis2?station=<WIGOS id | call sign | tide:CODE>` opens a station directly.
- Re-run `build_wis2_ocean.sh` whenever you get new data; refresh the page (no restart needed).
- To host the data elsewhere (e.g. Wasabi), copy `public/wis2-ocean/` there and set
  `NEXT_PUBLIC_WIS2_DATA_URL` to its URL before `npm run build`.
- Production build: `npm run build && npm start`.

---

## 3. Production (opmthredds → ERDDAP)

Runs on the machine with the downloads (opmthredds), hourly at :25 (auto-ship runs at :15). Run it on one
machine only.

### First install

```bash
# from the Mac: copy the code (not the generated folders)
cd /Users/anujdivesh/Desktop/django/wis2downloader/wis2
rsync -a --exclude .venv --exclude work --exclude out --exclude data --exclude erddap_out \
      --exclude push.env --exclude push.log --exclude __pycache__ \
      ocean_pipeline/ <user>@opmthredds:/data/wis2downloader/ocean_pipeline/

# on opmthredds
cd /data/wis2downloader/ocean_pipeline
./setup_erddap.sh
nano push.env
```

`push.env`:

```
ERDDAP_PUSH_USER=...                         # same Push API account as auto-ship
ERDDAP_PUSH_PASSWORD=...
WIS2_DOWNLOADS=/data/wis2downloader/downloads/ocean
WIS2_ERDDAP_FILE_DIR=/datasets/wis2_ocean    # the data folder as ERDDAP sees it (goes into <fileDir>)
#WIS2_KEEP_DAYS=30
#WIS2_CLEAN_DOWNLOADS=0                      # 1 = also delete download-day folders older than the window
```

Build the first set of NetCDF files and the datasets.xml block (no upload):

```bash
set -a; . ./push.env; set +a
.venv/bin/python update_store.py "$WIS2_DOWNLOADS" --backfill    # last 30 days, a few minutes
.venv/bin/python erddap_export.py
```

Configure ERDDAP (by hand, once):

1. Paste `erddap_out/wis2_ocean_block.xml` (the `BEGIN … END wis2_ocean` block, 11 datasets) into the
   server's `datasets.xml`.
2. Copy the files: `scp -r erddap_out/datasets/wis2_ocean/* <erddap-server>:<host folder for /datasets>/wis2_ocean/`
3. Wait for ERDDAP's reload; check the `wis2_ocean_*` datasets at `https://ocean-erddap.spc.int/erddap/info/index.html`.

Then, on opmthredds:

```bash
./push_erddap.sh --mark-sent    # the copied files are already on the server
./push_erddap.sh -v             # one real run: ends with "ERDDAP: uploaded N files" or "up to date"
./setup_erddap.sh --cron        # 25 * * * * .../push_erddap.sh >> .../push.log 2>&1
tail -f push.log
```

### What each hourly run does

1. `update_store.py` decodes only files saved since the last run (today's and yesterday's download folders),
   merges them into `data/store/YYYY-MM-DD.parquet` (one report per platform + time, whichever channel it
   came by; `station_idx` is permanent) and deletes days older than 30 days.
2. `erddap_export.py` rewrites the NetCDF files whose content changed - **one file per dataset, holding the
   whole 30-day window**.
3. Changed files are uploaded with `overwrite=true`, so ERDDAP always has exactly one file per dataset.

Datasets: `wis2_ocean_ship`, `_drifting_buoy`, `_sea_ice_buoy`, `_moored_buoy`, `_wave_buoy`, `_platform`,
`_tide_gauge`, `_dart`, `_coastal_station` (+ `_argo_float`, `_glider`, `_other` when they have data),
`wis2_ocean_profiles` (Argo, XBT/CTD, thermistor chains) and `wis2_ocean_stations` (registry).

### Updating the code in production

```bash
# from the Mac, same rsync as above (push.env, data/ and the store are kept)
rsync -a --exclude .venv --exclude work --exclude out --exclude data --exclude erddap_out \
      --exclude push.env --exclude push.log --exclude __pycache__ \
      ocean_pipeline/ <user>@opmthredds:/data/wis2downloader/ocean_pipeline/
# on opmthredds
cd /data/wis2downloader/ocean_pipeline
./setup_erddap.sh                         # picks up new Python packages, keeps push.env and cron
```

- If the change affects the NetCDF columns or attributes: `./push_erddap.sh --rebuild` (rewrites and uploads
  every file) and, if `erddap_out/wis2_ocean_block.xml` changed, replace the block in the server's datasets.xml.
- If a decoder changed and you want past days re-decoded: `./push_erddap.sh --backfill`.
- New datasets (e.g. when gliders first report): the log prints `ACTION:` and `erddap_out/new_datasets.xml`
  holds the blocks to paste.

### Useful options

| Command | What it does |
|---|---|
| `./push_erddap.sh --dry-run` | update + export, list what would be uploaded |
| `./push_erddap.sh --upload-only` | skip decoding, just upload changed files |
| `./push_erddap.sh --all` | upload every file again |
| `./push_erddap.sh --help` | all options and settings |
| `cat data/last_run.log` | details of the last run |

---

## Reference

| Script | What it does |
|---|---|
| `fetch_metadata.py` | WMO OSCAR (≈63k stations) + IOC sea level station list: positions, names, DCP ids |
| `decode_bufr.py` | BUFR (`wis2/`, `gts/IO`, `gts/ISS`, `marine-weather/`) with ecCodes; profiles; DART; repairs bad lengths |
| `decode_crex.py` | CREX sea level (`gts/SZ`): BoM/NZ D06025, China D06022, D06019+30, JMA (Vanuatu), NZ DART |
| `decode_tac.py` | SHIP + SYNOP (pymetdecoder + section 222), BUOY, TESAC, BATHY, TRACKOB |
| `decode_dcp.py` | raw satellite messages: DART heights, IOC-registered tide gauges (raw readings, no datum) |
| `build_products.py` | station list, groups, de-duplication, QC → `out/` |
| `export_web.py` | `out/` → `/wis2` page files |
| `update_store.py` / `erddap_export.py` / `push_erddap.sh` | hourly ERDDAP job (above) |

Station ids: WIGOS id in the data → `0-22000-0-<WMO number>` (buoys, floats) → `0-20000-0-<BBSSS>` →
`tide:<code>` → ship call sign → `name:<station name>`. Groups follow the WIS2 ocean platform list (BUFR buoy
type first, then templates and numbering). Formats without full documentation were checked against the
data (overlapping messages agree; raw DART text matches the BUFR copies).

Coverage on the 25 Nov 2026 sample: 86,882 of 89,717 files (96.8%) yield data → 4,051 stations. Not
plotted: empty bulletins (807), raw DCP messages from 66 platforms in neither IOC nor OSCAR (1,749;
`work/dcp_unplaced.json`), corrupt duplicate copies, all-missing BUFR, undecodable SHIP reports, and 3
stations with no known position (`out/summary.json`).
