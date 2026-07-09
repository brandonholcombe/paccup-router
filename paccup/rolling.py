"""Rolling optimal — the weather-optimal *remaining* route to the finish,
recomputed from the boat's actual position at each point along its track.

Scrubbing the timeline to time T shows the optimal line from where the boat
actually was at T onward to Hawaii; it recedes and reshapes as the boat
progresses. Because it looks *forward* to the finish (past "now"), it routes on
a **seamless GFS field** — recent analysis blended into a 16-day forecast — not
ERA5, which doesn't exist for the future.

The whole family of routes is back-computed server-side on ONE shared weather
field (a single fetch) and cached, so the client just picks the anchor whose
time is nearest-below the scrub cursor. That keeps scrubbing cheap enough for a
phone: no per-frame routing, only a lookup.
"""
from __future__ import annotations

import datetime as dt
import math
from typing import List, Optional

from . import db as dbmod
from .router import plan_route
from .weather import OpenMeteoSource, OpenMeteoMarineSource


def _anchor_fixes(track_rows, cadence_h: float) -> list:
    """Actual fixes spaced >= cadence_h apart, always including first and last.

    Anchors are *real* data points (not interpolated), so each route starts
    exactly where the boat was.
    """
    if not track_rows:
        return []
    picks = [track_rows[0]]
    for r in track_rows[1:]:
        if (r["at"] - picks[-1]["at"]) >= cadence_h * 3600:
            picks.append(r)
    if picks[-1]["at"] != track_rows[-1]["at"]:
        picks.append(track_rows[-1])
    return picks


def rolling_optimal(db_path: str, race_code: str, boat_slug: str, boat_id: int, *,
                    cadence_h: float = 6.0, step_hours: float = 6.0, grid_deg: float = 1.5,
                    wx_cache: str = "data/wx_cache", now: Optional[dt.datetime] = None,
                    physics: str = "wind", progress=None) -> dict:
    """Optimal-remaining-to-finish from each ~cadence_h anchor along the track."""
    conn = dbmod.connect(db_path)
    try:
        marks = conn.execute(
            "SELECT lat, lon FROM course_marks WHERE race_code=? ORDER BY seq", (race_code,)).fetchall()
        boat = conn.execute(
            "SELECT name, start FROM boats WHERE race_code=? AND boat_id=?", (race_code, boat_id)).fetchone()
        track = dbmod.track(conn, race_code, boat_id)
    finally:
        conn.close()

    name = boat["name"] if boat else None
    gun = boat["start"] if boat else None
    # Only anchor on fixes at/after the start gun — a boat staged before its
    # (staggered) start has no meaningful "optimal from here to the finish".
    if track and gun is not None:
        track = [r for r in track if r["at"] >= gun]
    if not track or not marks:
        return {"boat": name, "cadence_h": cadence_h, "anchors": [], "not_started": True}

    finish = (marks[-1]["lat"], marks[-1]["lon"])
    now = now or dt.datetime.now(dt.timezone.utc)

    # One seamless GFS corridor field for the whole race window + forecast
    # horizon: past_days reaches back to the start so every past anchor is in
    # grid, and forecast_days=16 reaches forward so routes make the finish.
    lats = [m["lat"] for m in marks]; lons = [m["lon"] for m in marks]
    lat0, lat1 = min(lats), max(lats); lon0, lon1 = min(lons), max(lons)
    pad = 5.0
    t0 = dt.datetime.fromtimestamp(track[0]["at"], dt.timezone.utc)
    past_days = max(1, math.ceil((now - t0).total_seconds() / 86400) + 1)
    src = OpenMeteoSource("gfs", cache_dir=wx_cache, past_days=past_days)
    field = src.load_field(lat0 - pad, lon0 - pad, lat1 + pad, lon1 + pad,
                           now, now + dt.timedelta(days=16), step_deg=grid_deg)
    # one shared marine field too, when routing with full physics
    marine = None
    if physics == "full":
        marine = OpenMeteoMarineSource(cache_dir=wx_cache, past_days=past_days).load_field(
            lat0 - pad, lon0 - pad, lat1 + pad, lon1 + pad,
            now, now + dt.timedelta(days=16), step_deg=grid_deg)

    fixes = _anchor_fixes(track, cadence_h)
    total = len(fixes)
    if progress:
        progress(0, total)
    anchors: List[dict] = []
    for k, fix in enumerate(fixes):
        start_pos = (fix["lat"], fix["lon"])
        start_dt = dt.datetime.fromtimestamp(fix["at"], dt.timezone.utc)
        # annotate=True so each anchor carries its own per-step metrics and
        # critical turning points — these ride the active line as you scrub.
        r = plan_route(boat_slug, name, start_pos, start_dt, finish,
                       mode="gfs", step_hours=step_hours, grid_deg=grid_deg,
                       wx_cache=wx_cache, field=field, marine=marine, physics=physics,
                       annotate=True)
        anchors.append({
            "at": int(fix["at"]),
            "eta_hours": round(r.hours, 1),
            "reached_finish": r.reached_finish,
            # [lon, lat, at] to match the frontend's track/trips convention
            "points": [[round(p.lon, 4), round(p.lat, 4), p.at] for p in r.points],
            "steps": r.steps,        # per-point COG/SOG/TWA/… for hover
            "critical": r.critical,  # indices into steps of high-leverage points
        })
        if progress:
            progress(k + 1, total)
    return {"boat": name, "cadence_h": cadence_h, "physics": physics, "anchors": anchors}
