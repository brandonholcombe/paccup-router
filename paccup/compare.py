"""Optimal-vs-actual comparison (Component 3 — the project's thesis).

For a fair "how far from perfect were they?" over the sailed-so-far window, we
hold three things equal between the two lines and let only the *route* differ:

* same origin  — the boat's position at its official start gun,
* same destination — the boat's latest fix,
* same weather — **ERA5 reanalysis** (what the wind actually did).

We then route the weather-optimal line between those points and report:

* extra distance sailed (actual track length − optimal length),
* time lost (actual elapsed − optimal elapsed to the same point),
* corrected-time impact (time lost × the boat's PacCup TOT factor),
* divergence over time (time-aligned separation of the two lines),
* a per-day breakdown of where the time went.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

from . import db as dbmod
from .router import plan_route, RouteTimeout

R_NM = 3440.065
_FLEET_INDEX = os.path.join(os.path.dirname(__file__), "..", "data", "fleet_index.json")


def _paccup_tcf(boat_slug: str) -> Optional[float]:
    """The authoritative PacCup TOT factor from the ORR cert, if we have it.

    Prefer this over YB's generic ``tcf`` fields — PacCup scores time-on-time
    with the spinnaker TCF captured on the certificate (e.g. 0.8855).
    """
    try:
        idx = json.load(open(_FLEET_INDEX))
        return idx.get(boat_slug, {}).get("pacific_cup_tcf_tot_spin")
    except Exception:
        return None


def hav_nm(a, b) -> float:
    p1, p2 = math.radians(a[0]), math.radians(b[0])
    dp = math.radians(b[0] - a[0]); dl = math.radians(b[1] - a[1])
    x = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * R_NM * math.asin(math.sqrt(x))


def _path_len(pts) -> float:
    return sum(hav_nm(pts[i], pts[i + 1]) for i in range(len(pts) - 1))


def _interp_at(track_ts, when_epoch: float):
    """Position (lat,lon) along a [(lat,lon,at)] polyline at a given epoch time."""
    if when_epoch <= track_ts[0][2]:
        return track_ts[0][0], track_ts[0][1]
    if when_epoch >= track_ts[-1][2]:
        return track_ts[-1][0], track_ts[-1][1]
    for i in range(len(track_ts) - 1):
        a, b = track_ts[i], track_ts[i + 1]
        if a[2] <= when_epoch <= b[2]:
            f = 0.0 if b[2] == a[2] else (when_epoch - a[2]) / (b[2] - a[2])
            return a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f
    return track_ts[-1][0], track_ts[-1][1]


@dataclass
class Comparison:
    boat: str
    mode: str
    window: Tuple[int, int]                 # (start, end) epoch
    actual_distance_nm: float
    optimal_distance_nm: float
    actual_hours: float
    optimal_hours: float
    tcf: Optional[float]
    actual_pts: List[Tuple[float, float, int]] = field(default_factory=list)
    optimal_pts: List[Tuple[float, float, int]] = field(default_factory=list)
    divergence: List[Tuple[int, float]] = field(default_factory=list)  # (elapsed_h, nm apart)
    per_day: List[dict] = field(default_factory=list)
    not_started: bool = False
    # ERA5 hindsight provenance (see weather.WeatherField.hindsight_horizon):
    # the optimal line past this epoch was routed on forecast backfill, not
    # settled reanalysis. forecast_frac is how much of the compared window that is.
    hindsight_horizon: Optional[int] = None
    forecast_frac: float = 0.0
    # "wind" = pure wind+polar optimal; "full" = optimal also folds in ocean
    # current + wave derating, so time-lost isolates crew/routing skill from
    # unavoidable ocean drag (the fair benchmark).
    physics: str = "wind"

    @property
    def extra_distance_nm(self) -> float:
        return self.actual_distance_nm - self.optimal_distance_nm

    @property
    def time_lost_hours(self) -> float:
        return self.actual_hours - self.optimal_hours

    @property
    def corrected_time_lost_hours(self) -> Optional[float]:
        return None if self.tcf is None else self.time_lost_hours * self.tcf

    @property
    def max_divergence_nm(self) -> float:
        return max((d for _, d in self.divergence), default=0.0)


def compare(db_path: str, race_code: str, boat_slug: str, boat_id: int,
            mode: str = "era5", step_hours: float = 3.0, grid_deg: float = 1.0,
            wx_cache: str = "data/wx_cache", field=None, marine=None,
            physics: str = "wind", min_increase=None, deadline_s=None) -> Comparison:
    conn = dbmod.connect(db_path)
    try:
        boat = conn.execute(
            "SELECT name, start, tcf2 FROM boats WHERE race_code=? AND boat_id=?",
            (race_code, boat_id)).fetchone()
        rows = dbmod.track(conn, race_code, boat_id)
    finally:
        conn.close()
    if not rows:
        raise ValueError("no actual track to compare against")

    track_ts = [(r["lat"], r["lon"], r["at"]) for r in rows]
    gun = boat["start"]
    # clamp the comparison window to the sailed track we actually have
    t_start = max(gun, track_ts[0][2])
    t_end = track_ts[-1][2]
    tcf = _paccup_tcf(boat_slug) or boat["tcf2"]

    # Pacific Cup starts are staggered by division, so a boat's gun can be in the
    # future relative to its latest fix — it's staged but hasn't started. There's
    # no elapsed race to compare yet.
    seg = [(la, lo, at) for (la, lo, at) in track_ts if t_start <= at <= t_end]
    if len(seg) < 2 or t_end <= t_start:
        return Comparison(boat=boat["name"], mode=mode, window=(int(t_start), int(t_end)),
                          actual_distance_nm=0.0, optimal_distance_nm=0.0,
                          actual_hours=0.0, optimal_hours=0.0, tcf=tcf, not_started=True,
                          physics=physics)

    start_pos = _interp_at(track_ts, t_start)
    end_pos = (track_ts[-1][0], track_ts[-1][1])

    # actual segment within [t_start, t_end]
    actual_seg = seg
    if actual_seg[0][2] > t_start:
        actual_seg.insert(0, (start_pos[0], start_pos[1], int(t_start)))

    # optimal route between the same endpoints under the same (reanalysis) weather
    start_dt = dt.datetime.fromtimestamp(t_start, dt.timezone.utc)
    physics_used = physics
    try:
        opt = plan_route(boat_slug, boat["name"], start_pos, start_dt, end_pos,
                         mode=mode, step_hours=step_hours, grid_deg=grid_deg,
                         wx_cache=wx_cache, field=field, marine=marine, physics=physics,
                         min_increase=min_increase, deadline_s=deadline_s)
    except RouteTimeout:
        # the physics frontier blew up for this boat (data-dependent). Fall back to
        # the wind optimal — fast and accurate, just a different benchmark — so we
        # still get a real corrected-time instead of stalling the fleet warm.
        if physics != "full":
            raise
        physics_used = "wind_fallback"
        # bound the fallback too: if even the wind route blows up, let RouteTimeout
        # propagate so the caller skips this boat this pass (retried next) rather
        # than grind unbounded.
        opt = plan_route(boat_slug, boat["name"], start_pos, start_dt, end_pos,
                         mode=mode, step_hours=step_hours, grid_deg=grid_deg,
                         wx_cache=wx_cache, field=field, marine=None, physics="wind",
                         min_increase=min_increase, deadline_s=deadline_s)
    opt_ts = [(p.lat, p.lon, p.at) for p in opt.points]

    actual_dist = _path_len([(la, lo) for la, lo, _ in actual_seg])
    opt_dist = _path_len([(la, lo) for la, lo, _ in opt_ts]) if len(opt_ts) > 1 else 0.0
    actual_hours = (actual_seg[-1][2] - actual_seg[0][2]) / 3600.0
    opt_hours = opt.hours

    # time-aligned divergence: where was each line at the same elapsed time?
    divergence = []
    if len(opt_ts) > 1:
        span = min(actual_seg[-1][2] - actual_seg[0][2], opt_ts[-1][2] - opt_ts[0][2])
        n = max(2, int(span // 3600))  # hourly-ish
        for k in range(n + 1):
            e = k * span / n
            ap = _interp_at(actual_seg, actual_seg[0][2] + e)
            op = _interp_at(opt_ts, opt_ts[0][2] + e)
            divergence.append((round(e / 3600, 1), round(hav_nm(ap, op), 1)))

    # per-day breakdown of the actual segment
    per_day = {}
    for i in range(len(actual_seg) - 1):
        day = dt.datetime.fromtimestamp(actual_seg[i][2], dt.timezone.utc).strftime("%Y-%m-%d")
        d = per_day.setdefault(day, {"day": day, "dist_nm": 0.0, "hours": 0.0})
        d["dist_nm"] += hav_nm(actual_seg[i][:2], actual_seg[i + 1][:2])
        d["hours"] += (actual_seg[i + 1][2] - actual_seg[i][2]) / 3600.0
    per_day = [ {**v, "dist_nm": round(v["dist_nm"], 1), "hours": round(v["hours"], 1),
                 "avg_kt": round(v["dist_nm"] / v["hours"], 2) if v["hours"] else 0}
                for v in per_day.values() ]

    return Comparison(
        boat=boat["name"], mode=mode, window=(int(t_start), int(t_end)),
        actual_distance_nm=round(actual_dist, 1), optimal_distance_nm=round(opt_dist, 1),
        actual_hours=round(actual_hours, 1), optimal_hours=round(opt_hours, 1),
        tcf=_paccup_tcf(boat_slug) or boat["tcf2"],
        actual_pts=[(round(la, 4), round(lo, 4), at) for la, lo, at in actual_seg],
        optimal_pts=[(round(la, 4), round(lo, 4), at) for la, lo, at in opt_ts],
        divergence=divergence, per_day=per_day,
        hindsight_horizon=opt.hindsight_horizon,
        forecast_frac=(round(sum(1 for _, _, at in opt_ts if at > opt.hindsight_horizon)
                             / len(opt_ts), 3) if opt.hindsight_horizon and opt_ts else 0.0),
        physics=physics_used,
    )
