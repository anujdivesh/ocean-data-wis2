"""Download the station reference lists used to place and name stations.

    .venv/bin/python fetch_metadata.py work/metadata

  oscar.json  WMO OSCAR/Surface: every registered station (WIGOS ids, name, position, type). Gives
              positions for land SYNOP stations and any platform whose reports carry no position.
  ioc.json    IOC Sea Level Station Monitoring Facility: tide gauges with DCP / OT12 ids, sensors and
              sampling. Places and decodes the raw DCP sea-level messages, and names tide gauges.
Both are public; re-run occasionally (stations change slowly).
"""
import json
import os
import sys
import urllib.request

OSCAR = "https://oscar.wmo.int/surface/rest/api/search/station"
IOC = "https://www.ioc-sealevelmonitoring.org/service.php?query=stationlist&showall=all"


def get(url, attempts=5):
    """JSON from url; the OSCAR list is ~40 MB and connections sometimes drop mid-transfer, so retry."""
    import time
    req = urllib.request.Request(url, headers={"User-Agent": "wis2-ocean-preprocessing"})
    for i in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                return json.loads(r.read())
        except Exception as e:  # IncompleteRead, timeouts, resets
            if i == attempts:
                raise
            print(f"  {url}: {type(e).__name__}, retry {i}/{attempts - 1} in {10 * i} s", file=sys.stderr)
            time.sleep(10 * i)


def main():
    out = sys.argv[1]
    os.makedirs(out, exist_ok=True)

    stations, page = [], 1
    while True:
        d = get(f"{OSCAR}?page={page}")
        rows = d.get("stationSearchResults") or []
        stations += rows
        if not rows or len(stations) >= d.get("totalCount", 0):
            break
        page += 1
    seen, compact = set(), []
    for s in stations:
        if s.get("id") in seen:
            continue
        seen.add(s.get("id"))
        wigos = [w["wigosStationIdentifier"] for w in s.get("wigosStationIdentifiers") or []] or [s.get("wigosId")]
        compact.append({"name": s.get("name"), "lat": s.get("latitude"), "lon": s.get("longitude"),
                        "type": s.get("stationTypeName"), "territory": s.get("territory"), "wigos": wigos})
    json.dump(compact, open(f"{out}/oscar.json", "w"))
    print(f"OSCAR: {len(compact)} stations")

    ioc = get(IOC)
    keep = ("Code", "Location", "countryname", "Lat", "Lon", "DCP_ID", "OT12Code", "GlossID", "WMO", "sensor",
            "rate", "samples", "units", "timeorder", "connect")
    json.dump([{k: s.get(k) for k in keep} for s in ioc], open(f"{out}/ioc.json", "w"))
    print(f"IOC: {len(ioc)} sensor entries")


if __name__ == "__main__":
    main()
