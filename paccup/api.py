"""FastAPI backend for the PacCup Router frontend.

Thin HTTP layer over the existing modules:

* ``/api/races/{race}/setup`` and ``/tracks`` are served live from SQLite.
* ``/optimal``, ``/compare`` and ``/fleet`` run the router/comparison on demand,
  cached to disk with a TTL so repeat requests are instant and Open-Meteo is
  hit at most once per (boat, mode) per TTL window.
* ``/weather`` exports a wind slice for the globe overlay.
* the built frontend (``frontend/dist``) is mounted at ``/``.

Run locally:  ``uvicorn paccup.api:app --reload``
"""
from __future__ import annotations

import datetime as dt
import json
import os
import threading
import time
from typing import Optional

import numpy as np
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from . import db as dbmod
from .compare import compare
from .rolling import rolling_optimal
from .router import optimize
from .weather import OpenMeteoSource, WeatherField

ROOT = os.path.join(os.path.dirname(__file__), "..")
DATA = os.path.join(ROOT, "data")
DB = os.path.join(DATA, "positions.db")
CACHE = os.path.join(DATA, "cache")
WX = os.path.join(DATA, "wx_cache")
DIST = os.path.join(ROOT, "frontend", "dist")
os.makedirs(CACHE, exist_ok=True)

RACE = "paccup2026"
CACHE_TTL = 3600  # seconds; heavy results are recomputed at most hourly
ROLLING_TTL = 12 * 3600  # rolling optimal is ~40 routes/boat; a full-fleet warm pass
# takes hours, so keep results fresh well past one pass — otherwise the warmer treadmills,
# re-computing entries that expire before the pass even finishes and never goes idle.

app = FastAPI(title="PacCup Router API")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


# --- helpers ---------------------------------------------------------------
def _conn():
    return dbmod.connect(DB)


def _cached(key: str, ttl: int, produce):
    """Return JSON from data/cache/<key>.json if fresh, else produce+store it."""
    path = os.path.join(CACHE, key + ".json")
    if os.path.exists(path) and (time.time() - os.path.getmtime(path)) < ttl:
        with open(path) as f:
            return json.load(f)
    return warm(key, produce())


# --- heavy compute off the request path ------------------------------------
# Isochrone routing is CPU-bound pure Python; running several at once just
# thrashes under the GIL. Cap concurrency and NEVER block a request on it:
# serve cache (even stale) instantly and refresh in the background; a truly
# cold key returns 202 "computing" that the client polls.
_HEAVY = threading.Semaphore(int(os.environ.get("PACCUP_HEAVY_CONCURRENCY", "1")))
_inflight: set = set()
_inflight_lock = threading.Lock()
# live progress of in-flight warms, surfaced at /api/compute_status so the UI can
# show what's being calculated and how far along.
_progress: dict = {}
_progress_lock = threading.Lock()


def _set_progress(key, label, done, total, state="running"):
    with _progress_lock:
        _progress[key] = {"label": label, "done": done, "total": total, "state": state}


def _clear_progress(key):
    with _progress_lock:
        _progress.pop(key, None)


def _trigger_warm(key: str, produce, label: str = None):
    """Start at most one background warm per key, gated by the heavy semaphore.

    ``produce`` receives a ``report(done, total)`` callback so long jobs (rolling)
    can publish progress; short jobs just ignore it.
    """
    with _inflight_lock:
        if key in _inflight:
            return
        _inflight.add(key)
    lbl = label or key
    _set_progress(key, lbl, 0, 1, "queued")

    def run():
        try:
            _set_progress(key, lbl, 0, 1, "running")
            with _HEAVY:
                warm(key, produce(lambda d, t: _set_progress(key, lbl, d, t)))
        except Exception as e:
            print(f"[warm] {key}: {e}")
        finally:
            _clear_progress(key)
            with _inflight_lock:
                _inflight.discard(key)

    threading.Thread(target=run, daemon=True).start()


def _cached_or_warm(key: str, ttl: int, produce, label: str = None):
    """Stale-while-revalidate for heavy results. Fresh cache → serve it. Stale →
    serve stale now, refresh in background. Cold → 202 so the client polls.

    ``produce`` takes one arg: a ``report(done, total)`` progress callback.
    """
    path = os.path.join(CACHE, key + ".json")
    exists = os.path.exists(path)
    fresh = exists and (time.time() - os.path.getmtime(path)) < ttl
    if not fresh:
        _trigger_warm(key, produce, label)
    if exists:
        with open(path) as f:
            return json.load(f)
    return JSONResponse({"status": "computing", "key": key}, status_code=202)


def warm(key: str, value):
    """Write a computed value into the cache (used by the background refresher)."""
    with open(os.path.join(CACHE, key + ".json"), "w") as f:
        json.dump(value, f, separators=(",", ":"))
    return value


def _fleet_boats(conn):
    """Boats we have polars for, matched to their YB id by name. -> [(slug,id,name)]"""
    idx = json.load(open(os.path.join(DATA, "fleet_index.json")))
    by_name = {r["name"]: r["boat_id"] for r in
               conn.execute("SELECT name, boat_id FROM boats WHERE race_code=?", (RACE,))}
    out = []
    for slug, info in idx.items():
        bid = by_name.get(info["boat"])
        if bid is not None:
            out.append((slug, bid, info["boat"]))
    return out


def _slug_for(conn, boat_id: int) -> Optional[str]:
    row = conn.execute("SELECT name FROM boats WHERE race_code=? AND boat_id=?",
                       (RACE, boat_id)).fetchone()
    if not row:
        return None
    idx = json.load(open(os.path.join(DATA, "fleet_index.json")))
    for slug, info in idx.items():
        if info["boat"] == row["name"]:
            return slug
    return None


# --- setup / tracks (live) -------------------------------------------------
@app.get("/api/health")
def health():
    return {"ok": True, "race": RACE}


@app.get("/api/races/{race}/setup")
def setup(race: str):
    conn = _conn()
    try:
        r = conn.execute("SELECT title, start, stop FROM races WHERE race_code=?", (race,)).fetchone()
        if not r:
            raise HTTPException(404, f"race {race} not ingested")
        marks = [dict(m) for m in conn.execute(
            "SELECT seq, name, lat, lon FROM course_marks WHERE race_code=? ORDER BY seq", (race,))]
        boats = [dict(b) for b in conn.execute(
            "SELECT boat_id, name, sail, model, status, division FROM boats WHERE race_code=? ORDER BY name", (race,))]
        fleet = {s: True for s, _, _ in _fleet_boats(conn)}
        idx = json.load(open(os.path.join(DATA, "fleet_index.json")))
        name_to_slug = {v["boat"]: k for k, v in idx.items()}
        for b in boats:
            b["slug"] = name_to_slug.get(b["name"])
            b["has_polar"] = b["slug"] is not None
            info = idx.get(b["slug"], {}) if b["slug"] else {}
            b["approx"] = bool(info.get("approx"))
            b["approx_class"] = info.get("approx_class")
        return {"title": r["title"], "start": r["start"], "stop": r["stop"],
                "marks": marks, "boats": boats}
    finally:
        conn.close()


@app.get("/api/races/{race}/tracks")
def tracks(race: str):
    conn = _conn()
    try:
        out = {}
        for b in conn.execute("SELECT boat_id FROM boats WHERE race_code=?", (race,)):
            rows = dbmod.track(conn, race, b["boat_id"])
            out[b["boat_id"]] = [[round(r["lon"], 4), round(r["lat"], 4), r["at"]] for r in rows]
        return out
    finally:
        conn.close()


# --- compute functions (shared by endpoints and the refresher) -------------
# Each returns a plain dict and has a stable cache key, so the background
# refresher can warm the very same file an endpoint reads.
def key_optimal(race, slug, mode, origin): return f"optimal_{race}_{slug}_{mode}_{origin}"
def key_compare(race, slug, mode, physics="full"): return f"compare_{race}_{slug}_{mode}_{physics}"
def key_fleet(race, mode): return f"fleet_{race}_{mode}"
def key_weather(race, mode): return f"weather_{race}_{mode}"
def key_rolling(race, slug, cad, physics="wind"): return f"rolling_{race}_{slug}_c{cad}_{physics}"


def compute_rolling(race, slug, boat_id, cadence_h=6.0, physics="wind", progress=None):
    return rolling_optimal(DB, race, slug, boat_id, cadence_h=cadence_h,
                           step_hours=6.0, grid_deg=1.5, wx_cache=WX,
                           physics=physics, progress=progress)


def _pretty(slug):
    return slug.replace("-", " ").title()


def compute_optimal(race, slug, boat_id, mode="gfs", origin="current", field=None):
    r = optimize(DB, race, slug, boat_id, mode=mode, origin=origin,
                 step_hours=6.0, grid_deg=1.5, wx_cache=WX, field=field)
    finish_at = r.points[-1].at if r.points else None
    return {"boat": r.boat, "mode": mode, "origin": origin,
            "reached_finish": r.reached_finish, "not_started": r.not_started,
            "eta_hours": None if r.not_started else round(r.hours, 1),
            "finish_at": None if r.not_started else finish_at,
            "hindsight_horizon": r.hindsight_horizon, "forecast_frac": r.forecast_frac,
            "points": [{"lat": round(p.lat, 4), "lon": round(p.lon, 4), "at": p.at,
                        "tws": round(p.tws, 1), "spd": round(p.speed, 1)} for p in r.points],
            "steps": r.steps, "critical": r.critical}


def compute_compare(race, slug, boat_id, mode="era5", field=None, marine=None, physics="full"):
    # physics="full" measures time-lost against the currents+waves optimal (the fair
    # benchmark) rather than the wind-only ideal. field/marine are the shared corridor
    # fields when the fleet refresher recomputes many boats at once; None => built here.
    # physics routing is ~3x heavier than wind; coarsen to 3h/1.5deg — validated to
    # give the same time-lost (to the hour) as 1h/1deg while cutting compute ~3x.
    # min_increase=40 prunes the isochrone frontier (bounds the explosion that made
    # some boats take 10-20min); deadline_s is a hard backstop -> wind fallback for
    # the rare route that still blows up (data-dependent), so one boat can't stall
    # the whole fleet warm.
    c = compare(DB, race, slug, boat_id, mode=mode, step_hours=3.0, grid_deg=1.5, wx_cache=WX,
                field=field, marine=marine, physics=physics,
                min_increase=40.0, deadline_s=120.0)
    ns = c.not_started
    return {"boat": c.boat, "mode": mode, "physics": c.physics, "window": c.window,
            "tcf": c.tcf, "not_started": ns,
            "actual_distance_nm": c.actual_distance_nm, "optimal_distance_nm": c.optimal_distance_nm,
            "actual_hours": c.actual_hours, "optimal_hours": c.optimal_hours,
            "time_lost_hours": None if ns else round(c.time_lost_hours, 2),
            "corrected_time_lost_hours": None if ns or c.corrected_time_lost_hours is None
            else round(c.corrected_time_lost_hours, 2),
            "extra_distance_nm": round(c.extra_distance_nm, 1),
            "max_divergence_nm": c.max_divergence_nm,
            "not_started": c.not_started,
            "hindsight_horizon": c.hindsight_horizon, "forecast_frac": c.forecast_frac,
            "actual_pts": c.actual_pts, "optimal_pts": c.optimal_pts,
            "divergence": c.divergence, "per_day": c.per_day}


def compute_fleet(race, mode="era5"):
    conn = _conn(); boats = _fleet_boats(conn); conn.close()
    rows = []
    for slug, bid, name in boats:
        try:
            c = compare(DB, race, slug, bid, mode=mode, step_hours=3.0, grid_deg=1.5, wx_cache=WX,
                        physics="full", min_increase=40.0, deadline_s=120.0)
            rows.append({"slug": slug, "boat": c.boat, "tcf": c.tcf,
                         "time_lost_h": round(c.time_lost_hours, 2),
                         "corr_h": round(c.corrected_time_lost_hours, 2)
                         if c.corrected_time_lost_hours is not None else None,
                         "max_div": c.max_divergence_nm,
                         "hindsight_horizon": c.hindsight_horizon,
                         "forecast_frac": c.forecast_frac})
        except Exception as e:  # a boat may lack data / hit a rate limit
            rows.append({"slug": slug, "boat": name, "error": str(e)})
    rows.sort(key=lambda r: (r.get("corr_h") is None, r.get("corr_h", 1e9)))
    return rows


def compute_weather(race, mode="gfs"):
    conn = _conn()
    marks = conn.execute("SELECT lat, lon FROM course_marks WHERE race_code=? ORDER BY seq",
                         (race,)).fetchall()
    conn.close()
    lats = [m["lat"] for m in marks]; lons = [m["lon"] for m in marks]
    lat0, lat1 = min(lats), max(lats); lon0, lon1 = min(lons), max(lons)
    src = OpenMeteoSource(model=mode, cache_dir=WX)
    start = dt.datetime.now(dt.timezone.utc)
    f = src.load_field(lat0 - 3, lon0 - 3, lat1 + 3, lon1 + 3, start,
                       start + dt.timedelta(days=2), step_deg=1.5)
    k = int(np.argmin(np.abs(f.times - start.timestamp())))
    return {"lat0": float(f.lats[0]), "lat1": float(f.lats[-1]),
            "lon0": float(f.lons[0]), "lon1": float(f.lons[-1]),
            "ny": int(len(f.lats)), "nx": int(len(f.lons)), "time": int(f.times[k]),
            "u": [round(float(x), 2) for x in f.u10[k].ravel()],
            "v": [round(float(x), 2) for x in f.v10[k].ravel()],
            "temp": [round(float(x), 1) for x in f.t2m[k].ravel()],
            "pressure": [round(float(x), 1) for x in f.mslp[k].ravel()]}


def _course_box(race):
    conn = _conn()
    marks = conn.execute("SELECT lat, lon FROM course_marks WHERE race_code=? ORDER BY seq",
                         (race,)).fetchall()
    conn.close()
    lats = [m["lat"] for m in marks]; lons = [m["lon"] for m in marks]
    return min(lats), min(lons), max(lats), max(lons)


def compute_current(race):
    from .weather import OpenMeteoMarineSource
    lat0, lon0, lat1, lon1 = _course_box(race)
    src = OpenMeteoMarineSource(cache_dir=WX)
    return src.slice(lat0 - 3, lon0 - 3, lat1 + 3, lon1 + 3, dt.datetime.now(dt.timezone.utc), step_deg=1.5)


# --- endpoints (lazy: serve fresh cache, else compute) ---------------------
@app.get("/api/races/{race}/boats/{boat_id}/optimal")
def optimal(race: str, boat_id: int, mode: str = Query("gfs"), origin: str = Query("current")):
    conn = _conn(); slug = _slug_for(conn, boat_id); conn.close()
    if not slug:
        raise HTTPException(404, "no polar for that boat")
    return _cached_or_warm(key_optimal(race, slug, mode, origin), CACHE_TTL,
                           lambda report: compute_optimal(race, slug, boat_id, mode, origin),
                           label=f"{_pretty(slug)} · route home")


@app.get("/api/races/{race}/boats/{boat_id}/compare")
def compare_boat(race: str, boat_id: int, mode: str = Query("era5")):
    conn = _conn(); slug = _slug_for(conn, boat_id); conn.close()
    if not slug:
        raise HTTPException(404, "no polar for that boat")
    return _cached_or_warm(key_compare(race, slug, mode), CACHE_TTL,
                           lambda report: compute_compare(race, slug, boat_id, mode),
                           label=f"{_pretty(slug)} · hindsight")


@app.get("/api/races/{race}/boats/{boat_id}/rolling")
def rolling(race: str, boat_id: int, cadence_h: float = Query(6.0),
            physics: str = Query("wind")):
    """Optimal-remaining-to-finish routes anchored at each ~cadence_h of the
    boat's track. ``physics=wind`` is wind-only; ``physics=full`` folds in ocean
    current + wave derating. Precomputed + cached so the client scrubs by lookup."""
    physics = "full" if physics == "full" else "wind"
    conn = _conn(); slug = _slug_for(conn, boat_id); conn.close()
    if not slug:
        raise HTTPException(404, "no polar for that boat")
    tag = "optimal+physics" if physics == "full" else "optimal routes"
    return _cached_or_warm(key_rolling(race, slug, cadence_h, physics), ROLLING_TTL,
                           lambda report: compute_rolling(race, slug, boat_id, cadence_h, physics, progress=report),
                           label=f"{_pretty(slug)} · {tag}")


@app.get("/api/races/{race}/fleet")
def fleet(race: str, mode: str = Query("era5")):
    return _cached_or_warm(key_fleet(race, mode), CACHE_TTL,
                           lambda report: compute_fleet(race, mode), label="Fleet standings")


@app.get("/api/compute_status")
def compute_status():
    """What heavy computations are in flight, and how far along (for the UI)."""
    with _progress_lock:
        active = sorted(_progress.values(), key=lambda p: p["label"])
    return {"active": active}


@app.get("/api/races/{race}/weather")
def weather(race: str, mode: str = Query("gfs")):
    """Wind + air-temperature slice over the corridor, for the globe overlays."""
    return _cached(key_weather(race, mode), CACHE_TTL, lambda: compute_weather(race, mode))


@app.get("/api/races/{race}/current")
def current(race: str):
    """Ocean-current + SST slice over the corridor (Open-Meteo Marine)."""
    return _cached(f"current_{race}", CACHE_TTL, lambda: compute_current(race))


@app.get("/api/races/{race}/divisions")
def divisions(race: str):
    conn = _conn()
    try:
        rows = conn.execute(
            "SELECT division, COUNT(*) AS n FROM boats WHERE race_code=? AND division IS NOT NULL "
            "GROUP BY division ORDER BY division", (race,)).fetchall()
        return [{"division": r["division"], "count": r["n"]} for r in rows]
    finally:
        conn.close()


@app.get("/api/races/{race}/standings")
def standings(race: str, all_boats: bool = Query(False),
              division: Optional[str] = Query(None), cls: Optional[str] = Query(None)):
    """Per-boat metrics for the sortable standings table.

    Assembled cheaply from the DB (distance-to-finish, distance sailed) plus any
    warmed optimal/compare caches (optimal ETA, corrected time lost). Boats
    without a polar still appear with their distance/progress, so ``all_boats``
    can rank the entire fleet by distance-to-finish.
    """
    import math
    conn = _conn()
    try:
        fin = conn.execute("SELECT lat, lon FROM course_marks WHERE race_code=? ORDER BY seq DESC LIMIT 1",
                           (race,)).fetchone()
        idx = json.load(open(os.path.join(DATA, "fleet_index.json")))
        name_to_slug = {v["boat"]: k for k, v in idx.items()}
        q = "SELECT boat_id, name, model, status, division FROM boats WHERE race_code=?"
        params = [race]
        if division:
            q += " AND division=?"; params.append(division)
        if cls:
            q += " AND model=?"; params.append(cls)
        boats = conn.execute(q, params).fetchall()
        rows = []
        for b in boats:
            tr = dbmod.track(conn, race, b["boat_id"])
            if not tr:
                continue
            slug = name_to_slug.get(b["name"])
            cur = tr[-1]
            dtf = _gc_nm(cur["lat"], cur["lon"], fin["lat"], fin["lon"])
            sailed = sum(_gc_nm(tr[i]["lat"], tr[i]["lon"], tr[i+1]["lat"], tr[i+1]["lon"])
                         for i in range(len(tr)-1))
            info = idx.get(slug, {}) if slug else {}
            row = {"boat_id": b["boat_id"], "boat": b["name"], "model": b["model"],
                   "status": b["status"], "division": b["division"],
                   "slug": slug, "has_polar": slug is not None,
                   "approx": bool(info.get("approx")), "approx_class": info.get("approx_class"),
                   "dist_to_finish_nm": round(dtf, 1), "sailed_nm": round(sailed, 1),
                   "eta_hours": None, "corr_time_lost_h": None, "time_lost_h": None}
            if slug:
                opt = _read(key_optimal(race, slug, "gfs", "current"))
                if opt:
                    row["eta_hours"] = opt.get("eta_hours")
                cmp = _read(key_compare(race, slug, "era5"))
                if cmp:
                    row["corr_time_lost_h"] = cmp.get("corrected_time_lost_hours")
                    row["time_lost_h"] = cmp.get("time_lost_hours")
                    row["not_started"] = cmp.get("not_started", False)
            if row["has_polar"] or all_boats:
                rows.append(row)
        return rows
    finally:
        conn.close()


def _gc_nm(lat1, lon1, lat2, lon2):
    import math
    R = 3440.065
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1); dl = math.radians(lon2 - lon1)
    x = math.sin(dp/2)**2 + math.cos(p1)*math.cos(p2)*math.sin(dl/2)**2
    return 2 * R * math.asin(math.sqrt(x))


def _read(key):
    p = os.path.join(CACHE, key + ".json")
    return json.load(open(p)) if os.path.exists(p) else None


@app.get("/api/status")
def status():
    """Freshness info for the frontend: last data + last refresh."""
    sp = os.path.join(CACHE, "refresh_state.json")
    st = json.load(open(sp)) if os.path.exists(sp) else {}
    return {"race": RACE, **st}


# --- background fleet warmer -----------------------------------------------
# The whole fleet is kept warm by default so nothing waits for a selection: each
# pass ingests fresh positions, recomputes every boat's standings data, then warms
# the rolling optimal (wind + physics) for the fleet. Heavy work runs in a thread
# (serialized through the heavy semaphore) so request serving never blocks.
# Disable with PACCUP_POLL=0 (e.g. when a separate CronJob owns warming).
@app.on_event("startup")
async def _maybe_start_poller():
    if os.environ.get("PACCUP_POLL") == "0":
        return
    import asyncio
    interval = int(os.environ.get("PACCUP_POLL_INTERVAL", "900"))
    warm_rolling = os.environ.get("PACCUP_WARM_ROLLING", "1") != "0"
    from .refresh import refresh_once, warm_rolling_fleet

    async def _run(fn):
        return await asyncio.get_event_loop().run_in_executor(None, fn)

    # Position + standings refresh — fast, on its own cadence. MUST stay decoupled
    # from the multi-hour rolling grind below: when they shared one pass, "last data
    # received" went stale for hours, because positions could only advance as fast
    # as a whole-fleet rolling pass finished.
    async def refresh_loop():
        while True:
            try:
                await _run(refresh_once)
            except Exception as e:  # never let the warmer kill the app
                print(f"[warmer] refresh failed: {e}")
            await asyncio.sleep(interval)

    # Whole-fleet rolling optimal — the heavy grind. Runs independently so it never
    # blocks the position refresh above. A pass can take hours; that's fine now.
    async def rolling_loop():
        while True:
            try:
                n = await _run(warm_rolling_fleet)
                if n:
                    print(f"[warm] rolling fleet warmed {n} boat/modes")
            except Exception as e:
                print(f"[warmer] rolling failed: {e}")
            await asyncio.sleep(interval)

    asyncio.create_task(refresh_loop())
    if warm_rolling:
        asyncio.create_task(rolling_loop())
    print(f"[warmer] refresh every {interval}s; rolling grind "
          f"{'on' if warm_rolling else 'off'} (independent loops)")


# The map overlays (wind/temp/pressure + ocean current) are cheap and change slowly,
# but they're re-fetched from Open-Meteo on a cold hit (7-9s). They live on their own
# short cadence — decoupled from the multi-hour rolling grind — so toggling an overlay
# is always instant. They don't touch the heavy semaphore, so the rolling warmer never
# starves them. Cadence must stay under CACHE_TTL (1h) to keep them permanently warm.
@app.on_event("startup")
async def _maybe_start_overlay_warmer():
    if os.environ.get("PACCUP_POLL") == "0":
        return
    import asyncio
    interval = int(os.environ.get("PACCUP_OVERLAY_INTERVAL", "1200"))  # 20 min
    from .refresh import warm_overlays

    async def loop():
        while True:
            try:
                n = await asyncio.get_event_loop().run_in_executor(None, warm_overlays)
                if n:
                    print(f"[warmer] overlays warmed ({n}/2)")
            except Exception as e:
                print(f"[warmer] overlays {e}")
            await asyncio.sleep(interval)

    asyncio.create_task(loop())
    print(f"[warmer] overlay warm every {interval}s")


# --- static frontend (mounted last so /api wins) ---------------------------
if os.path.isdir(DIST):
    app.mount("/", StaticFiles(directory=DIST, html=True), name="frontend")
