"""Station list + station-tagged observations from the decoders' output.

    .venv/bin/python build_products.py --metadata work/metadata \
        work/obs.jsonl work/obs_crex.jsonl \
        work/obs_tac.jsonl work/obs_dcp.jsonl out

Step 1 - station list: every observation is resolved to one station id (a WIGOS id when one is known
or can be built from a WMO number, otherwise the ship call sign), and each station gets a group,
name, platform type and metadata.
Step 2 - tagging: every observation and profile is tagged with its station_idx and duplicates
(the same report arriving via GTS and native WIS2, or via both gateways) are merged.

Outputs mirror the ERDDAP datasets the /obs page already reads (icoads_nrt_stations, icoads_nrt_<group>),
in ERDDAP's own .json table layout, plus GeoJSON copies:
  stations.json / stations.geojson
  reports/<group>.json / reports/<group>.geojson
  profiles.json (one row per depth level) / profiles.geojson (one point per profile)
  summary.json
"""
import datetime as dt
import json
import os
import re
import shutil
import statistics
import sys
from collections import Counter, defaultdict

VARS = ["SST", "AT", "DPT", "RH", "SLP", "W", "D", "WH", "WP", "SH", "OSV", "SL", "WCH"]
UNITS = {"SST": "degree_C", "AT": "degree_C", "DPT": "degree_C", "RH": "percent", "SLP": "hPa", "W": "m s-1",
         "D": "degrees_true", "WH": "m", "WP": "s", "SH": "m", "OSV": "PSU", "SL": "m", "WCH": "m"}
# gross range check: values outside are physically implausible for these platforms and are dropped
# (SL and WCH are left alone - their datum depends on the station)
VALID_RANGE = {"SST": (-2.5, 40), "AT": (-60, 50), "DPT": (-60, 40), "RH": (1, 101), "SLP": (870, 1085),
               "W": (0, 75), "D": (0, 360), "WH": (0, 25), "WP": (0, 30), "SH": (0, 25), "OSV": (2, 42)}

# WMO BUFR code table 0 02 149 (type of data buoy) -> /obs page group
BUOY_TYPE_NAMES = {
    0: "Unspecified drifting buoy", 1: "Standard Lagrangian drifter (GDP)", 2: "FGGE drifting buoy",
    3: "Wind-measuring FGGE drifting buoy", 4: "Ice drifter", 5: "SVPG drifter with GPS", 6: "SVP-HR drifter",
    8: "Unspecified subsurface float", 9: "SOFAR float", 10: "ALACE float", 11: "MARVOR float", 12: "RAFOS float",
    13: "PROVOR float", 14: "SOLO float", 15: "APEX float", 16: "Unspecified moored buoy", 17: "NOMAD buoy",
    18: "3-metre discus buoy", 19: "10-12-metre discus buoy", 20: "ODAS 30 series buoy", 21: "ATLAS mooring (TAO)",
    22: "TRITON buoy", 23: "Flex mooring", 24: "Omnidirectional waverider", 25: "Directional waverider",
    26: "Subsurface Argo float", 27: "PALACE float", 28: "NEMO float", 29: "NINJA float",
    30: "Ice buoy/float (POPS or ITP)", 34: "Oceanographic mooring", 35: "Meteorological mooring",
    36: "Multidisciplinary mooring (OceanSITES)", 37: "Tide gauge or tsunami buoy mooring", 38: "Ice beacon",
    39: "Ice mass balance buoy",
}


# Platform groups follow the WIS2 ocean platform types (topic hierarchy ocean/surface-based-observations/*):
# ships, drifting buoys, sea ice buoys, moored buoys, wave buoys, fixed platforms, tide gauges, DART
# (tsunami buoys), Argo (drifting ocean profilers), gliders (autonomous underwater vehicles).
GROUPS = ["Ship", "Drifting buoy", "Sea ice buoy", "Moored buoy", "Wave buoy", "Platform / rig", "Tide gauge",
          "DART tsunami buoy", "Argo float", "Glider", "Coastal station", "Unknown"]


def group_from_buoy_type(t):
    """WMO BUFR code table 0 02 149 -> group."""
    if t is None:
        return None
    if t in (0, 1, 2, 3, 5, 6):
        return "Drifting buoy"
    if t in (4, 30, 38, 39):
        return "Sea ice buoy"
    if 8 <= t <= 15 or 26 <= t <= 29:
        return "Argo float"  # subsurface / profiling floats (APEX, PROVOR, SOLO, NINJA, ...)
    if 16 <= t <= 23 or t in (34, 35, 36):
        return "Moored buoy"  # includes TAO/TRITON (21-23) and OceanSITES moorings
    if t in (24, 25):
        return "Wave buoy"  # waveriders
    if t == 37:
        return "Tide gauge"
    return None


def group_from_record(r):
    if r.get("tideStationIdentification"):
        return "Tide gauge"  # CREX / DCP sea-level bulletins
    tmpl = set(r["template"].split())
    if tmpl & {"306028", "306030", "D06028", "D06030", "DART"} or r.get("deepOceanTsunameterType") is not None:
        return "DART tsunami buoy"
    if r["template"] == "TAC SYNOP":
        return "Coastal station"  # land/island SYNOP filed under ship bulletin headings
    g = group_from_buoy_type(r.get("dataBuoyType"))
    if g:
        return g
    if "308015" in tmpl:
        return "Wave buoy"  # wave spectra
    if "315009" in tmpl:
        return "Drifting buoy"
    if tmpl & {"315008", "315011"}:
        return "Moored buoy"
    if "315003" in tmpl:
        return "Argo float"
    if r.get("blockNumber") is not None and r.get("stationNumber") is not None and "308009" in tmpl:
        return "Platform / rig"  # ship template sent under a fixed WMO station number: offshore platform
    n = numeric_callsign(r)
    if n and len(n) == 5:
        return "Moored buoy" if int(n[2:]) < 500 else "Drifting buoy"
    if tmpl & {"308009", "315004", "301093"} or (r.get("shipOrMobileLandStationIdentifier") and not r.get("marineObservingPlatformIdentifier")):
        return "Ship"
    if r.get("blockNumber") is not None and r.get("stationNumber") is not None:
        return "Coastal station"
    if r.get("tacBuoyHint"):  # SHIP/BUOY code from a 5-digit WMO buoy number: 001-499 fixed, 500-999 drifting
        return "Moored buoy" if r["tacBuoyHint"] == "moored" else "Drifting buoy"
    return "Unknown"


def station_group(recs):
    """An explicit BUFR buoy type beats inference from templates or number ranges."""
    types = Counter(r["dataBuoyType"] for r in recs if group_from_buoy_type(r.get("dataBuoyType")))
    if any(group_from_record(r) == "DART tsunami buoy" for r in recs):
        return "DART tsunami buoy"
    if types:
        return group_from_buoy_type(types.most_common(1)[0][0])
    group = Counter(group_from_record(r) for r in recs).most_common(1)[0][0]
    if group == "Ship":
        # NOAA C-MAN coastal automated stations (e.g. BURL1) report in SHIP code with a 4-letter + digit id,
        # like many real ship call signs - so only a station that never moves counts as one
        cs = next((str(r.get("shipOrMobileLandStationIdentifier")) for r in recs if r.get("shipOrMobileLandStationIdentifier")), "")
        pos = [(r["lat"], r["lon"]) for r in recs if r.get("lat") is not None]
        fixed = len(pos) >= 3 and max(p[0] for p in pos) - min(p[0] for p in pos) <= 0.05 \
            and max(p[1] for p in pos) - min(p[1] for p in pos) <= 0.05
        if fixed and re.fullmatch(r"[A-Z]{4}\d", cs):
            return "Coastal station"
    return group


def precision(v):
    """Decimal places a position was reported with (TAC 0.1 deg, BUFR 0.01-0.00001 deg)."""
    s = repr(v)
    return len(s.split(".")[1]) if "." in s else 0


def load_metadata(folder):
    """OSCAR (WIGOS id -> name, position, type) and IOC (tide gauge code -> name, position)."""
    oscar, ioc = {}, []
    if folder and os.path.exists(f"{folder}/oscar.json"):
        for st in json.load(open(f"{folder}/oscar.json")):
            for w in st.get("wigos") or []:
                if w:
                    oscar[w] = st
    if folder and os.path.exists(f"{folder}/ioc.json"):
        seen = set()
        for st in json.load(open(f"{folder}/ioc.json")):
            if st.get("Code") in seen or st.get("Lat") is None:
                continue
            seen.add(st["Code"])
            ioc.append(st)
    return oscar, ioc


def km(lat1, lon1, lat2, lon2):
    import math
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 12742 * math.asin(math.sqrt(a))


def ioc_name(code, lat, lon, ioc):
    """IOC location name for a tide gauge: by code, else the nearest IOC station within 3 km."""
    code = (code or "").lower()
    for st in ioc:
        if st["Code"].lower() == code:
            return st["Location"]
    best = min(ioc, key=lambda st: km(lat, lon, st["Lat"], st["Lon"]), default=None)
    return best["Location"] if best and km(lat, lon, best["Lat"], best["Lon"]) <= 3 else None


# GTS centres seen sending sea-level CREX (the sender, not necessarily the station operator)
GTS_SENDERS = {
    "AMMC": "AMMC (Bureau of Meteorology, Melbourne)", "NZKL": "NZKL (MetService, Wellington)",
    "BABJ": "BABJ (China Meteorological Administration, Beijing)", "FMEE": "FMEE (Météo-France, La Réunion)",
    "EUMS": "EUMS (EUMETSAT, data collection relay)", "WMKK": "WMKK (Malaysian Meteorological Department)",
    "RJTD": "RJTD (Japan Meteorological Agency, Tokyo)", "KWAL": "KWAL (NOAA NESDIS Wallops, GOES satellite relay)",
}

MOVING_GROUPS = {"Ship", "Drifting buoy", "Sea ice buoy", "Argo float", "Glider"}
# call signs some ships report instead of their own, for privacy - these can't be tracked as stations
MASKED_CALLSIGNS = {"SHIP", "BBXX", "MASKSTID", "MASK", "UNKNOWN", "XXXX", "0", "NIL"}


def wigos_of(r):
    """The WIGOS id this record carries or implies, or None."""
    if r.get("wigosLocalIdentifierCharacter") and r.get("wigosIssuerOfIdentifier") is not None:
        return (f"{r.get('wigosIdentifierSeries', 0)}-{r['wigosIssuerOfIdentifier']}-"
                f"{r.get('wigosIssueNumber', 0)}-{r['wigosLocalIdentifierCharacter']}")
    for k in ("marineObservingPlatformIdentifier", "buoyOrPlatformIdentifier"):
        if r.get(k) is not None:
            return f"0-22000-0-{int(r[k])}"
    if r.get("blockNumber") is not None and r.get("stationNumber") is not None:
        return f"0-20000-0-{int(r['blockNumber']):02d}{int(r['stationNumber']):03d}"
    n = numeric_callsign(r)
    if n:
        return f"0-22000-0-{n}"
    return None


def numeric_callsign(r):
    """A 5- or 7-digit 'call sign' is a WMO buoy/platform number (e.g. UK '62029' in ship BUFR)."""
    cs = str(r.get("shipOrMobileLandStationIdentifier") or "").strip()
    return cs if re.fullmatch(r"\d{5}|\d{7}", cs) else None


def callsign_of(r):
    cs = r.get("shipOrMobileLandStationIdentifier")
    if not cs or numeric_callsign(r):
        return None
    cs = str(cs).strip().upper()
    return None if cs in MASKED_CALLSIGNS or len(cs) < 3 else cs


def wmo_number_of(r):
    for k in ("marineObservingPlatformIdentifier", "buoyOrPlatformIdentifier"):
        if r.get(k) is not None:
            return str(int(r[k]))
    if r.get("blockNumber") is not None and r.get("stationNumber") is not None:
        return f"{int(r['blockNumber']):02d}{int(r['stationNumber']):03d}"
    return None


def iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(s):
    return dt.datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)


def erddap_table(columns, types, units, rows):
    return {"table": {"columnNames": columns, "columnTypes": types, "columnUnits": units, "rows": rows}}


def write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(obj, f, separators=(",", ":"), allow_nan=False)


def slug(group):
    return "".join(c if c.isalnum() else "_" for c in group.lower()).strip("_").replace("__", "_").replace("__", "_")


def main():
    args = sys.argv[1:]
    meta_dir = None
    if args and args[0] == "--metadata":
        meta_dir, args = args[1], args[2:]
    *sources, out = args  # the decoders' JSON-lines outputs, then the output folder
    oscar, ioc = load_metadata(meta_dir)
    records = [json.loads(line) for src in sources for line in open(src)]
    n_in = len(records)

    # drop impossible times: anything far from the bulk of the data (e.g. year 1950 placeholders)
    times = sorted(r["time"] for r in records)
    end = parse_time(times[int(len(times) * 0.999)])
    window_start = end - dt.timedelta(days=30)
    kept, bad_time = [], 0
    for r in records:
        t = parse_time(r["time"])
        if window_start <= t <= end + dt.timedelta(hours=2):
            r["_t"] = t
            kept.append(r)
        else:
            bad_time += 1
    records = kept
    data_end = max(r["_t"] for r in records)

    # ---------------------------------------------------------------- step 1: station list
    # a record carrying both a WIGOS id and a WMO number/call sign links the two, so reports of the
    # same platform with only one of them still land on the same station
    alias = {}
    for r in records:
        w = wigos_of(r)
        if w and not w.startswith(("0-22000-0-", "0-20000-0-")):  # a real (non-derived) WIGOS id
            n = wmo_number_of(r)
            if n:
                alias[f"0-22000-0-{n}"] = w
            cs = callsign_of(r)
            if cs:
                alias[f"callsign:{cs}"] = w
    for r in records:
        w = wigos_of(r)
        cs = callsign_of(r)
        if w:
            r["_sid"] = alias.get(w, w)
        elif r.get("tideStationIdentification"):
            # CREX tide gauges carry a network station code (not a WMO number), e.g. BoM Pacific "56130"
            r["_sid"] = f"tide:{r['tideStationIdentification']}"
        elif cs:
            r["_sid"] = alias.get(f"callsign:{cs}", cs)
        elif r.get("stationOrSiteName") or r.get("longStationName"):
            # e.g. Belgian WESTHINDER: BUFR with the WMO number missing but a station name
            r["_sid"] = f"name:{(r.get('stationOrSiteName') or r.get('longStationName')).strip()}"
        else:
            r["_sid"] = None

    anonymous = sum(1 for r in records if r["_sid"] is None)
    by_station = defaultdict(list)
    for r in records:
        if r["_sid"]:
            by_station[r["_sid"]].append(r)

    # positionless reports (DART data messages, land SYNOP, feeds that leave the position out) take the
    # station's latest known position, else its OSCAR position; a station placed by neither is dropped
    no_position, no_position_stations, from_oscar = 0, {}, 0
    for sid in list(by_station):
        recs = by_station[sid]
        known = sorted((r["_t"], r["lat"], r["lon"]) for r in recs if r.get("lat") is not None and r.get("lon") is not None)
        if not known and sid in oscar and oscar[sid].get("lat") is not None:
            known = [(recs[0]["_t"], oscar[sid]["lat"], oscar[sid]["lon"])]
            from_oscar += 1
        if not known:
            no_position += len(recs)
            no_position_stations[sid] = len(recs)
            del by_station[sid]
            continue
        for r in recs:
            if r.get("lat") is None or r.get("lon") is None:
                r["lat"], r["lon"] = known[-1][1], known[-1][2]
                r["position_from_station"] = True

    # gross range check
    qc_rejected = Counter()
    for recs in by_station.values():
        for r in recs:
            for v, (lo, hi) in VALID_RANGE.items():
                if r.get(v) is not None and not (lo <= r[v] <= hi):
                    qc_rejected[v] += 1
                    r[v] = None

    stations = []
    for sid, recs in by_station.items():
        group = station_group(recs)
        first = lambda k: next((r[k] for r in recs if r.get(k) not in (None, "")), None)  # noqa: E731
        o = oscar.get(sid) or {}
        name = first("stationOrSiteName") or first("longStationName")
        if not name and o.get("name") and not str(o["name"]).replace(" ", "").isdigit():
            name = o["name"]  # e.g. land SYNOP stations: OSCAR has the name, the report only the number
        if group == "Tide gauge" and not first("stationOrSiteName"):
            p = next(r for r in recs if r.get("lat") is not None)
            name = ioc_name(first("tideStationIdentification"), p["lat"], p["lon"], ioc) or name
        raw_gauge = any(r.get("rawGauge") for r in recs)
        buoy_type = Counter(r["dataBuoyType"] for r in recs if r.get("dataBuoyType") is not None).most_common(1)
        buoy_type = buoy_type[0][0] if buoy_type else None
        is_dart = any(r.get("deepOceanTsunameterType") is not None for r in recs)
        stations.append({
            "station": sid,
            "wigos_id": sid if "-" in sid and sid[0].isdigit() else None,
            "wmo_id": first("marineObservingPlatformIdentifier") or first("buoyOrPlatformIdentifier") or wmo_number_of(recs[0]),
            "call_sign": next((callsign_of(r) for r in recs if callsign_of(r)), None),
            "group": group,
            "platform_name": name,
            "platform_type_code": buoy_type,
            "platform_type": "DART tsunameter" if is_dart else BUOY_TYPE_NAMES.get(buoy_type) or (
                "Tide gauge (raw DCP reading)" if raw_gauge else "Tide gauge" if group == "Tide gauge" else o.get("type")),
            "platform_model": first("observingPlatformManufacturerModel"),
            "platform_serial": first("observingPlatformManufacturerSerialNumber"),
            "transmitter_id": first("platformTransmitterIdNumber"),
            "imo_number": first("imoNumber"),
            "agency": first("agencyInChargeOfOperatingObservingPlatform"),
            "tide_station_id": first("tideStationIdentification"),
            "sea_level_reference": ("raw gauge reading, no datum correction" if raw_gauge else
                                    "local chart datum" if group == "Tide gauge" else None),
            "gts_sender": (lambda h: GTS_SENDERS.get(h.split()[-1], h.split()[-1]) if h else None)(first("gtsHeader")),
            "moving": group in MOVING_GROUPS,
            "_recs": recs,
        })
    # stable index: by group, then id
    stations.sort(key=lambda s: (s["group"], s["station"]))
    for i, s in enumerate(stations):
        s["station_idx"] = i

    # ---------------------------------------------------------------- step 2: tag + de-duplicate
    reports_by_group = defaultdict(list)
    profiles = []
    n_merged = 0
    for s in stations:
        merged = {}
        for r in s.pop("_recs"):
            # one platform, one time = one report, whichever channel(s) it came by; keep the most precise
            # position (TAC SHIP reports 0.1 degree, BUFR copies of the same report 0.01 degree or better)
            key = r["time"]
            m = merged.get(key)
            if m is None:
                merged[key] = m = {"t": r["_t"], "lat": r["lat"], "lon": r["lon"], "prec": precision(r["lat"]),
                                   "sources": set(), "files": set(), "profile": None}
            else:
                n_merged += 1
                if not r.get("position_from_station") and precision(r["lat"]) > m["prec"]:
                    m["lat"], m["lon"], m["prec"] = r["lat"], r["lon"], precision(r["lat"])
            for v in VARS:
                if r.get(v) is not None and m.get(v) is None:
                    m[v] = r[v]
            m["sources"].add(r["folder"])
            m["files"].add(r["file"])
            if r.get("profile") and (m["profile"] is None or len(r["profile"]) > len(m["profile"])):
                m["profile"] = r["profile"]
                m["profile_meta"] = {k: r.get(k) for k in ("floatCycleNumber", "instrumentTypeForWaterTemperatureOrSalinityProfileMeasurement", "template")}
        reps = sorted(merged.values(), key=lambda m: m["t"])

        # station summary
        last = reps[-1]
        s["first_seen"] = iso(reps[0]["t"])
        s["time"] = iso(last["t"])
        s["latitude"], s["longitude"] = last["lat"], last["lon"]
        s["eez"] = None  # TODO: point-in-polygon against scripts/eez
        s["n_reports"] = len(reps)
        s["reports_24h"] = sum(1 for m in reps if m["t"] > data_end - dt.timedelta(hours=24))
        s["active_24h"] = int(s["reports_24h"] > 0)
        uniq_t = sorted({m["t"] for m in reps})
        gaps = [(b - a).total_seconds() / 60 for a, b in zip(uniq_t, uniq_t[1:])]
        s["median_interval_min"] = round(statistics.median(gaps), 1) if gaps else None
        reported = [v for v in VARS if any(m.get(v) is not None for m in reps)]
        s["variables_reported"] = ",".join(reported)
        for v in VARS:
            lv = next((m for m in reversed(reps) if m.get(v) is not None), None)
            s[f"last_{v}"] = lv[v] if lv else None
            s[f"last_{v}_time"] = iso(lv["t"]) if lv else None
        s["sources"] = ",".join(sorted({x for m in reps for x in m["sources"]}))
        s["n_profiles"] = sum(1 for m in reps if m["profile"])

        for m in reps:
            if any(m.get(v) is not None for v in VARS):
                reports_by_group[s["group"]].append((s, m))
            if m["profile"]:
                profiles.append((s, m))

    # ---------------------------------------------------------------- write
    shutil.rmtree(f"{out}/reports", ignore_errors=True)  # a group that disappears must not leave a stale file
    os.makedirs(out, exist_ok=True)
    meta_cols = ["station_idx", "station", "wigos_id", "wmo_id", "call_sign", "group", "platform_name",
                 "platform_type_code", "platform_type", "platform_model", "platform_serial", "transmitter_id",
                 "imo_number", "agency", "tide_station_id", "sea_level_reference", "gts_sender", "moving", "active_24h", "reports_24h", "first_seen", "time",
                 "latitude", "longitude", "eez", "n_reports", "median_interval_min", "variables_reported",
                 "sources", "n_profiles"]
    last_cols = [c for v in VARS for c in (f"last_{v}", f"last_{v}_time")]
    cols = meta_cols + last_cols
    types = {"station_idx": "int", "platform_type_code": "int", "active_24h": "byte", "reports_24h": "int",
             "n_reports": "int", "n_profiles": "int", "moving": "byte", "latitude": "double", "longitude": "double",
             "median_interval_min": "float", **{f"last_{v}": "float" for v in VARS}}
    units = {"first_seen": "UTC", "time": "UTC", "latitude": "degrees_north", "longitude": "degrees_east",
             "median_interval_min": "minutes", **{f"last_{v}": UNITS[v] for v in VARS},
             **{f"last_{v}_time": "UTC" for v in VARS}}
    rows = []
    for s in stations:
        s["moving"] = int(s["moving"])
        rows.append([s[c] for c in cols])
    write_json(f"{out}/stations.json", erddap_table(cols, [types.get(c, "String") for c in cols], [units.get(c) for c in cols], rows))
    write_json(f"{out}/stations.geojson", {
        "type": "FeatureCollection",
        "features": [{"type": "Feature", "geometry": {"type": "Point", "coordinates": [s["longitude"], s["latitude"]]},
                      "properties": {c: s[c] for c in cols if c not in ("latitude", "longitude")}} for s in stations],
    })

    rcols = ["station_idx", "station", "time", "latitude", "longitude", *VARS, "sources"]
    rtypes = ["int", "String", "String", "double", "double", *["float"] * len(VARS), "String"]
    runits = [None, None, "UTC", "degrees_north", "degrees_east", *[UNITS[v] for v in VARS], None]
    group_files = {}
    for group, items in sorted(reports_by_group.items()):
        items.sort(key=lambda sm: (sm[0]["station_idx"], sm[1]["t"]))
        rows = [[s["station_idx"], s["station"], iso(m["t"]), m["lat"], m["lon"], *[m.get(v) for v in VARS],
                 ",".join(sorted(m["sources"]))] for s, m in items]
        name = slug(group)
        group_files[group] = name
        write_json(f"{out}/reports/{name}.json", erddap_table(rcols, rtypes, runits, rows))
        write_json(f"{out}/reports/{name}.geojson", {
            "type": "FeatureCollection",
            "features": [{"type": "Feature", "geometry": {"type": "Point", "coordinates": [row[4], row[3]]},
                          "properties": {k: val for k, val in zip(rcols, row) if k not in ("latitude", "longitude") and val is not None}}
                         for row in rows],
        })

    pcols = ["profile_id", "station_idx", "station", "time", "latitude", "longitude", "depth", "TEMP", "PSAL"]
    prows, pfeatures = [], []
    for pid, (s, m) in enumerate(sorted(profiles, key=lambda sm: (sm[0]["station_idx"], sm[1]["t"]))):
        for depth, temp, sal in m["profile"]:
            prows.append([pid, s["station_idx"], s["station"], iso(m["t"]), m["lat"], m["lon"], depth, temp, sal])
        pm = m.get("profile_meta") or {}
        pfeatures.append({"type": "Feature", "geometry": {"type": "Point", "coordinates": [m["lon"], m["lat"]]},
                          "properties": {"profile_id": pid, "station_idx": s["station_idx"], "station": s["station"],
                                         "group": s["group"], "time": iso(m["t"]), "n_levels": len(m["profile"]),
                                         "max_depth": max(d for d, _, _ in m["profile"]),
                                         "has_salinity": any(x is not None for _, _, x in m["profile"]),
                                         "cycle": pm.get("floatCycleNumber"), "template": pm.get("template")}})
    write_json(f"{out}/profiles.json", erddap_table(pcols, ["int", "int", "String", "String", "double", "double", "float", "float", "float"],
                                                    [None, None, None, "UTC", "degrees_north", "degrees_east", "m", "degree_C", "PSU"], prows))
    write_json(f"{out}/profiles.geojson", {"type": "FeatureCollection", "features": pfeatures})

    summary = {
        "generated_utc": iso(dt.datetime.now(dt.timezone.utc)),
        "time_coverage_start": iso(min(r["_t"] for r in records)),
        "time_coverage_end": iso(data_end),
        "decoded_observations": n_in,
        "dropped_bad_time": bad_time,
        "dropped_anonymous": anonymous,
        "dropped_no_position": no_position,
        "dropped_no_position_stations": no_position_stations,
        "stations_positioned_from_oscar": from_oscar,
        "qc_values_rejected": dict(qc_rejected),
        "duplicates_merged": n_merged,
        "stations": len(stations),
        "stations_by_group": dict(Counter(s["group"] for s in stations).most_common()),
        "stations_with_real_wigos_id": sum(1 for s in stations if s["wigos_id"] and not s["wigos_id"].startswith(("0-22000-0-", "0-20000-0-"))),
        "stations_with_derived_wigos_id": sum(1 for s in stations if s["wigos_id"] and s["wigos_id"].startswith(("0-22000-0-", "0-20000-0-"))),
        "stations_call_sign_only": sum(1 for s in stations if not s["wigos_id"]),
        "reports_by_group": {g: len(v) for g, v in reports_by_group.items()},
        "report_files": group_files,
        "profiles": len(profiles),
        "profile_levels": len(prows),
    }
    write_json(f"{out}/summary.json", summary)
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()
