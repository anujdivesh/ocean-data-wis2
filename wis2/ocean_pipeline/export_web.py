"""Static files for the /wis2 page, from build_products.py output.

    .venv/bin/python export_web.py out ../../Foss/maplibre-parquet/public/wis2-ocean

Writes
  meta.json              time coverage + counts
  stations.json          one object per station (ids, metadata, last position, latest values)
  series/<idx>.json      that station's reports, column-wise: {t, lat, lon, values: {VAR: [...]}}
  profiles/<idx>.json    that station's profiles: [{time, lat, lon, depth, temp, sal}, ...]
Splitting per station keeps a click on the map to one small request.
"""
import glob
import json
import os
import shutil
import sys
from collections import defaultdict
from datetime import datetime, timezone

VARS = ["SST", "AT", "DPT", "RH", "SLP", "W", "D", "WH", "WP", "SH", "OSV", "SL", "WCH"]


def table(path):
    t = json.load(open(path))["table"]
    cols = t["columnNames"]
    return [dict(zip(cols, r)) for r in t["rows"]]


def epoch(iso):
    return int(datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp())


def dump(path, obj):
    with open(path, "w") as f:
        json.dump(obj, f, separators=(",", ":"), allow_nan=False)


def main():
    src, dst = sys.argv[1], sys.argv[2]
    shutil.rmtree(dst, ignore_errors=True)
    os.makedirs(f"{dst}/series")
    os.makedirs(f"{dst}/profiles")

    summary = json.load(open(f"{src}/summary.json"))
    stations = table(f"{src}/stations.json")

    # reports per station
    series = defaultdict(lambda: {"t": [], "lat": [], "lon": [], "values": {v: [] for v in VARS}})
    for path in sorted(glob.glob(f"{src}/reports/*.json")):
        for r in table(path):
            s = series[r["station_idx"]]
            s["t"].append(epoch(r["time"]))
            s["lat"].append(r["latitude"])
            s["lon"].append(r["longitude"])
            for v in VARS:
                s["values"][v].append(r.get(v))

    # profiles per station, levels grouped by profile_id
    profiles = defaultdict(dict)
    for r in table(f"{src}/profiles.json"):
        p = profiles[r["station_idx"]].setdefault(r["profile_id"], {
            "time": r["time"], "lat": r["latitude"], "lon": r["longitude"], "depth": [], "temp": [], "sal": []})
        p["depth"].append(r["depth"])
        p["temp"].append(r["TEMP"])
        p["sal"].append(r["PSAL"])

    out_stations = []
    for st in stations:
        idx = st["station_idx"]
        s = series.get(idx)
        profs = sorted(profiles.get(idx, {}).values(), key=lambda p: p["time"])
        if s is None and profs:
            # profile-only platforms (Argo): positions from the profiles give the track
            s = {"t": [epoch(p["time"]) for p in profs], "lat": [p["lat"] for p in profs],
                 "lon": [p["lon"] for p in profs], "values": {v: [] for v in VARS}}
        if s is not None:
            order = sorted(range(len(s["t"])), key=lambda i: s["t"][i])
            out = {"t": [s["t"][i] for i in order], "lat": [s["lat"][i] for i in order],
                   "lon": [s["lon"][i] for i in order], "values": {}}
            for v in VARS:
                col = s["values"][v]
                if col and any(x is not None for x in col):
                    out["values"][v] = [col[i] for i in order]
            dump(f"{dst}/series/{idx}.json", out)
        if profs:
            dump(f"{dst}/profiles/{idx}.json", profs)

        latest = {v: [st[f"last_{v}"], st[f"last_{v}_time"]] for v in VARS if st.get(f"last_{v}") is not None}
        out_stations.append({
            "idx": idx, "id": st["station"], "wigos_id": st["wigos_id"], "wmo_id": st["wmo_id"],
            "call_sign": st["call_sign"], "group": st["group"], "platform_name": st["platform_name"],
            "platform_type": st["platform_type"], "platform_model": st["platform_model"],
            "platform_serial": st["platform_serial"], "transmitter_id": st["transmitter_id"],
            "agency": st["agency"], "tide_station_id": st.get("tide_station_id"), "sea_level_reference": st.get("sea_level_reference"), "gts_sender": st.get("gts_sender"), "moving": bool(st["moving"]), "first_seen": st["first_seen"],
            "last_seen": st["time"], "lat": st["latitude"], "lon": st["longitude"], "n_reports": st["n_reports"],
            "median_interval_min": st["median_interval_min"], "vars": st["variables_reported"],
            "sources": st["sources"], "n_profiles": st["n_profiles"], "latest": latest,
        })
    dump(f"{dst}/stations.json", out_stations)
    dump(f"{dst}/meta.json", {
        "time_coverage_start": summary["time_coverage_start"],
        "time_coverage_end": summary["time_coverage_end"],
        "generated_utc": summary["generated_utc"],
        "stations": summary["stations"],
        "stations_by_group": summary["stations_by_group"],
        "profiles": summary["profiles"],
    })
    n_series = len(os.listdir(f"{dst}/series"))
    n_prof = len(os.listdir(f"{dst}/profiles"))
    print(f"{len(out_stations)} stations, {n_series} series files, {n_prof} profile files -> {dst}")


if __name__ == "__main__":
    main()
