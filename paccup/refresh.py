"""Pull fresh positions and, when the data changed, recompute the routes.

This is the "keep the app live" job. One pass:

1. ingest the latest YB positions (gentle: the YB client caches + rate-limits);
2. if new fixes arrived, recompute every fleet boat's optimal route and
   comparison plus the wind slice, writing them straight into the API's cache
   so the next request is instant and current.

Run it on an interval with ``scripts/poll.py``, or let the API run it in the
background (``PACCUP_POLL=1``). In Kubernetes it also works as a CronJob.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
import time

import numpy as np

from . import api  # compute_* funcs, cache keys, warm(), paths
from . import db as dbmod
from .ingest import ingest_race
from .weather import OpenMeteoSource, OpenMeteoMarineSource

RACE = api.RACE
DB = api.DB
YB_CACHE = os.path.join(api.DATA, "yb_cache")
STATE = os.path.join(api.CACHE, "refresh_state.json")


def _corridor_fields():
    """One GFS, one ERA5, and one marine field over the whole course, shared by
    every boat.

    This is the fix for per-boat weather fetching: a recompute makes a few
    Open-Meteo requests instead of a set per boat, so the poller doesn't
    rate-limit. The marine field (current + waves over the sailed window) is what
    the physics-based ``compare`` measures time-lost against.
    """
    conn = dbmod.connect(DB)
    marks = conn.execute("SELECT lat, lon FROM course_marks WHERE race_code=? ORDER BY seq",
                         (RACE,)).fetchall()
    gun = conn.execute("SELECT MIN(start) AS s FROM boats WHERE race_code=?", (RACE,)).fetchone()["s"]
    conn.close()
    lats = [m["lat"] for m in marks]; lons = [m["lon"] for m in marks]
    lat0, lat1, lon0, lon1 = min(lats) - 5, max(lats) + 5, min(lons) - 5, max(lons) + 5
    now = dt.datetime.now(dt.timezone.utc)
    gun_dt = dt.datetime.fromtimestamp(gun, dt.timezone.utc)
    gfs = OpenMeteoSource("gfs", cache_dir=api.WX).load_field(
        lat0, lon0, lat1, lon1, now, now + dt.timedelta(days=16), step_deg=1.5)
    era5 = OpenMeteoSource("era5", cache_dir=api.WX).load_field(
        lat0, lon0, lat1, lon1, gun_dt, now, step_deg=1.0)
    # marine history back to the earliest gun; the compare route is entirely in the
    # past, so only a small forecast window is needed forward of "now".
    past_days = max(1, math.ceil((now - gun_dt).total_seconds() / 86400) + 1)
    marine = OpenMeteoMarineSource(cache_dir=api.WX, past_days=past_days).load_field(
        lat0, lon0, lat1, lon1, gun_dt, now, step_deg=1.0, forecast_days=2)
    return gfs, era5, marine


def _weather_slice(field):
    now = dt.datetime.now(dt.timezone.utc).timestamp()
    k = int(np.argmin(np.abs(field.times - now)))
    return {"lat0": float(field.lats[0]), "lat1": float(field.lats[-1]),
            "lon0": float(field.lons[0]), "lon1": float(field.lons[-1]),
            "ny": int(len(field.lats)), "nx": int(len(field.lons)), "time": int(field.times[k]),
            "u": [round(float(x), 2) for x in field.u10[k].ravel()],
            "v": [round(float(x), 2) for x in field.v10[k].ravel()],
            "temp": [round(float(x), 1) for x in field.t2m[k].ravel()],
            "pressure": [round(float(x), 1) for x in field.mslp[k].ravel()]}


def _max_fix_time(race: str) -> int:
    conn = dbmod.connect(DB)
    try:
        r = conn.execute("SELECT MAX(at) AS m FROM positions WHERE race_code=?", (race,)).fetchone()
        return int(r["m"]) if r and r["m"] is not None else 0
    finally:
        conn.close()


def _load_state() -> dict:
    return json.load(open(STATE)) if os.path.exists(STATE) else {}


def _boat_max_times(race: str) -> dict:
    """{boat_id: latest fix time} for every boat with a track."""
    conn = dbmod.connect(DB)
    try:
        rows = conn.execute(
            "SELECT boat_id, MAX(at) AS m FROM positions WHERE race_code=? GROUP BY boat_id", (race,))
        return {r["boat_id"]: int(r["m"]) for r in rows if r["m"] is not None}
    finally:
        conn.close()


def _rebuild_fleet_rows(fleet):
    """Assemble the fleet/standings list from each boat's cached comparison."""
    rows = []
    for slug, bid, name in fleet:
        cmp = api._read(api.key_compare(RACE, slug, "era5"))
        if cmp and "boat" in cmp:
            rows.append({"slug": slug, "boat": cmp["boat"], "tcf": cmp["tcf"],
                         "time_lost_h": cmp.get("time_lost_hours"),
                         "corr_h": cmp.get("corrected_time_lost_hours"),
                         "max_div": cmp.get("max_divergence_nm")})
        else:
            rows.append({"slug": slug, "boat": name, "corr_h": None, "pending": True})
    rows.sort(key=lambda r: (r.get("corr_h") is None, r.get("corr_h", 1e9)))
    return rows


def warm_rolling_fleet(physics=("wind", "full")) -> int:
    """Warm the rolling (scrub-optimal) routes for every boat, so the timeline
    optimal + physics ETAs are ready without a selection. Heavy (one isochrone
    family per boat per mode) — serialized through the API's heavy semaphore so it
    never thrashes on-demand requests. Skips anything already fresh.
    """
    conn = dbmod.connect(DB)
    fleet = api._fleet_boats(conn)
    conn.close()
    warmed = 0
    for mode in physics:
        for slug, bid, name in fleet:
            key = api.key_rolling(RACE, slug, 6.0, mode)
            path = os.path.join(api.CACHE, key + ".json")
            if os.path.exists(path) and (time.time() - os.path.getmtime(path)) < api.ROLLING_TTL:
                continue
            try:
                with api._HEAVY:
                    api.warm(key, api.compute_rolling(RACE, slug, bid, 6.0, mode))
                warmed += 1
            except Exception as e:
                print(f"[warm] rolling {slug}/{mode}: {e}")
    return warmed


def warm_overlays() -> int:
    """Keep the map overlays (wind/temp/pressure + ocean current) hot so toggling
    one never waits on a 7-9s fetch. These are cheap (one field fetch + slice each)
    and do NOT use the heavy semaphore, so this runs on its own fast cadence and is
    never starved by the multi-hour rolling grind. Cached for api.CACHE_TTL (1h),
    so warming more often than that keeps them permanently warm."""
    warmed = 0
    try:  # GFS wind/temp/pressure overlay (era5 is a routing model, not an overlay)
        api.warm(api.key_weather(RACE, "gfs"), api.compute_weather(RACE, "gfs"))
        warmed += 1
    except Exception as e:
        print(f"[warm] weather gfs: {e}")
    try:  # ocean current overlay
        api.warm(f"current_{RACE}", api.compute_current(RACE))
        warmed += 1
    except Exception as e:
        print(f"[warm] current: {e}")
    return warmed


def warm_fleet_pass(rolling: bool = True) -> dict:
    """One full keep-warm pass: ingest + recompute standings data for every boat,
    then (optionally) warm the rolling optimal for the whole fleet."""
    state = refresh_once()
    if rolling:
        n = warm_rolling_fleet()
        state["rolling_warmed"] = n
        print(f"[warm] rolling fleet warmed {n} boat/modes")
    return state


def refresh_once(recompute: bool = True, yb_min_interval: int = 600) -> dict:
    """One pull pass; re-route only the boats whose latest fix advanced."""
    now = int(time.time())
    report = ingest_race(DB, RACE, cache_dir=YB_CACHE, min_interval=yb_min_interval)

    prev = _load_state()
    prev_at = prev.get("boat_at", {})           # {str(boat_id): last-computed fix time}
    boat_now = _boat_max_times(RACE)
    latest = max(boat_now.values(), default=0)

    conn = dbmod.connect(DB)
    fleet = api._fleet_boats(conn)              # boats with a (real or approx) polar
    conn.close()
    # only boats whose newest fix is newer than what we last routed from
    to_do = [(slug, bid, name) for slug, bid, name in fleet
             if boat_now.get(bid, 0) > prev_at.get(str(bid), 0)]

    new_at = dict(prev_at)
    recomputed, failed = [], []
    wx_error = None
    if to_do and recompute:
        try:
            gfs, era5, marine = _corridor_fields()   # shared GFS + ERA5 + marine
        except Exception as e:
            # weather unavailable (e.g. Open-Meteo 429) — skip recompute this pass,
            # leave every boat's boat_at unchanged so they retry next cycle.
            gfs = era5 = marine = None
            wx_error = str(e)
            print(f"[refresh] weather fetch failed, skipping recompute: {e}")
        if gfs is not None:
            # Recompute boats serially. Threads don't help here — the isochrone
            # routing is pure-Python CPU-bound, so a thread pool just time-slices one
            # core (GIL) and each boat runs slower with no throughput gain. Each boat
            # is bounded (min_increase prune + wall-clock deadline -> wind fallback),
            # so a slow boat delays but doesn't stall the pass. Publish standings as
            # we go so the table fills progressively rather than all-at-once.
            for i, (slug, bid, name) in enumerate(to_do):
                try:
                    api.warm(api.key_optimal(RACE, slug, "gfs", "current"),
                             api.compute_optimal(RACE, slug, bid, "gfs", "current", field=gfs))
                    api.warm(api.key_compare(RACE, slug, "era5"),
                             api.compute_compare(RACE, slug, bid, "era5", field=era5,
                                                 marine=marine, physics="full"))
                    new_at[str(bid)] = boat_now[bid]   # mark this boat routed up to here
                    recomputed.append(slug)
                except Exception as e:
                    print(f"[refresh] {slug}: recompute failed: {e}")  # leave boat_at -> retry
                    failed.append(slug)
                # refresh the fleet/standings cache every few boats so the table fills
                # in progressively during a long pass instead of only at the end.
                if (i + 1) % 5 == 0:
                    api.warm(api.key_fleet(RACE, "era5"), _rebuild_fleet_rows(fleet))
            # standings/fleet reflect all boats (fresh + previously cached), weather refreshed
            api.warm(api.key_fleet(RACE, "era5"), _rebuild_fleet_rows(fleet))
            api.warm(api.key_weather(RACE, "gfs"), _weather_slice(gfs))

    state = {
        "last_refresh": now,
        "last_refresh_iso": dt.datetime.fromtimestamp(now, dt.timezone.utc).isoformat(),
        "latest_fix": latest,
        "latest_fix_iso": dt.datetime.fromtimestamp(latest, dt.timezone.utc).isoformat() if latest else None,
        "boats": report.boats,
        "positions": report.positions_written,
        "moved": len(to_do),
        "recomputed": recomputed,
        "failed": failed,
        "weather_error": wx_error,
        "boat_at": new_at,
    }
    with open(STATE, "w") as f:
        json.dump(state, f)
    print(f"[refresh] {state['last_refresh_iso']}  moved={len(to_do)}  "
          f"recomputed={len(recomputed)} failed={len(failed)}")
    return state
