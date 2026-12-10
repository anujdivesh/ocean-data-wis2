"""COSPPAC tide gauges -> rolling 30-day store (1-minute data), read by wis2/ocean_pipeline/erddap_export.py.

    python fetch_cosppac.py                     # new data since the last run (cron, hourly)
    python fetch_cosppac.py --days 30           # first run / refill: the last N days for every station
    python fetch_cosppac.py --refresh-stations  # download the station list again

Writes (in DATA_DIR, default ./data):
    stations.json              the station list from the API (downloaded once)
    state.json                 last reading time per station
    store/YYYY-MM-DD.parquet   one row per station and minute: SL, SST, AT, SLP, W, D

Settings (environment): COSPPAC_API (default https://sea-level-dev.cosppac.cloud/api), COSPPAC_DATA_DIR,
COSPPAC_KEEP_DAYS (30), COSPPAC_CACERT (CA bundle, e.g. behind TLS inspection).
"""
import argparse
import datetime as dt
import fcntl
import glob
import json
import os
import ssl
import sys
import time
import urllib.parse
import urllib.request

import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
API = os.environ.get("COSPPAC_API", "https://sea-level-dev.cosppac.cloud/api").rstrip("/")
DATA_DIR = os.environ.get("COSPPAC_DATA_DIR", os.path.join(HERE, "data"))
STORE = os.path.join(DATA_DIR, "store")
STATIONS = os.path.join(DATA_DIR, "stations.json")
STATE = os.path.join(DATA_DIR, "state.json")
KEEP_DAYS = int(os.environ.get("COSPPAC_KEEP_DAYS", "30"))
OVERLAP = dt.timedelta(hours=3)     # re-read the last 3 h each run: late readings fill in, repeats are merged
CHUNK = dt.timedelta(days=10)       # longest time range asked for in one request

# API field -> store column (names used by the WIS2 ERDDAP table), with the field's QC flag
FIELDS = {"wtr_level": "SL", "wtr_temp": "SST", "air_temp": "AT", "pressure": "SLP", "wind_spd": "W", "wind_dir": "D"}
VALID = {"SST": (-2.5, 40), "AT": (-60, 50), "SLP": (870, 1085), "W": (0, 75), "D": (0, 360), "SL": (-20, 20)}
COLUMNS = ["station", "stn_num", "time", "latitude", "longitude"] + list(FIELDS.values())


def get_json(path, **params):
    url = f"{API}/{path}" + ("?" + urllib.parse.urlencode(params) if params else "")
    ctx = ssl.create_default_context(cafile=os.environ.get("COSPPAC_CACERT") or None)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, timeout=300, context=ctx) as r:
                return json.load(r)
        except Exception as e:
            if attempt == 2:
                raise RuntimeError(f"{url}: {e}") from e
            time.sleep(10 * (attempt + 1))


def load_json(path, default):
    return json.load(open(path)) if os.path.exists(path) else default


def save_json(path, obj):
    with open(path + ".tmp", "w") as f:
        json.dump(obj, f, indent=1)
    os.replace(path + ".tmp", path)


def fetch_station(stn, start, end):
    """Readings of one station between start and end (UTC), as store rows."""
    fields = ",".join(["utc"] + [x for f in FIELDS for x in (f, f + "_qc")])
    rows, flagged = [], 0
    t = start
    while t < end:
        t2 = min(t + CHUNK, end)
        data = get_json("get_obs_ext", stn_num=stn["stn_num"], fields=fields, step=1,
                        start_time=t.strftime("%Y-%m-%dT%H:%M:%SZ"), end_time=t2.strftime("%Y-%m-%dT%H:%M:%SZ"))
        for o in data if isinstance(data, list) else []:
            row = {"time": o["utc"]}
            for f, col in FIELDS.items():
                v, qc = o.get(f), o.get(f + "_qc")
                if v is not None and qc not in (0, None):
                    v, flagged = None, flagged + 1   # flagged by COSPPAC QC
                if v is not None and not (VALID[col][0] <= v <= VALID[col][1]):
                    v = None
                row[col] = v
            rows.append(row)
        t = t2
    if not rows:
        return pd.DataFrame(columns=COLUMNS), flagged
    df = pd.DataFrame(rows)
    df["time"] = pd.to_datetime(df["time"], utc=True)
    lon = float(stn["longitude"])
    df["station"] = f"cosppac:{stn['stn_num']}"
    df["stn_num"] = str(stn["stn_num"])
    df["latitude"] = float(stn["latitude"])
    df["longitude"] = lon - 360 if lon > 180 else lon
    for col in FIELDS.values():
        df[col] = pd.to_numeric(df[col], errors="coerce").astype("float64")
    df = df[df[list(FIELDS.values())].notna().any(axis=1)]
    return df[COLUMNS], flagged


def write_store(new):
    """Merge new rows into the day files (a repeated station + minute keeps the newest values)."""
    os.makedirs(STORE, exist_ok=True)
    days = 0
    for day, part in new.groupby(new["time"].dt.strftime("%Y-%m-%d")):
        path = os.path.join(STORE, f"{day}.parquet")
        if os.path.exists(path):
            part = pd.concat([pd.read_parquet(path), part], ignore_index=True)
        part = part.drop_duplicates(["station", "time"], keep="last").sort_values(["station", "time"])
        part.to_parquet(path + ".tmp", index=False)
        os.replace(path + ".tmp", path)
        days += 1
    return days


def apply_retention():
    first = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=KEEP_DAYS + 1)).strftime("%Y-%m-%d")
    old = [f for f in glob.glob(os.path.join(STORE, "*.parquet")) if os.path.basename(f)[:10] < first]
    for f in old:
        os.remove(f)
    return len(old)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=int, help="fetch the last N days for every station (first run / refill)")
    ap.add_argument("--refresh-stations", action="store_true", help="download the station list again")
    args = ap.parse_args()

    os.makedirs(DATA_DIR, exist_ok=True)
    lock = open(os.path.join(DATA_DIR, ".lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("previous run still in progress; exiting")
        return

    if args.refresh_stations or not os.path.exists(STATIONS):
        save_json(STATIONS, get_json("stations/"))
    stations = load_json(STATIONS, [])
    state = load_json(STATE, {})
    now = dt.datetime.now(dt.timezone.utc).replace(second=0, microsecond=0)
    oldest = now - dt.timedelta(days=args.days or KEEP_DAYS)

    parts, flagged, failed = [], 0, []
    for stn in stations:
        sid = str(stn["stn_num"])
        last = state.get(sid)
        start = oldest if args.days or not last else max(oldest, dt.datetime.fromisoformat(last) - OVERLAP)
        try:
            df, n_flag = fetch_station(stn, start, now)
        except Exception as e:
            failed.append(sid)
            print(f"  {sid} {stn.get('disp_name')}: FAILED {e}")
            continue
        flagged += n_flag
        if len(df):
            parts.append(df)
            state[sid] = max(df["time"].max().isoformat(), state.get(sid, ""))
    new = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(columns=COLUMNS)
    days = write_store(new) if len(new) else 0
    removed = apply_retention()
    save_json(STATE, state)
    print(f"{dt.datetime.now(dt.timezone.utc):%Y-%m-%d %H:%M} UTC  cosppac: {len(stations)} stations, {len(new)} readings into {days} day file(s)"
          f"{f', {flagged} values flagged by QC' if flagged else ''}, retention removed {removed} day file(s)"
          f"{', FAILED: ' + ' '.join(failed) if failed else ''}")
    if failed and len(failed) == len(stations):
        sys.exit(1)


if __name__ == "__main__":
    main()
