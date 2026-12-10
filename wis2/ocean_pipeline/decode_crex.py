"""Decode tide-gauge CREX bulletins (downloads/ocean/gts/SZ) into the same JSON lines as decode_bufr.py.

    .venv/bin/python decode_crex.py <downloads/ocean> work/obs_crex.jsonl

ecCodes does not read CREX, so this is a small table-driven decoder for the sea-level templates seen on
the GTS (WMO BUFR/CREX Table D, NCEP copy):

  D01021  latitude, longitude (high accuracy)
  D06019  tide station id, date, time, water temperature, automated/manual level checks,
          time increment, short time increment
  D06022  tide station id, date, time, tidal elevation, residual
  D06025  D06019 + 6 x (tidal elevation, residual)                      - BoM Pacific/Australia, NZ
  D06019 R01030 B22038  D06019 + 30 tidal elevations                    - Reunion, EUMETSAT DCS, Malaysia

  D06011 D06012 R01012 B22038 ...  JMA-relayed tide gauges (e.g. Vanuatu): 12 one-minute levels, newest first
  D06030 / D06028  DART hourly water column heights / daily position reports (e.g. NZ DART)

Each tidal elevation becomes one record with SL (m, relative to the station's local chart datum);
DART heights become WCH. Reading times were checked against the data: overlapping messages agree.
"""
import datetime as dt
import json
import os
import re
import sys
from collections import Counter

D = {
    "D01021": ["B05001", "B06001"],
    "D01011": ["B04001", "B04002", "B04003"],
    "D01012": ["B04004", "B04005"],
    "D06019": ["B01075", "D01011", "D01012", "B22042", "B22120", "B22121", "B04015", "B04065"],
    "D06022": ["B01075", "D01011", "D01012", "B22038", "B22039"],
    "D06025": ["D06019", "R02006", "B22038", "B22039"],
}
SCALE = {"B05001": 5, "B06001": 5, "B22038": 3, "B22039": 3, "B22042": 1}
STRING = {"B01075"}
SUPPORTED = {"D01021 D06025", "D01021 D06022", "D01021 D06019 R01030 B22038", "D01021 D06019 R01000 B22038"}


def expand(descs):
    """Expand D sequences and fixed replications (Rxxyyy: repeat the next xx descriptors yyy times)."""
    out, i = [], 0
    while i < len(descs):
        d = descs[i]
        if d in D:
            out += expand(D[d])
            i += 1
        elif d.startswith("R"):
            n, count = int(d[1:3]), int(d[3:6])
            group = expand(descs[i + 1:i + 1 + n])
            out += group * count  # count 0 (delayed) would need a count from the data; not used here
            i += 1 + n
        else:
            out.append(d)
            i += 1
    return out


def value(desc, tok):
    if set(tok) <= {"/"}:
        return None
    if desc in STRING:
        return tok.strip()
    try:
        v = int(tok)
    except ValueError:
        return None
    s = SCALE.get(desc, 0)
    return v / 10 ** s if s else v


def _int(tok):
    return None if set(tok) <= {"/"} else int(tok)


def _dt(toks):
    """['2026', '11', '25', '04', '24', '00'] -> datetime (seconds optional)."""
    v = [int(x) for x in toks]
    return dt.datetime(v[0], v[1], v[2], v[3], v[4], v[5] if len(v) > 5 else 0)


def _base(path, header, key, **extra):
    return {"template": "CREX " + key, "folder": "gts/SZ", "file": os.path.basename(path), "gtsHeader": header, **extra}


def decode_jma(subsets, path, header, key, stats):
    """JMA tide gauges: D06011 (position, station, transmission method, date/time) D06012 (sensor type,
    qualifier, status, sampling interval/averaging/number of samples) R01012 B22038 (12 one-minute
    levels, newest first: the first is at the report time) R02002 B12001 B25025 (air temperature,
    battery). Reports come every 6 minutes, so consecutive messages overlap by 6 readings; only the
    newest-first reading agrees on every overlap (checked against the data)."""
    out = []
    for toks in subsets:
        if len(toks) != 32:
            stats["JMA bad subset length"] += 1
            continue
        try:
            lat, lon, sid = int(toks[0]) / 1e5, int(toks[1]) / 1e5, toks[2]
            t_end = _dt(toks[4:10])
        except ValueError:
            stats["JMA bad header"] += 1
            continue
        levels = [_int(x) for x in toks[16:28]]
        for k, lv in enumerate(levels):
            if lv is None:
                continue
            t = t_end - dt.timedelta(minutes=k)
            out.append({**_base(path, header, key, lat=lat, lon=lon, tideStationIdentification=sid),
                        "time": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "SL": lv / 1000})
    return out


def decode_dart_crex(subsets, path, header, key, stats):
    """DART in CREX. D06030 hourly report: buoy id, transmitter, type, report date/time, sampling
    interval/averaging/samples, row count, then per row: flag, date/time, battery x2, temperature, flag,
    time increment, short increment, 4 water column heights (mm). D06028 daily position report."""
    out = []
    for toks in subsets:
        try:
            bid = int(toks[0])
            if key == "D06028":
                t = _dt(toks[9:15])
                out.append({**_base(path, header, key, lat=int(toks[15]) / 1e5, lon=int(toks[16]) / 1e5,
                                    marineObservingPlatformIdentifier=bid, deepOceanTsunameterType=int(toks[2])),
                            "time": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "status": True})
                continue
            nrows = int(toks[12])
            rows = toks[13:]
            for r in range(nrows):
                row = rows[r * 17:(r + 1) * 17]
                if len(row) < 17:
                    break
                t0 = _dt(row[1:7])
                first, step = _int(row[11]) or 0, _int(row[12]) or 15
                for k, h in enumerate(row[13:17]):
                    h = _int(h)
                    if h is None:
                        continue
                    t = t0 + dt.timedelta(minutes=first + k * step)
                    out.append({**_base(path, header, key, lat=None, lon=None,
                                        marineObservingPlatformIdentifier=bid, deepOceanTsunameterType=int(toks[2])),
                                "time": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "WCH": h / 1000})
        except (ValueError, IndexError):
            stats["DART CREX bad subset"] += 1
    return out


SPECIAL = {"D06011 D06012 R01012 B22038 R02002 B12001 B25025": decode_jma, "D06030": decode_dart_crex,
           "D06028": decode_dart_crex}


def decode_message(text, path, header, stats):
    """One CREX message: 'CREX++ <section 1> ++ <section 2> ++ 7777'."""
    parts = text.split("++")
    if len(parts) < 3:
        return []
    sec1 = parts[1].split()
    descs = [t for t in sec1 if re.fullmatch(r"[BDR]\d{5}", t)]
    key = " ".join(descs)
    if key in SPECIAL:
        subsets = [s.split() for s in parts[2].split("+") if s.split()]
        return SPECIAL[key](subsets, path, header, key, stats)
    if key not in SUPPORTED:
        stats["skipped " + key] += 1
        return []
    layout = expand(descs)
    records = []
    for subset in parts[2].split("+"):
        toks = subset.split()
        if not toks:
            continue
        if len(toks) != len(layout):
            stats["bad subset length"] += 1
            continue
        vals = [(d, value(d, t)) for d, t in zip(layout, toks)]
        get = lambda d: next((v for dd, v in vals if dd == d), None)  # noqa: E731
        lat, lon, sid = get("B05001"), get("B06001"), get("B01075")
        y, mo, da, ho, mi = (get(d) for d in ("B04001", "B04002", "B04003", "B04004", "B04005"))
        if None in (lat, lon, sid, y, mo, da, ho) or not (-90 <= lat <= 90 and -180 <= lon <= 360):
            stats["subset without id/time/position"] += 1
            continue
        try:
            t0 = dt.datetime(int(y), int(mo), int(da), int(ho), int(mi or 0))
        except ValueError:
            stats["bad time"] += 1
            continue
        first = get("B04015") or 0  # minutes from the report time to the first reading
        step = get("B04065") or 0  # minutes between readings
        temp_k = get("B22042")
        levels = [v for d, v in vals if d == "B22038"]
        resid = [v for d, v in vals if d == "B22039"]
        base = {"lat": round(lat, 5), "lon": round(lon - 360 if lon > 180 else lon, 5), "template": "CREX " + key,
                "folder": "gts/SZ", "file": os.path.basename(path), "tideStationIdentification": sid,
                "gtsHeader": header}
        for k, level in enumerate(levels):
            if level is None:
                continue
            t = t0 + dt.timedelta(minutes=first + k * step)
            rec = {**base, "time": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "SL": round(level, 3)}
            if k < len(resid) and resid[k] is not None:
                rec["SL_residual"] = round(resid[k], 3)
            if k == 0 and temp_k is not None and 260 < temp_k < 320:
                rec["SST"] = round(temp_k - 273.15, 2)
            records.append(rec)
    return records


def main():
    root, out = sys.argv[1], sys.argv[2]
    stats = Counter()
    records = []
    for dp, _, files in os.walk(os.path.join(root, "gts/SZ")):
        for f in sorted(files):
            path = os.path.join(dp, f)
            text = open(path, "rb").read().decode("latin-1")
            header = " ".join(text.split("\n", 1)[0].split()[:2])
            msgs = re.findall(r"CREX\+\+.*?7777", text, re.S)
            if not msgs:
                stats["not CREX (text bulletin)"] += 1
                continue
            for m in msgs:
                recs = decode_message(m, path, header, stats)
                records += recs
                stats["messages decoded" if recs else "messages without readings"] += 1
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    with open(out, "w") as fo:
        for r in records:
            fo.write(json.dumps(r, separators=(",", ":")) + "\n")
    print(f"{len(records)} sea-level readings -> {out}")
    for k, n in stats.most_common():
        print(f"  {n:6d}  {k}")


if __name__ == "__main__":
    main()
