"""Decode raw satellite (DCP) sea-level messages from gts/SO and gts/SZ into the same JSON lines as decode_bufr.py.

    .venv/bin/python decode_dcp.py <downloads/ocean> work/metadata \
        work/obs_dcp.jsonl

These bulletins are not a WMO code form: each data collection platform (DCP) sends its own text layout,
relayed by NOAA Wallops (KWAL, GOES) or JMA (RJTD, Himawari). Two kinds are decoded:

  DART raw messages (SZIO/SZOC AMMC): "DART 56001S ...", lines "D$1I mm/dd/yyyy hh:mm:ss n h1 h2 h3 h4"
      with four 15-minute water column heights in mm, the first 15 minutes before the line's time
      (checked against the same buoys' BUFR reports), and "N$0 ... ddmm.mmmm S dddmm.mmmm E" positions.
  Tide gauges registered in the IOC Sea Level Station Monitoring Facility, matched by DCP address or
      OT12 id: the IOC entry says which channel is the station's primary sensor, the sampling rate and
      the sample order; values are mm. These are raw gauge readings (no datum correction), as IOC shows them.

DCPs that are in neither metadata source cannot be placed and are counted, not decoded.
"""
import datetime as dt
import json
import os
import re
import sys
from collections import Counter, defaultdict


def ref_date(path):
    p = path.replace("\\", "/").split("/")
    return dt.date(int(p[-4]), int(p[-3]), int(p[-2]))


def iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def header_time(header, ref):
    """'SZNC45 RJTD 251026' -> day 25 10:26 in the download month."""
    m = re.search(r"\b(\d{2})(\d{2})(\d{2})\b", header)
    if not m:
        return None
    d, h, mi = (int(x) for x in m.groups())
    month, year = ref.month, ref.year
    if d > ref.day + 1:
        month -= 1
        if month == 0:
            year, month = year - 1, 12
    return dt.datetime(year, month, d, h, mi)


def decode_dart(text, path, stats):
    m = re.search(r"DART\s+(\d{5})", text)
    if not m:
        return []
    bid = int(m.group(1))
    base = {"template": "DCP DART", "folder": "gts/SZ", "file": os.path.basename(path),
            "gtsHeader": " ".join(text.split("\n", 1)[0].split()[:2]),
            "marineObservingPlatformIdentifier": bid, "deepOceanTsunameterType": 1}
    out = []
    for p in re.finditer(r"[A-Z]\$0\s+(\d\d)/(\d\d)/(\d{4})\s+(\d\d):(\d\d):(\d\d)\s+(\d+)(\d\d\.\d+)\s+([NS])\s+(\d+)(\d\d\.\d+)\s+([EW])", text):
        mo, d, y, h, mi, s = (int(x) for x in p.groups()[:6])
        lat = int(p.group(7)) + float(p.group(8)) / 60
        lon = int(p.group(10)) + float(p.group(11)) / 60
        out.append({**base, "time": iso(dt.datetime(y, mo, d, h, mi, s)), "lat": round(-lat if p.group(9) == "S" else lat, 5),
                    "lon": round(-lon if p.group(12) == "W" else lon, 5), "status": True})
    for line in re.finditer(r"[A-Z]\$1I\s+(\d\d)/(\d\d)/(\d{4})\s+(\d\d):(\d\d):(\d\d)\s+\d+\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)", text):
        mo, d, y, h, mi, s = (int(x) for x in line.groups()[:6])
        t0 = dt.datetime(y, mo, d, h, mi, s) - dt.timedelta(minutes=15)
        for k, hgt in enumerate(line.groups()[6:10]):
            out.append({**base, "time": iso(t0 + dt.timedelta(minutes=15 * k)), "lat": None, "lon": None,
                        "WCH": int(hgt) / 1000})
    stats["DART raw messages decoded" if out else "DART raw messages without data"] += 1
    return out


def numbers(s):
    """Integer readings; '/////' and the -999 / -9999 fill values are missing."""
    return [None if set(x) <= {"/"} or x in ("-999", "-9999") else int(x) for x in re.findall(r"-?\d+|/+", s)]


def channels(text):
    """Split a DCP message into {channel: [values]} for the layouts seen:
    ':PRS 6810 6803 ... :RAD 940 ...' (JMA relays), ':PRS /1 ...' (OT12), ':RAD 1 #1 2884 ...'
    (offset + '#interval' prefix), 'RD 2660 ...' / 'P1 ...' lines (St Lucia), and 'PRS' / 'RAD'
    headings followed by one value per line (Bocas del Toro)."""
    ch = {}
    for name, vals in re.findall(r":([A-Z0-9]{2,4})\s+(?:/\d+\s+|\d+\s+#\d+\s+)?([-\d/ \t\n]+)", text):
        ch[name] = numbers(vals)
    for name, vals in re.findall(r"^(RD|P1|P2|RAD|PRS)[ \t]+([-\d/ \t]+)$", text, re.M):
        ch.setdefault(name, numbers(vals))
    for name, vals in re.findall(r"^(PRS|RAD)[ \t]*\n((?:[ \t]*-?\d+[ \t]*\n)+)", text, re.M):
        ch.setdefault(name, numbers(vals))
    # a truncated transmission (e.g. ':RAD 1 #"') leaves a stray number: a channel needs >= 2 readings
    return {k: v for k, v in ch.items() if len(v) >= 2}


SENSOR_CHANNELS = {"rad": ("RAD", "RD"), "pr1": ("P1", "PR1", "PRS"), "pr2": ("PR2", "P2"), "prs": ("PRS", "P1"),
                   "flt": ("FLT",), "enc": ("ENC",)}


def decode_ioc_station(text, path, folder, station, t_msg, stats):
    ch = channels(text)
    vals = None
    for name in SENSOR_CHANNELS.get(station["sensor"], (station["sensor"].upper(),)) + ("RAD", "RD", "PRS"):
        v = ch.get(name)
        if v and any(x not in (None, 0) for x in v):  # an all-zero channel is a dead sensor
            vals = v
            break
    if not vals:
        stats["IOC station message without readings"] += 1
        return []
    rate = station.get("rate") or 1
    newest_first = (station.get("timeorder") or 1) < 0
    n = len(vals)
    out = []
    for k, v in enumerate(vals):
        if v is None:
            continue
        back = k if newest_first else n - 1 - k
        out.append({"template": "DCP tide gauge", "folder": folder, "file": os.path.basename(path),
                    "gtsHeader": " ".join(text.split("\n", 1)[0].split()[:2]),
                    "tideStationIdentification": station["Code"].upper(), "dcpIdentifier": station.get("DCP_ID") or station.get("OT12Code"),
                    "stationOrSiteName": station["Location"], "lat": station["Lat"], "lon": station["Lon"],
                    "time": iso(t_msg - dt.timedelta(minutes=back * rate)), "SL": v / 1000, "rawGauge": True})
    stats["IOC station messages decoded"] += 1
    return out


def main():
    root, meta, out = sys.argv[1], sys.argv[2], sys.argv[3]
    ioc = json.load(open(f"{meta}/ioc.json"))
    by_dcp, by_ot = {}, {}
    for s in ioc:  # one entry per sensor; keep the first per station id
        if s.get("DCP_ID"):
            by_dcp.setdefault(s["DCP_ID"].strip().upper(), s)
        if s.get("OT12Code"):
            by_ot.setdefault(s["OT12Code"].strip().upper(), s)

    stats = Counter()
    unplaced = Counter()
    records = []
    for folder in ("gts/SO", "gts/SZ"):
        for dp, _, files in os.walk(os.path.join(root, folder)):
            for f in sorted(files):
                path = os.path.join(dp, f)
                text = open(path, "rb").read().decode("latin-1").replace("\r", "")
                if "CREX++" in text or re.search(r"\b(NNXX|KKYY|KKXX|JJVV|JJYY|JJXX|BBXX|ZZYY)\b", text):
                    continue  # WMO code forms, decoded elsewhere
                if "BUFFER EMPTY" in text or re.fullmatch(r"\S+ \S+ \S+(?: \S+)?\s*NIL=?\s*", text.strip()):
                    stats["empty bulletin (BUFFER EMPTY / NIL)"] += 1
                    continue
                lines = text.split("\n")
                header = lines[0].strip()
                if "DART" in text:
                    records += decode_dart(text, path, stats)
                    continue
                ref = ref_date(path)
                station, t_msg = None, None
                m = re.match(r"([0-9A-F]{8})\s+(\d{3})(\d{2})(\d{2})(\d{2})", lines[1].strip()) if len(lines) > 1 else None
                if m:  # GOES: "<DCP address> <day of year><hh><mm><ss>"
                    dcp = m.group(1)
                    doy, hh, mm = int(m.group(2)), int(m.group(3)), int(m.group(4))
                    t_msg = dt.datetime(ref.year, 1, 1) + dt.timedelta(days=doy - 1, hours=hh, minutes=mm)
                    station = by_dcp.get(dcp)
                    key = dcp
                else:
                    m = re.search(r":ID\s+([0-9A-F]{8})", text)
                    if m:
                        key = m.group(1)
                        station = by_dcp.get(key)
                        t_msg = header_time(header, ref)
                    else:
                        m = re.search(r"ID:(\S+)\s+DT:(\d{4}) (\d\d) (\d\d) (\d\d) (\d\d)", text)
                        if m:
                            key = m.group(1).upper()
                            station = by_ot.get(key)
                            t_msg = dt.datetime(*(int(x) for x in m.groups()[1:]))
                        else:
                            key = "unrecognised layout"
                if station is None or t_msg is None:
                    unplaced[key] += 1
                    continue
                records += decode_ioc_station(text, path, folder, station, t_msg, stats)

    # spike check for raw gauge readings (corrupted or truncated transmissions, e.g. '-393992' among
    # '-3970' readings): drop values further from the station's median than max(1 m, 8 x MAD), which
    # leaves large tidal ranges alone
    by_station = defaultdict(list)
    for r in records:
        if r.get("rawGauge"):
            by_station[r["tideStationIdentification"]].append(r["SL"])
    limits = {}
    for k, v in by_station.items():
        v = sorted(v)
        med = v[len(v) // 2]
        mad = sorted(abs(x - med) for x in v)[len(v) // 2]
        limits[k] = (med, max(1.0, 8 * mad))
    kept = [r for r in records if not r.get("rawGauge")
            or abs(r["SL"] - limits[r["tideStationIdentification"]][0]) <= limits[r["tideStationIdentification"]][1]]
    stats["raw gauge spikes dropped"] = len(records) - len(kept)
    records = kept

    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    with open(out, "w") as fo:
        for r in records:
            fo.write(json.dumps(r, separators=(",", ":")) + "\n")
    print(f"{len(records)} DCP readings -> {out}")
    for k, n in sorted(stats.items()):
        print(f"  {n:6d}  {k}")
    print(f"  {sum(unplaced.values()):6d}  messages from {len(unplaced)} DCPs in neither IOC nor OSCAR (cannot be placed)")
    json.dump(dict(unplaced.most_common()), open(os.path.join(os.path.dirname(out), "dcp_unplaced.json"), "w"), indent=1)


if __name__ == "__main__":
    main()
