#!/usr/bin/env python3
"""Keep WIS2 stations in instrument_sys in step with the WIS2 ocean data on ERDDAP. Made to run from cron.

    python3 sync_stations.py --type Ship --dry-run   # show what would change, change nothing
    python3 sync_stations.py --type Ship             # apply
    python3 sync_stations.py --type Ship -v          # also list every station it changes

Platform types are set up in TYPES below. Pick them with --type (repeatable); none run by default. Each run, per type:
  1. reads that type's platforms from https://ocean-erddap.spc.int/erddap/tabledap/wis2_ocean_stations (the
     platforms seen in the last 30 days, with the time of each one's last report; ocean_pipeline refreshes it hourly)
  2. reads the WIS2 stations already in instrument_sys (GET /stations/?project=WIS2)
  3. creates the stations that are new (station_id WIS2_<WIS2 station id>, project WIS2, the type's API type)
  4. updates the stations that changed: position, variables, name, type, and is_active
  5. is_active: true if the last report is within --days (default 30), false otherwise. A platform that has gone
     quiet drops out of the ERDDAP list after 30 days; it is kept in instrument_sys and set inactive. When it
     reports again it is back in the list and set active again.

Nothing is ever deleted. A station is matched on station_id across all WIS2 types, so re-running never creates
duplicates, and a platform that ERDDAP moves to another type is updated, not created again. Only one run at a time
is allowed (lock file), since two overlapping runs could both create the same new station.

Settings (environment):
  INSITU_API          default https://ocean-obs-api.spc.int/insitu
  INSITU_TOKEN        the API's x-token, or
  INSITU_TOKEN_FILE   a file holding it (default: insitu.token next to this script; chmod 600)
  ERDDAP_URL          default https://ocean-erddap.spc.int/erddap
  SSL_CERT_FILE       CA bundle, only needed behind TLS inspection

Standard library only.
"""
import argparse
import csv
import fcntl
import io
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
API = os.environ.get("INSITU_API", "https://ocean-obs-api.spc.int/insitu").rstrip("/")
ERDDAP = os.environ.get("ERDDAP_URL", "https://ocean-erddap.spc.int/erddap").rstrip("/")
TOKEN_FILE = os.environ.get("INSITU_TOKEN_FILE", os.path.join(HERE, "insitu.token"))
LOCK_FILE = os.path.join(HERE, ".sync_stations.lock")
UA = {"User-Agent": "wis2-instrument-sys-sync/1.0"}  # ERDDAP blocks Python's default User-Agent

PROJECT = "WIS2"
REGISTRY = "wis2_ocean_stations"
DATA = "wis2_ocean_pacific"

# ERDDAP platform_type (as in wis2_ocean_stations) -> how it is loaded into instrument_sys.
#   api_type    type name on https://ocean-obs-api.spc.int/insitu/types/ (created there if missing)
#   enabled     run by default (others only with --type)
#   window      data window in each station's source_url; the WIS2 store keeps 30 days. instrument_sys shows the
#               newest data_limit (100) rows, so frequent reporters only need a short window.
#   min_count   fewer platforms than this on ERDDAP = something wrong upstream: that type is skipped this run, so
#               an ERDDAP outage never deactivates everything
# ERDDAP types not listed here: "Argo float" (in the registry; surface values only, profiles are in
# wis2_ocean_profiles) and "Tide gauge" (COSPPAC gauges are in the data but not in the registry).
TYPES = {
    "Ship":              {"api_type": "Ships",         "enabled": False, "window": "now-30days", "min_count": 50},
    "Drifting buoy":     {"api_type": "Drifting Buoy", "enabled": False, "window": "now-30days", "min_count": 20},
    "Moored buoy":       {"api_type": "Moored Buoy",   "enabled": False, "window": "now-30days", "min_count": 20},
    "Wave buoy":         {"api_type": "Wave Buoy",     "enabled": False, "window": "now-30days", "min_count": 5},
    "Coastal station":   {"api_type": "Coastal Station", "enabled": False, "window": "now-30days", "min_count": 5},
    "DART tsunami buoy": {"api_type": "DART Buoy",     "enabled": False, "window": "now-7days",  "min_count": 3},
}

# ERDDAP variable -> label shown in instrument_sys
VARIABLES = {
    "SST": "sea_surface_temperature (degC)",
    "AT": "air_temperature (degC)",
    "DPT": "dew_point_temperature (degC)",
    "RH": "relative_humidity (%)",
    "SLP": "air_pressure_at_sea_level (hPa)",
    "W": "wind_speed (m/s)",
    "D": "wind_from_direction (deg)",
    "WH": "wave_height (m)",
    "WP": "wave_period (s)",
    "SH": "swell_wave_height (m)",
    "OSV": "sea_water_salinity (PSU)",
    "SL": "sea_level (m)",
    "WCH": "water_column_height (m)",
}
COLUMNS = ["station", "platform_type", "wigos_id", "platform_name", "agency",
           "latitude", "longitude", "time", "variables_reported"]
# fields compared to decide whether an existing station needs an update
COMPARED = ["display_name", "description", "latitude", "longitude", "is_active", "variable_id", "variable_label",
            "source_url", "type_id", "access_method_id", "owner", "maintainer"]


# ---------------------------------------------------------------------------------------------- HTTP
def get_json(url, timeout=120):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def send(method, url, body, token):
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), method=method,
                                 headers={**UA, "Content-Type": "application/json", "x-token": token})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, ""
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")[:200]
    except (urllib.error.URLError, TimeoutError) as e:
        return 0, str(e)[:200]


def read_token():
    tok = os.environ.get("INSITU_TOKEN", "").strip()
    if not tok and os.path.exists(TOKEN_FILE):
        tok = open(TOKEN_FILE, encoding="utf-8").read().strip()
    return tok


# ---------------------------------------------------------------------------------------------- ERDDAP ships
def clean(v):
    v = (v or "").strip()
    return "" if v.lower() in ("nan", "null") else v


def erddap_registry():
    url = f"{ERDDAP}/tabledap/{REGISTRY}.csv?{','.join(COLUMNS)}"
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=120) as r:
        return list(csv.DictReader(io.StringIO(r.read().decode("utf-8"))))[1:]  # 2nd row: units


def station_body(r, ptype, type_id, now, days):
    """instrument_sys station for one ERDDAP registry row of platform type ptype, or (None, reason)."""
    sid = clean(r["station"])
    if not sid or "/" in sid or ":" in sid or sum(c.isalnum() for c in sid) < 3:
        return None, "unusable ID"
    try:
        lat, lon = float(r["latitude"]), float(r["longitude"])
        last = datetime.fromisoformat(clean(r["time"]).replace("Z", "+00:00"))
    except ValueError:
        return None, "no position or time"
    if lat != lat or lon != lon:
        return None, "no position"
    reported = [v.strip() for v in clean(r["variables_reported"]).split(",") if v.strip()]
    # platforms that so far sent only positions get every variable, so their chart fills in once they report more
    variables = [v for v in VARIABLES if v in reported] or [v for v in VARIABLES if v not in ("SL", "WCH")]
    query = ",".join(["time", "latitude", "longitude"] + variables)
    query += "&station=" + urllib.parse.quote(f'"{sid}"', safe="") + "&time%3E=" + TYPES[ptype]["window"]

    name = clean(r["platform_name"])
    wigos = clean(r["wigos_id"])
    agency = clean(r["agency"])
    details = ", ".join(x for x in (name, wigos if wigos != sid else "", agency and f"agency {agency}") if x)
    return {
        "station_id": "WIS2_" + re.sub(r"[^A-Za-z0-9_-]", "_", sid),
        "display_name": f"{name} ({sid})" if name else f"{ptype} {sid}",
        "description": f"WIS2 {ptype.lower()} {sid}" + (f" - {details}" if details else ""),
        "latitude": round(lat, 4),
        "longitude": round(lon, 4),
        "owner": "WIS2",
        "maintainer": "SPC (WIS2 via ocean-erddap.spc.int)",
        "country_id": 0,
        "is_active": now - last <= timedelta(days=days),
        "variable_id": "time," + ",".join(variables),
        "variable_label": "time," + ",".join(VARIABLES[v] for v in variables),
        "project": PROJECT,
        "type_id": type_id,
        "access_method_id": 2,      # pacioos_method (GeoJSON)
        "status_id": 1,             # active (not deleted)
        "token_id": None,
        "source_url": f"{ERDDAP}/tabledap/{DATA}.geoJson?{query}",
        "intervals": 0,
        "data_limit": 100,
        "bad_data": None,
        "mean": 0,
        "chart_type": "line",
    }, None


def changed(body, cur):
    out = {}
    for k in COMPARED:
        a, b = body.get(k), cur.get(k)
        if isinstance(a, float) or isinstance(b, float):
            if a is None or b is None or abs(float(a) - float(b)) > 1e-4:
                out[k] = a
        elif a != b:
            out[k] = a
    return out


# ---------------------------------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description="Sync WIS2 stations from ERDDAP into instrument_sys (cron).")
    ap.add_argument("--dry-run", action="store_true", help="change nothing, show what would happen")
    ap.add_argument("--days", type=int, default=30, help="a station is active if it reported within this many days")
    ap.add_argument("--type", action="append", choices=list(TYPES), metavar="TYPE",
                    help="ERDDAP platform type to sync, repeatable (default: the types with enabled True in TYPES; none are)")
    ap.add_argument("-v", "--verbose", action="store_true", help="list every station changed")
    a = ap.parse_args()
    run_types = a.type or [t for t, c in TYPES.items() if c["enabled"]]
    if not run_types:
        print('no type selected: pass --type, e.g. --type Ship (types: ' + ", ".join(TYPES) + ")")
        return 1

    lock = open(LOCK_FILE, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("another sync_stations.py run is still going; skipping this one")
        return 0

    now = datetime.now(timezone.utc)
    stamp = now.strftime("%Y-%m-%d %H:%M:%SZ")
    token = None

    # API types, by name; create the ones a selected type needs (not in a dry run)
    types = {t["value"]: t["id"] for t in get_json(f"{API}/types/")}
    for pt in run_types:
        name = TYPES[pt]["api_type"]
        if name in types:
            continue
        if a.dry_run:
            print(f"type {name!r} is missing on {API}/types/ and would be created")
            types[name] = None
            continue
        token = token or read_token()
        if not token:
            print(f"no token: set INSITU_TOKEN or put it in {TOKEN_FILE}")
            return 1
        code, msg = send("POST", f"{API}/types/", {"value": name}, token)
        if code != 200:
            print(f"{stamp} could not create type {name!r}: HTTP {code} {msg}")
            return 1
        types = {t["value"]: t["id"] for t in get_json(f"{API}/types/")}
        print(f"created type {name!r} (id {types.get(name)})")

    registry = erddap_registry()

    # everything WIS2 in instrument_sys, by station_id (all types, so nothing is ever created twice)
    existing, dups = {}, []
    for s in get_json(f"{API}/stations/?project={PROJECT}"):
        if s["station_id"] in existing:
            dups.append(s["station_id"])
        else:
            existing[s["station_id"]] = s

    plan, lines = [], []   # plan: (action, station_id, method, url, body)
    for pt in run_types:
        cfg = TYPES[pt]
        type_id = types[cfg["api_type"]]
        wanted, skipped = {}, {}
        for r in registry:
            if clean(r["platform_type"]) != pt:
                continue
            body, why = station_body(r, pt, type_id, now, a.days)
            if body is None:
                skipped[why] = skipped.get(why, 0) + 1
            elif body["station_id"] not in wanted:
                wanted[body["station_id"]] = body
        if len(wanted) < cfg["min_count"]:
            lines.append(f"{pt}: ERDDAP lists only {len(wanted)} (expected at least {cfg['min_count']}); "
                         "skipped this run, nothing changed")
            continue
        mine = {sid: st for sid, st in existing.items() if st.get("type_value") == cfg["api_type"]}
        counts = {}
        for sid, body in wanted.items():
            cur = existing.get(sid)
            if cur is None:
                act, item = "create", (f"{API}/stations/", "POST", body)
            else:
                diff = changed(body, cur)
                if not diff:
                    continue
                act = ("activate" if diff.get("is_active") is True else
                       "deactivate" if diff.get("is_active") is False else "update")
                item = (f"{API}/stations/{cur['id']}", "PUT", diff)
            counts[act] = counts.get(act, 0) + 1
            plan.append((act, sid, item[1], item[0], item[2]))
        for sid, cur in mine.items():   # gone from this type on ERDDAP: no report in the last 30 days
            if sid not in wanted and cur.get("is_active"):
                counts["deactivate"] = counts.get("deactivate", 0) + 1
                plan.append(("deactivate", sid, "PUT", f"{API}/stations/{cur['id']}", {"is_active": False}))
        n_active = sum(b["is_active"] for b in wanted.values())
        line = (f"{pt}: ERDDAP {len(wanted)} (active in {a.days} d: {n_active}), instrument_sys {len(mine)}; "
                + (", ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "nothing to change"))
        if skipped:
            line += "; skipped " + ", ".join(f"{k} {v}" for k, v in sorted(skipped.items()))
        lines.append(line)

    print(f"{stamp} " + " | ".join(lines))
    if dups:
        print(f"WARNING: {len(dups)} duplicate station_ids already in instrument_sys: {', '.join(sorted(set(dups))[:20])}")
    if a.verbose or a.dry_run:
        for act, sid, _m, _u, body in plan:
            extra = "" if act == "create" else " " + ",".join(sorted(body))
            print(f"  {act:10} {sid}{extra}")
    if a.dry_run:
        print("dry run: nothing changed")
        return 0
    if not plan:
        return 0

    token = token or read_token()
    if not token:
        print(f"no token: set INSITU_TOKEN or put it in {TOKEN_FILE}")
        return 1
    ok, failed = 0, []
    for act, sid, method, url, body in plan:
        code, msg = send(method, url, body, token)
        if code == 200:
            ok += 1
        else:
            failed.append(f"{act} {sid}: HTTP {code} {msg}")
            if code == 401:
                print("token rejected (HTTP 401); stopping")
                break
            if ok == 0 and len(failed) >= 10:
                print("first 10 changes all failed; stopping")
                break
    print(f"done: {ok} ok, {len(failed)} failed")
    for f in failed[:50]:
        print("  " + f)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
