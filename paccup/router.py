"""Optimal-route computation (Component 2).

Runs weatherrouting's isochrone router with a boat's ORR polar over a
:class:`~paccup.weather.WeatherField`, producing the weather-optimal route
between two points. Two framings matter for a *fair* comparison (README):

* ``mode="gfs"`` from the boat's **current** position -> the route a router
  would advise right now given the latest forecast ("sail the plan well?").
* ``mode="era5"`` from the boat's **start** over the elapsed window -> the
  hindsight-optimal line ("how far from perfect were they?").

Both share this code; only the :class:`WeatherSource` and endpoints differ.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
import time as _time
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

from weatherrouting import Routing, Polar, RoutingNoWindError, utils
from weatherrouting.routers.linearbestisorouter import LinearBestIsoRouter

try:
    from global_land_mask import globe as _landmask   # ~1 km land/sea mask
except Exception:
    _landmask = None

from . import critical
from . import db as dbmod
from .calibrate import surf_feature
from .weather import (OpenMeteoSource, OpenMeteoMarineSource, RouterGrib,  # noqa: F401
                      WeatherField, MarineField)

FLEET = os.path.join(os.path.dirname(__file__), "..", "data", "fleet")

# Head-sea penalty: fraction of polar speed lost per metre of wave height when
# sailing INTO the seas (slamming/pitching upwind). The FOLLOWING-sea *gain*
# (surfing/planing) is the data-calibrated term (see paccup/calibrate.py); it is
# ~0 until the big swells build. Floor so waves never stall a route.
WAVE_HEAD_K = 0.05
WAVE_FLOOR = 0.55
SURF_CAP = 0.6   # cap the surf boost so calibration noise can't run away


class CurrentWaveIsoRouter(LinearBestIsoRouter):
    """Isochrone router that folds ocean current (set/drift) and a *bidirectional*
    wave term into each step: waves slow the boat in head seas and speed it up
    (surf/plane) in following seas. Boat-over-ground = wave-adjusted polar speed
    through water + current. Reads ``get_current_at`` / ``get_wave_*_at`` and a
    ``_surf_k`` (per-class, from track calibration) off the :class:`RouterGrib`;
    with no marine field it reduces to wind-only.
    """

    def _speed_factor(self, stw, hs, period, twa, heading_deg, wave_from, surf_k):
        if not (hs > 0):                                  # no waves (or NaN) -> no effect
            return 1.0
        head = max(0.0, math.cos(abs(twa)))               # +1 head seas, 0 downwind
        penalty = WAVE_HEAD_K * hs * head                 # slamming, only upwind
        boost = 0.0
        # only evaluate the surf term when it's actually enabled and we have a wave
        # direction — otherwise 0 * NaN (null wave-dir cell) would poison the factor.
        if surf_k > 0 and wave_from is not None:
            sf = surf_feature(stw, hs, period, heading_deg, wave_from)
            if math.isfinite(sf):
                boost = min(SURF_CAP, surf_k * sf)
        f = 1.0 - penalty + boost
        return max(WAVE_FLOOR, f) if math.isfinite(f) else 1.0

    def calculate_isochrones(self, t, dt_, isocrone, nextwp):
        surf_k = getattr(self.grib, "_surf_k", 0.0)

        def point_f(p, tws, twa, dt_hours, brg):
            # Any non-finite input — a NaN wind/bearing cell, or a position leaked
            # from a prior no-data step — would crash the lat/lon offset math inside
            # routage_point_distance. Bail to no-progress so the router just doesn't
            # extend this heading; guarding here keeps a NaN from ever entering the
            # isochrone frontier (so `p` itself stays finite on later steps).
            if not all(math.isfinite(x) for x in (p[0], p[1], brg, tws, twa, dt_hours)):
                return ((p[0], p[1]), 0.0)
            # 1. boat speed through water from the polar (knots)
            stw = self.polar.get_speed(tws, math.copysign(twa, 1))
            # 2. bidirectional wave adjustment (head-sea penalty + calibrated surf gain)
            hs = self.grib.get_wave_at(t, p[0], p[1])
            period = self.grib.get_wave_period_at(t, p[0], p[1])
            wfrom = self.grib.get_wave_dir_at(t, p[0], p[1])
            stw *= self._speed_factor(stw, hs, period, twa, math.degrees(brg), wfrom, surf_k)
            if not (math.isfinite(stw) and stw > 0):
                return ((p[0], p[1]), 0.0)
            # 3. advance through the water along the heading (nm = stw * dt)
            water_pos = utils.routage_point_distance(p[0], p[1], stw * dt_hours, brg)
            # 4. add current set/drift over the same step (vector sum, 1st order)
            set_deg, drift_kn = self.grib.get_current_at(t, p[0], p[1])
            if math.isfinite(drift_kn) and drift_kn > 0 and math.isfinite(set_deg):
                water_pos = utils.routage_point_distance(
                    water_pos[0], water_pos[1], drift_kn * dt_hours, math.radians(set_deg))
            return (water_pos, stw)

        return self._calculate_isochrones(
            t, dt_, isocrone, nextwp, point_f, self.get_param_value("subdiv"))


@dataclass
class RoutePoint:
    lat: float
    lon: float
    at: int          # epoch seconds
    twd: float       # deg
    tws: float       # knots
    speed: float     # boat speed, knots


@dataclass
class OptimalRoute:
    boat: str
    mode: str
    start: Tuple[float, float]
    finish: Tuple[float, float]
    points: List[RoutePoint] = field(default_factory=list)
    reached_finish: bool = False
    not_started: bool = False                      # gun still in the future
    steps: list = field(default_factory=list)      # per-point sailing metrics
    critical: list = field(default_factory=list)   # indices of critical points
    # ERA5 hindsight provenance: epoch after which the route ran on forecast
    # backfill rather than genuine reanalysis (None for GFS / all-reanalysis).
    hindsight_horizon: Optional[int] = None
    forecast_frac: float = 0.0                     # fraction of route past the horizon

    @property
    def hours(self) -> float:
        if len(self.points) < 2:
            return 0.0
        return (self.points[-1].at - self.points[0].at) / 3600.0


def _polar_path(boat_slug: str) -> str:
    p = os.path.join(FLEET, boat_slug, "polar.pol")
    if not os.path.exists(p):
        raise FileNotFoundError(f"no polar for '{boat_slug}' at {p}")
    return p


def _course_endpoints(conn, race_code: str):
    marks = conn.execute(
        "SELECT lat, lon FROM course_marks WHERE race_code=? ORDER BY seq", (race_code,)
    ).fetchall()
    if not marks:
        raise ValueError(f"no course marks for {race_code}")
    return (marks[0]["lat"], marks[0]["lon"]), (marks[-1]["lat"], marks[-1]["lon"])


class RouteTimeout(Exception):
    """A route exceeded its wall-clock deadline — the isochrone frontier blew up
    (data-dependent on long routes). Callers catch this and fall back to a cheaper
    route (e.g. wind-only) rather than let one boat stall the whole fleet warm."""


def plan_route(boat_slug: str, boat_name: str,
               start_pos, start_dt: dt.datetime, dest,
               mode: str = "gfs", step_hours: float = 3.0, grid_deg: float = 1.0,
               wx_cache: str = "data/wx_cache",
               field_end: Optional[dt.datetime] = None,
               field: Optional[WeatherField] = None,
               marine: Optional[MarineField] = None,
               physics: str = "wind",
               min_increase: Optional[float] = None,
               deadline_s: Optional[float] = None,
               annotate: bool = True) -> OptimalRoute:
    """Route from ``start_pos`` at ``start_dt`` to ``dest`` under ``mode`` weather.

    The reusable core: the comparison layer calls this with the boat's actual
    endpoint; :func:`optimize` calls it with the course finish. Pass ``field`` to
    reuse one shared corridor field across many boats (the refresher does this,
    so a recompute makes one weather fetch instead of one per boat).

    ``physics="full"`` folds ocean current + wave derating into the route (needs a
    marine field — passed in for the shared-field case, built here otherwise);
    ``physics="wind"`` is the pure wind+polar optimal.
    """
    full = physics == "full"
    if field is not None:
        field_ = field
    else:
        # corridor bbox with margin around start+dest
        lat0, lat1 = sorted([start_pos[0], dest[0]]); lon0, lon1 = sorted([start_pos[1], dest[1]])
        pad = 5.0  # generous margin so the fanning isochrone frontier stays in-grid
        src = OpenMeteoSource(model=mode, cache_dir=wx_cache)
        if field_end is not None:
            win_start, win_end = start_dt, field_end
        elif mode == "gfs":
            win_start, win_end = start_dt, start_dt + dt.timedelta(days=16)
        else:
            win_start, win_end = start_dt, dt.datetime.now(dt.timezone.utc)
        field_ = src.load_field(lat0 - pad, lon0 - pad, lat1 + pad, lon1 + pad,
                                win_start, win_end, step_deg=grid_deg)
        if full and marine is None:
            now = dt.datetime.now(dt.timezone.utc)
            pd = max(0, math.ceil((now - start_dt).total_seconds() / 86400) + 1) if start_dt < now else None
            marine = OpenMeteoMarineSource(cache_dir=wx_cache, past_days=pd).load_field(
                lat0 - pad, lon0 - pad, lat1 + pad, lon1 + pad, win_start, win_end, step_deg=grid_deg)

    grib = RouterGrib(field_, marine if full else None)
    if full:
        # attach the per-class surf coefficient learned from the fleet's tracks
        try:
            from .calibrate import load_calibration, k_for_class
            info = json.load(open(os.path.join(FLEET, "..", "fleet_index.json"))).get(boat_slug, {})
            grib._surf_k = k_for_class(load_calibration(), info.get("approx_class") or info.get("class"))
        except Exception:
            grib._surf_k = 0.0
    polar = Polar(_polar_path(boat_slug))
    # track is [origin, destination]; with no start_position the router starts at
    # track[0] and heads for track[1]. (Passing start_position would make it route
    # toward track[0] — i.e. back to where it started.)
    track = [list(start_pos), list(dest)]
    router_cls = CurrentWaveIsoRouter if full else LinearBestIsoRouter
    pv, lv = _land_validity(start_pos, dest)
    routing = Routing(router_cls, polar, track, grib, start_dt,
                      point_validity=pv, line_validity=lv)
    # Prune the isochrone frontier more aggressively on long routes. The default
    # 10nm min-increase lets the frontier explode on multi-thousand-nm routes (some
    # boats took 10-20 min vs ~30s), which stalled the fleet warm. A coarser prune
    # bounds the frontier for a negligible change in the hours-scale time-lost.
    if min_increase is not None:
        try:
            routing.algorithm.set_param_value("min_increase", float(min_increase))
        except Exception:
            pass

    result = OptimalRoute(boat=boat_name, mode=mode, start=tuple(start_pos), finish=tuple(dest))
    steps = 0
    # Bound the step count to the loaded field's time span: a route can't usefully
    # sail past the weather we have, so once it would step beyond the field horizon
    # there's nothing left to optimise. This stops a non-converging route (one that
    # never reaches the destination) from grinding all the way to the 4000-step
    # backstop and stalling the whole fleet warm behind it.
    try:
        field_hours = (float(field_.times[-1]) - start_dt.timestamp()) / 3600.0
        max_steps = min(4000, max(20, int(field_hours / step_hours) + 10))
    except Exception:
        max_steps = 4000
    _deadline = (_time.monotonic() + deadline_s) if deadline_s else None
    try:
        while not routing.end and steps < max_steps:
            routing.step(step_hours)
            steps += 1
            # hard wall-clock bound: pruning cuts the frontier explosion but can't
            # guarantee it (it's data-dependent), so this stops a rare runaway route
            # from stalling the fleet warm. The caller retries with a cheaper route.
            if _deadline is not None and steps % 4 == 0 and _time.monotonic() > _deadline:
                raise RouteTimeout(f"{boat_name}: route exceeded {deadline_s:.0f}s")
    except RoutingNoWindError:
        # sailed past the loaded field's time/space horizon — keep best path so far
        pass
    except (AttributeError, IndexError):
        # weatherrouting crashes (lastlog.isochrones on None) when a route sails out
        # of the loaded field's scope mid-run — same meaning as hitting the horizon.
        # Keep whatever best path we have rather than let one boat kill the pass.
        pass

    try:
        path = routing.get_current_best_path()
    except Exception:
        path = []
    for p in path:
        row = p.to_list() if hasattr(p, "to_list") else p
        # IsoPoint.to_list() -> [lat, lon, prev_idx, time, twd(rad), tws(kt), speed(kt), brg, ...]
        lat, lon = row[0], row[1]
        at = row[3]
        at = int(at.timestamp()) if isinstance(at, dt.datetime) else int(at)
        twd = math.degrees(row[4]) % 360 if len(row) > 4 and row[4] is not None else 0.0
        tws = row[5] if len(row) > 5 and row[5] is not None else 0.0   # knots
        spd = row[6] if len(row) > 6 and row[6] is not None else 0.0   # knots
        result.points.append(RoutePoint(lat=lat, lon=lon, at=at, twd=twd,
                                         tws=tws, speed=spd))
    if result.points:
        result.reached_finish = _near(result.points[-1], dest)
        # label how much of this route rode on forecast backfill vs true ERA5
        result.hindsight_horizon = field_.hindsight_horizon()
        if result.hindsight_horizon is not None:
            past = sum(1 for p in result.points if p.at > result.hindsight_horizon)
            result.forecast_frac = round(past / len(result.points), 3)
        if annotate:
            try:
                ann = critical.annotate(result.points, field_, polar, dest)
                result.steps = ann["steps"]
                result.critical = ann["critical"]
            except Exception as e:  # annotation is best-effort, never fail the route
                print(f"[router] annotate failed: {e}")
    return result


def optimize(db_path: str, race_code: str, boat_slug: str, boat_id: int,
             mode: str = "gfs", origin: str = "current",
             step_hours: float = 3.0, grid_deg: float = 1.0,
             wx_cache: str = "data/wx_cache",
             field: Optional[WeatherField] = None) -> OptimalRoute:
    """Route a boat to the course finish, starting from its current fix or start gun."""
    conn = dbmod.connect(db_path)
    try:
        (sf_lat, sf_lon), (fin_lat, fin_lon) = _course_endpoints(conn, race_code)
        boat = conn.execute("SELECT name, start FROM boats WHERE race_code=? AND boat_id=?",
                            (race_code, boat_id)).fetchone()
        track_rows = dbmod.track(conn, race_code, boat_id)
    finally:
        conn.close()

    if origin == "current":
        if not track_rows:
            raise ValueError("no actual track yet; cannot route from current position")
        last = track_rows[-1]
        # A staggered-start boat whose latest fix predates its own gun hasn't
        # begun racing — an "optimal time to finish" for it is meaningless.
        if last["at"] < boat["start"]:
            return OptimalRoute(boat=boat["name"], mode=mode,
                                start=(sf_lat, sf_lon), finish=(fin_lat, fin_lon),
                                not_started=True)
        start_pos = (last["lat"], last["lon"])
        start_dt = dt.datetime.fromtimestamp(last["at"], dt.timezone.utc)
    else:  # from the boat's start gun
        start_pos = (sf_lat, sf_lon)
        start_dt = dt.datetime.fromtimestamp(boat["start"], dt.timezone.utc)

    return plan_route(boat_slug, boat["name"], start_pos, start_dt, (fin_lat, fin_lon),
                      mode=mode, step_hours=step_hours, grid_deg=grid_deg, wx_cache=wx_cache,
                      field=field)


def _near(pt: RoutePoint, finish, tol_nm: float = 15.0) -> bool:
    import math
    R = 3440.065
    dp = math.radians(finish[0] - pt.lat); dl = math.radians(finish[1] - pt.lon)
    x = math.sin(dp / 2) ** 2 + math.cos(math.radians(pt.lat)) * math.cos(
        math.radians(finish[0])) * math.sin(dl / 2) ** 2
    return 2 * R * math.asin(math.sqrt(x)) < tol_nm


def _gc_nm(a_lat, a_lon, b_lat, b_lon) -> float:
    R = 3440.065
    dp = math.radians(b_lat - a_lat); dl = math.radians(b_lon - a_lon)
    x = math.sin(dp / 2) ** 2 + math.cos(math.radians(a_lat)) * math.cos(math.radians(b_lat)) * math.sin(dl / 2) ** 2
    return 2 * R * math.asin(math.sqrt(x))


def _land_validity(start, dest, endpoint_tol_nm: float = 25.0):
    """Keep the isochrone off land. Returns ``(point_validity, line_validity)``
    for weatherrouting (True = water/OK). Points within ``endpoint_tol_nm`` of the
    start or finish are exempt so coastal/bay endpoints (SF, Kaneohe) aren't
    blocked. Degrades to no-op if the land mask isn't installed.
    """
    if _landmask is None:
        return None, None

    def _exempt(lat, lon):
        return (_gc_nm(lat, lon, dest[0], dest[1]) < endpoint_tol_nm
                or _gc_nm(lat, lon, start[0], start[1]) < endpoint_tol_nm)

    def _water(lat, lon):
        try:
            return not _landmask.is_land(lat, lon)
        except Exception:
            return True

    def point_validity(lat, lon):
        return _exempt(lat, lon) or _water(lat, lon)

    def line_validity(lat1, lon1, lat2, lon2):
        for f in (0.33, 0.66):                       # cheap mid-segment land check
            la = lat1 + (lat2 - lat1) * f; lo = lon1 + (lon2 - lon1) * f
            if not _exempt(la, lo) and not _water(la, lo):
                return False
        return True

    return point_validity, line_validity
