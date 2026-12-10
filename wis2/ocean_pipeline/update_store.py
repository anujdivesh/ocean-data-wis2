"""Hourly, incremental: decode newly downloaded WIS2 files into a rolling 30-day store.

    python update_store.py <downloads/ocean>              # files that arrived since the last run
    python update_store.py <downloads/ocean> --backfill   # every file of the last WIS2_KEEP_DAYS days

Store (WIS2_DATA_DIR, default ./data next to this script):
    store/YYYY-MM-DD.parquet   one row per (station, time) report: position, variables, sources, profile
    registry.json              stations: permanent station_idx, ids, metadata, group votes, last position
    state.json                 watermark (start time of the last successful run)

Each run: new files (mtime after the watermark, in the newest download-day folders) are linked into a
staging tree and decoded with the same decoders as build_wis2_ocean.sh; records are resolved to stations
with build_products.py's rules, merged into the day files (one platform + one time = one report, whichever
channel it came by), and days older than WIS2_KEEP_DAYS (default 30) are deleted.
"""
import argparse
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import warnings
from collections import Counter

import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import build_products as bp  # noqa: E402

DATA_DIR = os.environ.get("WIS2_DATA_DIR", os.path.join(HERE, "data"))
STORE = os.path.join(DATA_DIR, "store")
REGISTRY = os.path.join(DATA_DIR, "registry.json")
STATE = os.path.join(DATA_DIR, "state.json")
META = os.path.join(DATA_DIR, "metadata")
KEEP_DAYS = int(os.environ.get("WIS2_KEEP_DAYS", "30"))
BATCH_FILES = int(os.environ.get("WIS2_BATCH_FILES", "5000"))  # files decoded and merged per batch
OVERLAP_S = 600  # re-scan files written up to 10 min before the watermark (merging makes repeats harmless)
META_FIELDS = ("marineObservingPlatformIdentifier", "buoyOrPlatformIdentifier", "stationOrSiteName", "longStationName",
               "observingPlatformManufacturerModel", "observingPlatformManufacturerSerialNumber",
               "platformTransmitterIdNumber", "imoNumber", "agencyInChargeOfOperatingObservingPlatform",
               "tideStationIdentification", "gtsHeader")


def utcnow():
    return dt.datetime.now(dt.timezone.utc)


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, separators=(",", ":"))
    os.replace(tmp, path)


# ------------------------------------------------------------------------------------------------ new files
DATE_DIR = re.compile(r"(\d{4})/(\d{2})/(\d{2})$")


def new_files(src, since, first_day):
    """Relative paths of files under the YYYY/MM/DD download folders from first_day on, modified after since."""
    out = []
    for dp, dirs, files in os.walk(src):
        rel = os.path.relpath(dp, src).replace(os.sep, "/")
        m = DATE_DIR.search(rel)
        if m:
            dirs[:] = []
            try:
                day = dt.date(*(int(x) for x in m.groups()))
            except ValueError:
                continue
            if day < first_day:
                continue
            for f in files:
                if f.startswith("."):
                    continue
                p = os.path.join(dp, f)
                try:
                    if os.path.getmtime(p) > since:
                        out.append(os.path.join(rel, f))
                except OSError:
                    pass
        else:  # prune year / month folders that are entirely too old
            parts = rel.split("/")
            ym = [x for x in parts if x.isdigit()]
            if len(ym) >= 2 and len(ym[-1]) == 2 and len(ym[-2]) == 4:
                y, mo = int(ym[-2]), int(ym[-1])
                if (y, mo) < (first_day.year, first_day.month):
                    dirs[:] = []
    return out


def decode(src, rels, work):
    """Link the files into work/stage (same relative paths, which the decoders rely on) and decode them."""
    stage = os.path.join(work, "stage")
    for rel in rels:
        dst = os.path.join(stage, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        os.symlink(os.path.join(src, rel), dst)
    py = sys.executable
    outs = {k: os.path.join(work, f"{k}.jsonl") for k in ("bufr", "crex", "tac", "dcp")}
    steps = [
        [py, os.path.join(HERE, "decode_bufr.py"), stage, outs["bufr"]],
        [py, os.path.join(HERE, "decode_crex.py"), stage, outs["crex"]],
        [py, os.path.join(HERE, "decode_tac.py"), stage, outs["tac"]],
        [py, os.path.join(HERE, "decode_dcp.py"), stage, META, outs["dcp"]],
    ]
    for cmd in steps:
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            sys.exit(f"{os.path.basename(cmd[1])} failed:\n{r.stderr[-2000:]}")
        print("  " + r.stdout.strip().splitlines()[0] if r.stdout.strip() else f"  {os.path.basename(cmd[1])}: no output")
    records = []
    for p in outs.values():
        if os.path.exists(p):
            with open(p) as f:
                records += [json.loads(line) for line in f]
    return records


# ------------------------------------------------------------------------------------------------ stations
def resolve(records, reg, oscar, now, stats):
    """Station id, position, QC for each record; updates the registry. Returns report rows."""
    cutoff = now - dt.timedelta(days=KEEP_DAYS)
    alias = reg.setdefault("alias", {})
    stations = reg.setdefault("stations", {})
    for r in records:  # a real WIGOS id next to a WMO number / call sign links them (as build_products)
        w = bp.wigos_of(r)
        if w and not w.startswith(("0-22000-0-", "0-20000-0-")):
            n = bp.wmo_number_of(r)
            if n:
                alias[f"0-22000-0-{n}"] = w
            cs = bp.callsign_of(r)
            if cs:
                alias[f"callsign:{cs}"] = w
    def sid_of(r):
        w, cs = bp.wigos_of(r), bp.callsign_of(r)
        if w:
            return alias.get(w, w)
        if r.get("tideStationIdentification"):
            return f"tide:{r['tideStationIdentification']}"
        if cs:
            return alias.get(f"callsign:{cs}", cs)
        if r.get("stationOrSiteName") or r.get("longStationName"):
            return f"name:{(r.get('stationOrSiteName') or r.get('longStationName')).strip()}"
        return None

    # latest reported position per station in this batch, so a positionless report (DART heights, land
    # SYNOP) is placed even when its station's position report comes later in the same batch
    batch_pos = {}
    for r in records:
        r["_sid"] = sid_of(r)
        if r["_sid"] and r.get("lat") is not None and r.get("lon") is not None:
            if r.get("time", "") >= batch_pos.get(r["_sid"], ("",))[0]:
                batch_pos[r["_sid"]] = (r.get("time", ""), r["lat"], r["lon"])
    rows = []
    for r in records:
        try:
            t = dt.datetime.strptime(r["time"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
        except (KeyError, ValueError):
            stats["bad time"] += 1
            continue
        if t < cutoff or t > now + dt.timedelta(hours=2):
            stats[f"outside the {KEEP_DAYS}-day window"] += 1
            continue
        sid = r["_sid"]
        cs = bp.callsign_of(r)
        if not sid:
            stats["anonymous"] += 1
            continue
        st = stations.get(sid)
        if st is None:
            st = stations[sid] = {"idx": reg.setdefault("next_idx", 0), "votes": {}, "buoy_types": {}, "meta": {}}
            reg["next_idx"] += 1
        lat, lon = r.get("lat"), r.get("lon")
        from_station = False
        if lat is None or lon is None:
            if st.get("lat") is not None:
                lat, lon, from_station = st["lat"], st["lon"], True
            elif sid in batch_pos:
                lat, lon, from_station = batch_pos[sid][1], batch_pos[sid][2], True
            elif sid in oscar and oscar[sid].get("lat") is not None:
                lat, lon, from_station = oscar[sid]["lat"], oscar[sid]["lon"], True
            else:
                stats["no position (station not placed yet)"] += 1
                continue
        for v, (lo, hi) in bp.VALID_RANGE.items():
            if r.get(v) is not None and not (lo <= r[v] <= hi):
                stats[f"QC rejected {v}"] += 1
                r[v] = None
        # registry
        g = bp.group_from_record(r)
        st["votes"][g] = st["votes"].get(g, 0) + 1
        if bp.group_from_buoy_type(r.get("dataBuoyType")):
            k = str(r["dataBuoyType"])
            st["buoy_types"][k] = st["buoy_types"].get(k, 0) + 1
        if r.get("deepOceanTsunameterType") is not None:
            st["dart"] = True
        if r.get("rawGauge"):
            st["raw_gauge"] = True
        cs_raw = r.get("shipOrMobileLandStationIdentifier")
        if cs and not st["meta"].get("call_sign"):
            st["meta"]["call_sign"] = cs
        if cs_raw and not st["meta"].get("callsign_raw"):
            st["meta"]["callsign_raw"] = str(cs_raw)
        for k in META_FIELDS:
            if r.get(k) not in (None, "") and k not in st["meta"]:
                st["meta"][k] = r[k]
        if not from_station:
            st["lat_min"] = min(st.get("lat_min", lat), lat)
            st["lat_max"] = max(st.get("lat_max", lat), lat)
            st["lon_min"] = min(st.get("lon_min", lon), lon)
            st["lon_max"] = max(st.get("lon_max", lon), lon)
            if r["time"] >= st.get("pos_time", ""):
                st["lat"], st["lon"], st["pos_time"] = lat, lon, r["time"]
        st["first"] = min(st.get("first", r["time"]), r["time"])
        st["last"] = max(st.get("last", r["time"]), r["time"])
        row = {"station": sid, "time": r["time"], "latitude": float(lat), "longitude": float(lon),
               "prec": -1 if from_station else bp.precision(lat), "sources": r.get("folder", ""),
               "profile": json.dumps(r["profile"]) if r.get("profile") else None}
        for v in bp.VARS:
            row[v] = r.get(v)
        rows.append(row)
    return rows


# ------------------------------------------------------------------------------------------------ store
def merge(rows):
    """Merge report rows into the day files: one row per (station, time); keep the most precise position,
    the first non-missing value of every variable, the longest profile, and the union of sources."""
    if not rows:
        return set()
    new = pd.DataFrame(rows)
    new["time"] = pd.to_datetime(new["time"], utc=True)
    new["day"] = new["time"].dt.strftime("%Y-%m-%d")
    os.makedirs(STORE, exist_ok=True)
    days = set()
    for day, part in new.groupby("day"):
        path = os.path.join(STORE, f"{day}.parquet")
        part = part.drop(columns="day")
        if os.path.exists(path):
            with warnings.catch_warnings():  # pandas FutureWarning about all-NA columns: harmless here
                warnings.simplefilter("ignore", FutureWarning)
                part = pd.concat([pd.read_parquet(path), part], ignore_index=True)
        part["_plen"] = part["profile"].fillna("").str.len()
        part = part.sort_values(["prec", "_plen"], ascending=False, kind="stable")
        grp = part.groupby(["station", "time"], sort=False)
        merged = grp.first()
        dup = grp.size() > 1
        if dup.any():
            keys = dup[dup].index
            src = part.set_index(["station", "time"]).loc[keys, "sources"]
            merged.loc[keys, "sources"] = src.groupby(level=[0, 1]).agg(
                lambda s: ",".join(sorted({x for v in s for x in str(v).split(",") if x})))
        merged = merged.drop(columns="_plen").reset_index().sort_values(["station", "time"])
        for v in bp.VARS:
            merged[v] = merged[v].astype("float64")
        tmp = path + ".tmp"
        merged.to_parquet(tmp, index=False)
        os.replace(tmp, path)
        days.add(day)
    return days


def prune(reg, now):
    """Delete day files and registry stations older than the retention window."""
    first_day = (now - dt.timedelta(days=KEEP_DAYS)).date()
    removed = 0
    if os.path.isdir(STORE):
        for f in os.listdir(STORE):
            m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})\.parquet", f)
            if m and dt.date.fromisoformat(m.group(1)) < first_day:
                os.remove(os.path.join(STORE, f))
                removed += 1
    cutoff = (now - dt.timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    old = [sid for sid, st in reg.get("stations", {}).items() if st.get("last", "") < cutoff]
    for sid in old:
        del reg["stations"][sid]  # station_idx values are never reused (next_idx only grows)
    return removed, len(old)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("downloads", help="the downloader's downloads/ocean folder")
    ap.add_argument("--backfill", action="store_true", help=f"decode every file of the last {KEEP_DAYS} days")
    args = ap.parse_args()
    os.makedirs(DATA_DIR, exist_ok=True)
    if not os.path.exists(os.path.join(META, "oscar.json")):
        subprocess.run([sys.executable, os.path.join(HERE, "fetch_metadata.py"), META], check=True)

    now = utcnow()
    state = load_json(STATE, {})
    reg = load_json(REGISTRY, {"next_idx": 0, "stations": {}, "alias": {}})
    if args.backfill or "watermark" not in state:
        since, first_day = 0, (now - dt.timedelta(days=KEEP_DAYS)).date()
    else:
        since, first_day = state["watermark"] - OVERLAP_S, (now - dt.timedelta(days=1)).date()
    src = os.path.abspath(args.downloads)
    rels = new_files(src, since, first_day)
    print(f"new files: {len(rels)}")
    stats = Counter()
    if rels:
        # batches (oldest download day first) keep memory bounded: a backfill of many days would not fit
        rels.sort(key=lambda r: (DATE_DIR.search(os.path.dirname(r).replace(os.sep, "/")) or [""])[0] + r)
        batches = [rels[i:i + BATCH_FILES] for i in range(0, len(rels), BATCH_FILES)]
        oscar, _ = bp.load_metadata(META)
        n_rec = n_rows = 0
        touched = set()
        for b, batch in enumerate(batches, 1):
            work = tempfile.mkdtemp(prefix="wis2_store_")
            try:
                records = decode(src, batch, work)
            finally:
                shutil.rmtree(work, ignore_errors=True)
            rows = resolve(records, reg, oscar, now, stats)
            touched |= merge(rows)
            n_rec, n_rows = n_rec + len(records), n_rows + len(rows)
            if len(batches) > 1:
                print(f"batch {b}/{len(batches)}: {len(batch)} files, {len(records)} records -> {len(rows)} reports")
                save_json(REGISTRY, reg)  # an interrupted backfill keeps what it merged
            del records, rows
        print(f"records: {n_rec} -> reports: {n_rows} into {len(touched)} day file(s)")
    removed_days, removed_st = prune(reg, now)
    if removed_days or removed_st:
        print(f"retention ({KEEP_DAYS} days): removed {removed_days} day file(s), {removed_st} station(s)")
    for k, n in sorted(stats.items()):
        print(f"  {n:7d}  {k}")
    save_json(REGISTRY, reg)
    state["watermark"] = now.timestamp()
    state["last_run"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    save_json(STATE, state)


if __name__ == "__main__":
    main()
