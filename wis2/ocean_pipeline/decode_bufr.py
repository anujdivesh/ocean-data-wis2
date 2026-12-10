"""Decode WIS2 / GTS ocean BUFR files into one JSON line per observation (BUFR subset).

    .venv/bin/python decode_bufr.py <downloads/ocean> work/obs.jsonl

Every subset becomes a flat record: platform identifiers, time, position, the surface variables the
/obs page knows (SST, AT, DPT, RH, SLP, W, D, WH, WP, SH, OSV, plus SL for sea level) in display units,
and - for profile templates (Argo, XBT/CTD, TESAC-like) - depth / temperature / salinity arrays.
No de-duplication or grouping happens here; build_products.py does that.
"""
import datetime as dt
import json
import math
import os
import sys
from concurrent.futures import ProcessPoolExecutor

import eccodes

# folders under downloads/ocean that hold BUFR (the rest are CREX / text, handled elsewhere)
BUFR_FOLDERS = ("wis2", "gts/IO", "gts/ISS", "marine-weather")  # marine-weather: ship, temp-ship, wind-profile-ship, fixed-marine-platforms

MISSING_LONG = eccodes.CODES_MISSING_LONG
# keys whose values we read; everything else in the message is ignored
ID_KEYS = (
    "wigosIdentifierSeries", "wigosIssuerOfIdentifier", "wigosIssueNumber", "wigosLocalIdentifierCharacter",
    "marineObservingPlatformIdentifier", "buoyOrPlatformIdentifier", "shipOrMobileLandStationIdentifier",
    "blockNumber", "stationNumber", "stationOrSiteName", "longStationName", "dataBuoyType", "buoyType",
    "observingPlatformManufacturerModel", "observingPlatformManufacturerSerialNumber", "imoNumber",
    "agencyInChargeOfOperatingObservingPlatform", "platformTransmitterIdNumber", "floatCycleNumber",
    "instrumentTypeForWaterTemperatureOrSalinityProfileMeasurement", "drogueType", "platformType",
)
TIME_KEYS = ("year", "month", "day", "hour", "minute", "second")
POS_KEYS = ("latitude", "longitude")
VALUE_KEYS = (
    "seaSurfaceTemperature", "oceanographicWaterTemperature", "depthBelowWaterSurface", "waterPressure",
    "salinity", "seaSurfaceSalinity", "airTemperature", "dewpointTemperature", "relativeHumidity",
    "pressureReducedToMeanSeaLevel", "nonCoordinatePressure", "windSpeed", "windDirection",
    "significantWaveHeight", "heightOfWaves", "heightOfWindWaves", "periodOfWaves", "periodOfWindWaves",
    "spectralPeakWavePeriod", "averageWavePeriod", "heightOfSwellWaves", "periodOfSwellWaves",
    "waterColumnHeight", "tidalElevationWithRespectToLocalChartDatum", "meteorologicalResidualTidalElevationSurgeOrOffset",
    "seaLevel", "timeIncrement", "deepOceanTsunameterType",
)
WANTED = set(ID_KEYS) | set(TIME_KEYS) | set(POS_KEYS) | set(VALUE_KEYS)

PROFILE_TEMPLATES = ("315003", "315004", "306", "301126")
DART_TEMPLATES = ("306028", "306030")  # tsunameter status (with position) / water column heights


def _clean(v):
    """ecCodes missing markers -> None; numpy scalars -> python."""
    if v is None:
        return None
    if isinstance(v, str):
        v = v.strip()
        return v or None
    if isinstance(v, float):
        return None if (math.isnan(v) or abs(v) >= 1e99) else v
    if isinstance(v, int):
        return None if v in (MISSING_LONG, -MISSING_LONG) else v
    return v


def _subset_values(h):
    """{base key: [values in message order]} for the keys we care about, for a single-subset handle."""
    out = {}
    it = eccodes.codes_bufr_keys_iterator_new(h)
    try:
        while eccodes.codes_bufr_keys_iterator_next(it):
            name = eccodes.codes_bufr_keys_iterator_get_name(it)
            if "->" in name:  # attributes (units, codes)
                continue
            base = name.rsplit("#", 1)[-1]
            if base not in WANTED:
                continue
            try:
                if eccodes.codes_get_size(h, name) > 1:
                    vals = [_clean(x) for x in eccodes.codes_get_array(h, name)]
                else:
                    vals = [_clean(eccodes.codes_get(h, name))]
            except eccodes.CodesInternalError:
                continue
            out.setdefault(base, []).extend(vals)
    finally:
        eccodes.codes_bufr_keys_iterator_delete(it)
    return out


def _first(vals, key):
    for v in vals.get(key, ()):
        if v is not None:
            return v
    return None


def _first_of(vals, *keys):
    """First non-missing value of the first key that has one (0 counts as a value)."""
    for k in keys:
        v = _first(vals, k)
        if v is not None:
            return v
    return None


k2c = lambda v: None if v is None else round(v - 273.15, 2)  # noqa: E731


def _dart_records(vals, template, path, folder):
    """DART (templates 306028 / 306030). Status messages carry a position; data messages carry no position but
    4 water-column heights per subset (one subset per hour, readings 15 min apart). Records without a
    position get one from the station's status messages in build_products.py."""
    ids = {k: _first(vals, k) for k in ID_KEYS if _first(vals, k) is not None}
    lat, lon = _first(vals, "latitude"), _first(vals, "longitude")
    base = dict(template=template, folder=folder, file=os.path.basename(path), lat=lat, lon=lon,
                deepOceanTsunameterType=_first(vals, "deepOceanTsunameterType"), **ids)
    years, months, days = vals.get("year", []), vals.get("month", []), vals.get("day", [])
    hours, minutes = vals.get("hour", []), vals.get("minute", [])
    heights = [h for h in vals.get("waterColumnHeight", [])]
    incs = [i for i in vals.get("timeIncrement", []) if i is not None]
    out = []
    if heights and len(years) >= 2 and None not in (years[1], months[1], days[1], hours[1]):
        t0 = dt.datetime(int(years[1]), int(months[1]), int(days[1]), int(hours[1]), int(minutes[1] or 0))
        start = incs[0] if len(incs) >= 1 else 0
        step = incs[1] if len(incs) >= 2 else 15
        for k, h in enumerate(heights):
            if h is None:
                continue
            t = t0 + dt.timedelta(minutes=start + k * step)
            out.append({**base, "time": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "WCH": round(h, 3)})
    elif lat is not None and lon is not None and years and None not in (years[0], months[0], days[0]):
        t = dt.datetime(int(years[0]), int(months[0]), int(days[0]), int(hours[0] or 0), int(minutes[0] or 0))
        out.append({**base, "time": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "status": True})
    return out


def _record(vals, template, path, folder):
    if template.startswith(DART_TEMPLATES):
        return _dart_records(vals, template, path, folder)
    year, month, day = (_first(vals, k) for k in ("year", "month", "day"))
    lat, lon = _first(vals, "latitude"), _first(vals, "longitude")
    if None in (year, month, day):
        return None
    if lat is None or lon is None or not (-90 <= lat <= 90 and -180 <= lon <= 360):
        # no usable position (e.g. a native WIS2 buoy feed that leaves it out): keep the report if the
        # platform is identified - build_products.py places it from the station's other reports or OSCAR
        if not any(_first(vals, k) is not None for k in (
                "wigosLocalIdentifierCharacter", "marineObservingPlatformIdentifier", "buoyOrPlatformIdentifier",
                "shipOrMobileLandStationIdentifier", "stationNumber", "stationOrSiteName", "longStationName")):
            return None
        lat = lon = None
    hour, minute, second = (_first(vals, k) or 0 for k in ("hour", "minute", "second"))
    try:
        time = f"{int(year):04d}-{int(month):02d}-{int(day):02d}T{int(hour):02d}:{int(minute):02d}:{int(second):02d}Z"
    except (TypeError, ValueError):
        return None
    if lon is not None and lon > 180:
        lon -= 360

    rec = {
        "time": time, "lat": None if lat is None else round(lat, 5), "lon": None if lon is None else round(lon, 5),
        "template": template,
        "folder": folder, "file": os.path.basename(path),
    }
    for k in ID_KEYS:
        v = _first(vals, k)
        if v is not None:
            rec[k] = v

    is_profile = template.startswith(PROFILE_TEMPLATES)
    # surface values (display units: degC, hPa, m/s, deg, m, s, PSU)
    sst = _first(vals, "seaSurfaceTemperature")
    if sst is None and not is_profile:
        sst = _first(vals, "oceanographicWaterTemperature")
    sal = _first(vals, "seaSurfaceSalinity")
    if sal is None and not is_profile:
        sal = _first(vals, "salinity")
    slp = _first(vals, "pressureReducedToMeanSeaLevel")
    if slp is None and template.startswith(("315008", "315009")):
        slp = _first(vals, "nonCoordinatePressure")  # buoy barometers sit at the sea surface
    surface = {
        "SST": k2c(sst),
        "AT": k2c(_first(vals, "airTemperature")),
        "DPT": k2c(_first(vals, "dewpointTemperature")),
        "RH": _first(vals, "relativeHumidity"),
        "SLP": None if slp is None else round(slp / 100, 1),
        "W": _first(vals, "windSpeed"),
        "D": _first(vals, "windDirection"),
        "WH": _first_of(vals, "significantWaveHeight", "heightOfWindWaves", "heightOfWaves"),
        "WP": _first_of(vals, "spectralPeakWavePeriod", "periodOfWindWaves", "periodOfWaves", "averageWavePeriod"),
        "SH": _first(vals, "heightOfSwellWaves"),
        "OSV": sal,
        "SL": _first_of(vals, "waterColumnHeight", "tidalElevationWithRespectToLocalChartDatum", "seaLevel"),
    }
    for k, v in surface.items():
        if v is not None and isinstance(v, (int, float)):
            rec[k] = round(float(v), 2)

    if is_profile:
        depth = vals.get("depthBelowWaterSurface") or []
        if not any(d is not None for d in depth):
            # Argo reports pressure (Pa); 1 dbar ~ 1 m is good enough for display
            depth = [None if p is None else p / 1e4 for p in vals.get("waterPressure") or []]
        temp = vals.get("oceanographicWaterTemperature") or []
        sal = vals.get("salinity") or []
        n = len(depth)
        if n and (len(temp) == n or len(sal) == n):
            levels = []
            for i in range(n):
                t = temp[i] if i < len(temp) else None
                s = sal[i] if i < len(sal) else None
                if depth[i] is None or (t is None and s is None):
                    continue
                levels.append([round(depth[i], 1), k2c(t), None if s is None else round(s, 3)])
            if levels:
                rec["profile"] = levels  # [[depth_m, temp_degC, salinity], ...]
    return rec


def _repaired_messages(path):
    """BUFR messages whose section-0 length is wrong (seen from one GTS centre): patch the length to the
    actual distance to the '7777' end marker and decode from memory. Returns ecCodes handles."""
    data = open(path, "rb").read()
    out, start = [], data.find(b"BUFR")
    while start >= 0:
        end = data.find(b"7777", start + 8)
        if end < 0:
            break
        msg = bytearray(data[start:end + 4])
        msg[4:7] = len(msg).to_bytes(3, "big")
        try:
            out.append(eccodes.codes_new_from_message(bytes(msg)))
        except Exception:
            pass
        start = data.find(b"BUFR", end + 4)
    return out


def _as_list(rec):
    if rec is None:
        return []
    return rec if isinstance(rec, list) else [rec]


def decode_file(args):
    path, folder = args
    records, errors = [], 0
    try:
        fh = open(path, "rb")
    except OSError:
        return records, 1
    with fh:
        handles = None  # set when the file needs the length repair below
        while True:
            try:
                h = eccodes.codes_bufr_new_from_file(fh) if handles is None else (handles.pop(0) if handles else None)
            except Exception:
                # e.g. WrongLengthError: the length in section 0 disagrees with where '7777' ends.
                # Re-read every BUFR...7777 segment with its length corrected; anything still
                # undecodable is counted as an error below.
                handles = _repaired_messages(path)
                if not handles:
                    errors += 1
                    break
                continue
            if h is None:
                break
            try:
                template = " ".join(str(d) for d in eccodes.codes_get_array(h, "unexpandedDescriptors"))
                n = eccodes.codes_get(h, "numberOfSubsets")
                if n == 1:
                    eccodes.codes_set(h, "unpack", 1)
                    records += _as_list(_record(_subset_values(h), template, path, folder))
                else:
                    eccodes.codes_set(h, "unpack", 1)  # subsets can only be extracted from an unpacked message
                    for i in range(1, n + 1):
                        eccodes.codes_set(h, "extractSubset", i)
                        eccodes.codes_set(h, "doExtractSubsets", 1)
                        s = eccodes.codes_clone(h)
                        try:
                            eccodes.codes_set(s, "unpack", 1)
                            for rec in _as_list(_record(_subset_values(s), template, path, folder)):
                                rec["subset"] = i
                                records.append(rec)
                        finally:
                            eccodes.codes_release(s)
            except Exception:
                errors += 1
            finally:
                eccodes.codes_release(h)
    return records, errors


def main():
    root, out = sys.argv[1], sys.argv[2]
    jobs = []
    for folder in BUFR_FOLDERS:
        for dp, _, files in os.walk(os.path.join(root, folder)):
            jobs += [(os.path.join(dp, f), folder) for f in files]
    jobs.sort()
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    n_rec = n_err = 0
    with open(out, "w") as fo, ProcessPoolExecutor() as pool:
        for i, (records, errors) in enumerate(pool.map(decode_file, jobs, chunksize=64), 1):
            for r in records:
                fo.write(json.dumps(r, separators=(",", ":")) + "\n")
            n_rec += len(records)
            n_err += errors
            if i % 5000 == 0:
                print(f"  {i}/{len(jobs)} files, {n_rec} observations", file=sys.stderr, flush=True)
    print(f"{len(jobs)} files -> {n_rec} observations ({n_err} undecodable messages) -> {out}")


if __name__ == "__main__":
    main()
