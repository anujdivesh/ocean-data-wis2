"""Decode traditional alphanumeric (TAC) marine reports into the same JSON lines as decode_bufr.py.

    .venv/bin/python decode_tac.py <downloads/ocean> work/obs_tac.jsonl

Folders and code forms (WMO-No. 306):
  gts/SMV, SIV, SNV   FM 13 SHIP (BBXX) - ships and buoys reporting in SHIP code; also FM 12 SYNOP (AAXX)
                      from island/coastal land stations filed under these headings
  gts/SS              FM 18 BUOY (ZZYY)
  gts/SO              FM 64 TESAC (KKYY) profiles, FM 63 BATHY (JJVV) profiles, FM 62 TRACKOB (NNXX)
                      along-track surface data
SHIP/SYNOP sections 0-1 are decoded with pymetdecoder; section 222 (sea temperature, waves), BUOY, TESAC,
BATHY and TRACKOB are decoded here. Positions of land SYNOP stations come from WMO OSCAR in build_products.
"""
import datetime as dt
import json
import os
import re
import sys
import warnings
from collections import Counter

from pymetdecoder import synop

warnings.filterwarnings("ignore")  # pymetdecoder warns on every odd group; failures are counted instead

KT = 0.514444  # knots -> m/s


def ref_date(path):
    """Download date from .../YYYY/MM/DD/file, used to supply the month/year TAC reports leave out."""
    p = path.replace("\\", "/").split("/")
    try:
        return dt.date(int(p[-4]), int(p[-3]), int(p[-2]))
    except (ValueError, IndexError):
        return dt.date.today()


def obs_datetime(ref, day, hour, minute=0):
    """Day-of-month (+hour, minute) -> datetime, taking the month of the download date (or the previous month)."""
    y, m = ref.year, ref.month
    if day > ref.day + 1:  # e.g. report from the 30th downloaded on the 1st
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    try:
        return dt.datetime(y, m, int(day), int(hour), int(minute))
    except ValueError:
        return None


def iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def split_reports(body):
    """Bulletin body -> list of reports (one per '='), each a list of 5-character-ish groups."""
    return [r.split() for r in body.replace("\r", " ").split("=") if r.split()]


def ident(callsign):
    """A 5- or 7-digit call sign is a WMO buoy/platform number; anything else is a ship call sign."""
    cs = callsign.strip().upper()
    if re.fullmatch(r"\d{5}|\d{7}", cs):
        n = int(cs)
        hint = None
        if len(cs) == 5:  # A1 bw nbnbnb: nbnbnb 001-499 fixed (moored) platforms, 500-999 drifting buoys
            hint = "moored" if int(cs[2:]) < 500 else "drifting"
        return {"marineObservingPlatformIdentifier": n, **({"tacBuoyHint": hint} if hint else {})}
    return {"shipOrMobileLandStationIdentifier": cs}


def num(g, a, b, scale=1.0):
    s = g[a:b]
    if not s or "/" in s:
        return None
    try:
        return int(s) * scale
    except ValueError:
        return None


def signed_tenths(g):
    """snTTT group: sn 0 = positive, 1 = negative; TTT tenths of degree."""
    if len(g) < 5 or "/" in g[1:5] or g[1] not in "01":
        return None
    v = int(g[2:5]) / 10
    return -v if g[1] == "1" else v


def section_222(groups):
    """SHIP section 222: 0snTwTwTw sea temperature, 1PwaPwaHwaHwa / 70HwaHwaHwa instrumental waves,
    2PwPwHwHw wind waves, 4Pw1Pw1Hw1Hw1 first swell."""
    out = {}
    if "222" not in " ".join(g[:3] for g in groups):
        return out
    start = next(i for i, g in enumerate(groups) if g.startswith("222"))
    for g in groups[start + 1:]:
        if g in ("333", "444", "555") or g.startswith(("333", "555", "ICE")):
            break
        if len(g) != 5:
            continue
        if g[0] == "0":
            t = signed_tenths(g)
            if t is not None:
                out["SST"] = t
        elif g[0] == "1":
            p, h = num(g, 1, 3), num(g, 3, 5, 0.5)
            if p:
                out.setdefault("WP", p)
            if h is not None:
                out.setdefault("WH", h)
        elif g.startswith("70"):
            h = num(g, 2, 5, 0.1)
            if h is not None:
                out["WH"] = h
        elif g[0] == "2":
            p, h = num(g, 1, 3), num(g, 3, 5, 0.5)
            if p and "WP" not in out:
                out["WP"] = p
            if h is not None and "WH" not in out:
                out["WH"] = h
        elif g[0] == "4":
            h = num(g, 3, 5, 0.5)
            if h is not None:
                out["SH"] = h
    return out


def decode_synop(groups, kind, header_groups, ref, path, folder, stats):
    """FM 13 SHIP / FM 12 SYNOP via pymetdecoder (+ section 222 here)."""
    text = " ".join(header_groups + groups)
    try:
        d = synop.SYNOP().decode(text)
    except Exception:
        stats[f"{kind} undecodable"] += 1
        return None
    ot = d.get("obs_time") or {}
    day = (ot.get("day") or {}).get("value")
    hour = (ot.get("hour") or {}).get("value")
    ex = d.get("exact_obs_time") or {}
    minute = ((ex.get("minute") or {}).get("value")) or 0
    if day is None or hour is None:
        stats[f"{kind} no time"] += 1
        return None
    t = obs_datetime(ref, day, hour, minute)
    if t is None:
        stats[f"{kind} bad time"] += 1
        return None
    rec = {"time": iso(t), "template": f"TAC {kind}", "folder": folder, "file": os.path.basename(path)}
    if kind == "SHIP":
        pos = d.get("station_position") or {}
        lat, lon = pos.get("latitude"), pos.get("longitude")
        cs = (d.get("callsign") or {}).get("value")
        if lat is None or lon is None or not cs:
            stats["SHIP no position/call sign"] += 1
            return None
        rec.update(lat=lat, lon=lon, **ident(cs))
    else:  # land SYNOP: WMO block/station number, position from OSCAR later
        sid = (d.get("station_id") or {}).get("value")
        if not sid or not re.fullmatch(r"\d{5}", sid):
            stats["SYNOP no station id"] += 1
            return None
        rec.update(lat=None, lon=None, blockNumber=int(sid[:2]), stationNumber=int(sid[2:]))
    val = lambda k: ((d.get(k) or {}).get("value"))  # noqa: E731
    for key, var in (("air_temperature", "AT"), ("dewpoint_temperature", "DPT"), ("relative_humidity", "RH"),
                     ("sea_level_pressure", "SLP"), ("sea_surface_temperature", "SST")):
        v = val(key)
        if isinstance(v, (int, float)):
            rec[var] = round(float(v), 2)
    wind = d.get("surface_wind") or {}
    spd = (wind.get("speed") or {})
    if isinstance(spd.get("value"), (int, float)):
        rec["W"] = round(spd["value"] * (KT if spd.get("unit") == "KT" else 1), 1)
    dirn = (wind.get("direction") or {}).get("value")
    if isinstance(dirn, (int, float)) and not (wind.get("direction") or {}).get("calm"):
        rec["D"] = float(dirn)
    rec.update({k: round(v, 2) for k, v in section_222(groups).items()})
    return rec


def decode_buoy(groups, ref, path, folder, stats):
    """FM 18 BUOY: ZZYY A1bwnbnbnb YYMMJ GGggiw QcLaLaLaLaLa LoLoLoLoLoLo ... 111 ... 222 ..."""
    g = groups
    if len(g) < 6 or g[0] != "ZZYY":
        return None
    bid, ymj, ggi, qla, lo = g[1], g[2], g[3], g[4], g[5]
    try:
        day, hour, minute, iw = int(ymj[:2]), int(ggi[:2]), int(ggi[2:4]), ggi[4]
        lat, lon = _pos(qla[0], qla[1:], lo)
    except ValueError:
        stats["BUOY bad header"] += 1
        return None
    t = obs_datetime(ref, day, hour, minute)
    if t is None:
        return None
    rec = {"time": iso(t), "lat": lat, "lon": lon, "template": "TAC BUOY", "folder": folder,
           "file": os.path.basename(path), **ident(bid)}
    section = None
    for x in g[6:]:
        if x.startswith(("111", "222", "333", "444")) and len(x) == 5:
            section = x[:3]
            continue
        if len(x) != 5:
            continue
        if section == "111":
            if x[0] == "0":
                dd, ff = num(x, 1, 3, 10), num(x, 3, 5)
                if dd is not None and dd <= 360:
                    rec["D"] = dd
                if ff is not None:
                    rec["W"] = round(ff * (KT if iw in "34" else 1), 1)
            elif x[0] == "1":
                v = signed_tenths(x)
                if v is not None:
                    rec["AT"] = v
            elif x[0] == "2" and x[1] in "01":
                v = signed_tenths(x)
                if v is not None:
                    rec["DPT"] = v
            elif x[0] == "4":
                p = num(x, 1, 5, 0.1)
                if p is not None:
                    rec["SLP"] = round(p + (1000 if p < 100 else 0), 1)
        elif section == "222":
            if x[0] == "0":
                v = signed_tenths(x)
                if v is not None:
                    rec["SST"] = v
            elif x[0] == "1":
                p, h = num(x, 1, 3), num(x, 3, 5, 0.5)
                if p:
                    rec["WP"] = p
                if h is not None:
                    rec["WH"] = h
            elif x.startswith("21"):
                h = num(x, 2, 5, 0.1)
                if h is not None:
                    rec["WH"] = round(h, 1)
    return rec


def _pos(qc, la, lo, la_dec=None, lo_dec=None):
    """Quadrant + latitude/longitude digit groups -> degrees. Lower-precision reports pad with '/'
    (e.g. '3746/' = 37.46), so the decimals follow from the digits present: 2 integer digits of
    latitude, 3 of longitude."""
    la, lo = la.rstrip("/"), lo.rstrip("/")
    lat = int(la) / 10 ** (len(la) - 2 if la_dec is None else la_dec)
    lon = int(lo) / 10 ** (len(lo) - 3 if lo_dec is None else lo_dec)
    if qc in "35":
        lat = -lat
    if qc in "57":
        lon = -lon
    return lat, lon


def _callsign(groups):
    for x in reversed(groups):
        if re.search(r"[A-Z]", x) and x not in ("NIL",):
            return x
    return None


def decode_tesac(groups, ref, path, folder, stats):
    """FM 64 TESAC: KKYY YYMMJ GGgg/ QcLaLaLaLaLa LoLoLoLoLoLo ... 888k1 IxIxIxXRXR 2zzzz 3TTTT 4SSSS ... call sign."""
    g = groups
    try:
        day, hour, minute = int(g[1][:2]), int(g[2][:2]), int(g[2][2:4])
        lat, lon = _pos(g[3][0], g[3][1:], g[4])
    except (ValueError, IndexError):
        stats["TESAC bad header"] += 1
        return None
    t = obs_datetime(ref, day, hour, minute)
    cs = _callsign(g)
    if t is None or not cs:
        return None
    start = next((i for i, x in enumerate(g) if x.startswith("888")), None)
    levels, cur = [], None
    for x in (g[start + 2:] if start is not None else []):
        if len(x) != 5 or not x[0].isdigit():
            break
        if x[0] == "2":
            cur = [float(int(x[1:])), None, None]
            levels.append(cur)
        elif x[0] == "3" and cur is not None and "/" not in x:
            v = int(x[1:])
            cur[1] = -(v - 5000) / 100 if v >= 5000 else v / 100
        elif x[0] == "4" and cur is not None and "/" not in x:
            cur[2] = int(x[1:]) / 100
        else:
            break
    rec = {"time": iso(t), "lat": lat, "lon": lon, "template": "TAC TESAC", "folder": folder,
           "file": os.path.basename(path), **ident(cs)}
    levels = [lv for lv in levels if lv[1] is not None or lv[2] is not None]
    if levels:
        rec["profile"] = levels
        if levels[0][0] <= 5:  # top level as surface values
            if levels[0][1] is not None:
                rec["SST"] = levels[0][1]
            if levels[0][2] is not None:
                rec["OSV"] = levels[0][2]
    return rec


def decode_bathy(groups, ref, path, folder, stats):
    """FM 63 BATHY: JJVV YYMMJ GGgg/ QcLaLaLaLaLa LoLoLoLoLoLo ... 8888k1 IxIxIxXRXR zzTTT ... (999zz) ... call sign."""
    g = groups
    try:
        day, hour, minute = int(g[1][:2]), int(g[2][:2]), int(g[2][2:4])
        lat, lon = _pos(g[3][0], g[3][1:], g[4])
    except (ValueError, IndexError):
        stats["BATHY bad header"] += 1
        return None
    t = obs_datetime(ref, day, hour, minute)
    cs = _callsign(g)
    if t is None or not cs:
        return None
    start = next((i for i, x in enumerate(g) if x.startswith("8888")), None)
    levels, hundreds = [], 0
    for x in (g[start + 2:] if start is not None else []):
        if len(x) != 5 or not x[:2].isdigit():
            break
        if x.startswith("999"):
            hundreds = int(x[3:]) * 100 if x[3:].isdigit() else hundreds
            continue
        if x.startswith(("00000", "66666")):
            break
        if "/" in x[2:]:
            continue
        v = int(x[2:])
        temp = -(v - 500) / 10 if v >= 500 else v / 10
        levels.append([float(hundreds + int(x[:2])), temp, None])
    rec = {"time": iso(t), "lat": lat, "lon": lon, "template": "TAC BATHY", "folder": folder,
           "file": os.path.basename(path), **ident(cs)}
    if levels:
        rec["profile"] = levels
        if levels[0][0] <= 5:
            rec["SST"] = levels[0][1]
    return rec


def decode_trackob(groups, ref, path, folder, stats):
    """FM 62 TRACKOB: NNXX YYMMJ, then per observation GGgg/ QcLaLaLaLa LoLoLoLoLo (4mTmSmcic) (6snTwTwTw)
    (8S0S0S0S0) (9d0d0c0c0) ..., ending with the ship's call sign."""
    g = groups
    cs = _callsign(g)
    if len(g) < 3 or not cs:
        return []
    try:
        day = int(g[1][:2])
    except ValueError:
        return []
    out, cur = [], None
    i = 2
    while i < len(g):
        x = g[i]
        if re.fullmatch(r"\d{4}/", x) and i + 2 < len(g):
            try:
                t = obs_datetime(ref, day, int(x[:2]), int(x[2:4]))
                lat, lon = _pos(g[i + 1][0], g[i + 1][1:], g[i + 2])
            except ValueError:
                i += 1
                continue
            cur = {"time": iso(t), "lat": lat, "lon": lon, "template": "TAC TRACKOB", "folder": folder,
                   "file": os.path.basename(path), **ident(cs)} if t else None
            if cur:
                out.append(cur)
            i += 3
            continue
        if cur and len(x) == 5:
            if x[0] == "6":
                v = signed_tenths(x)
                if v is not None:
                    cur["SST"] = v
            elif x[0] == "8" and "/" not in x:
                cur["OSV"] = int(x[1:]) / 100
        i += 1
    return out


KINDS = {"BBXX": "SHIP", "AAXX": "SYNOP", "ZZYY": "BUOY", "KKYY": "TESAC", "KKXX": "TESAC",
         "JJVV": "BATHY", "JJYY": "BATHY", "JJXX": "BATHY", "NNXX": "TRACKOB"}


def decode_bulletin(text, path, folder, stats):
    lines = text.replace("\r", "").split("\n", 1)
    if len(lines) < 2:
        return []
    ref = ref_date(path)
    records = []
    header_groups = []  # "BBXX" / "AAXX YYGGi" from the start of the bulletin, applies to every report
    for groups in split_reports(lines[1]):
        if groups[0] in ("NIL",):
            continue
        if groups[0] in ("BBXX", "AAXX"):
            header_groups = groups[:1] if groups[0] == "BBXX" else groups[:2]
            groups = groups[len(header_groups):]
            if not groups:
                continue
        kind = KINDS.get(groups[0]) or KINDS.get(header_groups[0] if header_groups else "")
        if kind in ("SHIP", "SYNOP"):
            if groups[0] in ("BBXX", "AAXX"):
                continue
            r = decode_synop(groups, kind, header_groups, ref, path, folder, stats)
            recs = [r] if r else []
        elif kind == "BUOY":
            r = decode_buoy(groups, ref, path, folder, stats)
            recs = [r] if r else []
        elif kind == "TESAC":
            r = decode_tesac(groups, ref, path, folder, stats)
            recs = [r] if r else []
        elif kind == "BATHY":
            r = decode_bathy(groups, ref, path, folder, stats)
            recs = [r] if r else []
        elif kind == "TRACKOB":
            recs = decode_trackob(groups, ref, path, folder, stats)
        else:
            stats["unrecognised report"] += 1
            continue
        stats[f"{kind} reports decoded" if recs else f"{kind} reports without data"] += 1
        records += recs
    return records


def main():
    root, out = sys.argv[1], sys.argv[2]
    stats = Counter()
    records = []
    for folder in ("gts/SMV", "gts/SIV", "gts/SNV", "gts/SS", "gts/SO", "gts/ST"):
        for dp, _, files in os.walk(os.path.join(root, folder)):
            for f in sorted(files):
                path = os.path.join(dp, f)
                text = open(path, "rb").read().decode("latin-1")
                if not re.search(r"\b(BBXX|AAXX|ZZYY|KKYY|KKXX|JJVV|JJYY|JJXX|NNXX)\b", text):
                    stats[f"{folder}: no TAC report (NIL/DCP text)"] += 1
                    continue
                records += decode_bulletin(text, path, folder, stats)
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    with open(out, "w") as fo:
        for r in records:
            fo.write(json.dumps(r, separators=(",", ":")) + "\n")
    print(f"{len(records)} TAC observations -> {out}")
    for k, n in sorted(stats.items()):
        print(f"  {n:6d}  {k}")


if __name__ == "__main__":
    main()
