"""Weather fields — the shared dependency of the router and the globe overlays.

The whole app talks to weather through one abstraction, :class:`WeatherField`: a
gridded ``(lat, lon, time)`` cube of wind (u/v), temperature and pressure that
you sample by interpolation. Two consumers read the *same* object:

* the router, via :class:`RouterGrib`, which adapts it to weatherrouting's
  ``Grib.get_wind_at(t, lat, lon) -> (twd_deg, tws_ms)`` contract;
* the frontend globe, via :meth:`WeatherField.to_overlay`, which exports the
  grid as JSON layers (wind particles, temperature, pressure/fronts).

Fields come from a pluggable :class:`WeatherSource`. The first backend,
:class:`OpenMeteoSource`, needs no API key and serves both **GFS forecast** and
**ERA5 reanalysis** — the two "which wind did we route on?" modes the README
insists on keeping distinct. A direct-GRIB backend (Copernicus CDS / NOAA) can
implement the same interface later for higher fidelity without touching callers.

Weather etiquette mirrors the YB client: fetch a whole corridor once, cache it
on disk, and interpolate locally rather than hammering the API per route point.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
import time
import urllib.parse
import urllib.request
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import List, Optional, Tuple

import numpy as np

MS_PER_KT = 0.514444


def _api_key():
    """Open-Meteo paid API key, if configured (env OPENMETEO_API_KEY)."""
    return os.environ.get("OPENMETEO_API_KEY")


def _customer(url: str) -> str:
    """Paid customers hit customer-*.open-meteo.com; free tier hits the public host.

    api.open-meteo.com -> customer-api.open-meteo.com,
    archive-api...      -> customer-archive-api...,
    marine-api...       -> customer-marine-api...  (all just gain a 'customer-' prefix).
    """
    return url.replace("https://", "https://customer-", 1) if _api_key() else url


# ---------------------------------------------------------------------------
# The field
# ---------------------------------------------------------------------------
@dataclass
class WeatherField:
    """A gridded weather cube. Angles are meteorological (direction FROM)."""

    lats: np.ndarray          # ascending, shape (nlat,)
    lons: np.ndarray          # ascending, shape (nlon,)
    times: np.ndarray         # epoch seconds, ascending, shape (ntime,)
    u10: np.ndarray           # eastward wind, m/s, shape (ntime, nlat, nlon)
    v10: np.ndarray           # northward wind, m/s
    t2m: np.ndarray           # 2 m temperature, deg C
    mslp: np.ndarray          # mean sea-level / surface pressure, hPa
    model: str                # "gfs" or "era5"
    # Per-timestep provenance for blended ERA5 fields: 0 = genuine reanalysis,
    # 1 = forecast backfill (the last ~5 days, which reanalysis hasn't settled).
    # None for single-source fields (plain GFS). See :meth:`hindsight_horizon`.
    src_time: Optional[np.ndarray] = None

    # -- sampling ---------------------------------------------------------
    def _bilinear_time(self, arr, when: dt.datetime, lat: float, lon: float) -> Optional[float]:
        t = when.timestamp()
        if t < self.times[0] or t > self.times[-1]:
            return None  # past the forecast/reanalysis horizon — a real limit
        # Clamp to the spatial edge rather than failing: the isochrone frontier
        # naturally fans beyond the routed corridor, and a single out-of-grid
        # probe would otherwise abort the whole route. Those edge branches don't
        # win anyway. The corridor bbox is padded so this only bites at the fringe.
        lat = min(max(lat, self.lats[0]), self.lats[-1])
        lon = min(max(lon, self.lons[0]), self.lons[-1])
        ti = np.searchsorted(self.times, t)
        if ti == 0:
            k0 = k1 = 0; ft = 0.0
        else:
            k0, k1 = ti - 1, min(ti, len(self.times) - 1)
            span = self.times[k1] - self.times[k0]
            ft = 0.0 if span == 0 else (t - self.times[k0]) / span

        def space(kt):
            j = min(np.searchsorted(self.lats, lat), len(self.lats) - 1); j0 = max(j - 1, 0)
            i = min(np.searchsorted(self.lons, lon), len(self.lons) - 1); i0 = max(i - 1, 0)
            fy = 0.0 if self.lats[j] == self.lats[j0] else (lat - self.lats[j0]) / (self.lats[j] - self.lats[j0])
            fx = 0.0 if self.lons[i] == self.lons[i0] else (lon - self.lons[i0]) / (self.lons[i] - self.lons[i0])
            a = arr[kt, j0, i0]; b = arr[kt, j0, i]; c = arr[kt, j, i0]; d = arr[kt, j, i]
            return (a * (1 - fx) + b * fx) * (1 - fy) + (c * (1 - fx) + d * fx) * fy

        return space(k0) * (1 - ft) + space(k1) * ft

    def wind(self, lat: float, lon: float, when: dt.datetime) -> Optional[Tuple[float, float]]:
        """Return (TWD deg, TWS knots) or None if outside the field."""
        u = self._bilinear_time(self.u10, when, lat, lon)
        v = self._bilinear_time(self.v10, when, lat, lon)
        if u is None or v is None:
            return None
        tws = math.hypot(u, v) / MS_PER_KT
        # meteorological direction the wind blows FROM
        twd = (math.degrees(math.atan2(-u, -v))) % 360
        return twd, tws

    def scalar(self, arr_name: str, lat: float, lon: float, when: dt.datetime) -> Optional[float]:
        return self._bilinear_time(getattr(self, arr_name), when, lat, lon)

    # -- provenance -------------------------------------------------------
    def hindsight_horizon(self) -> Optional[int]:
        """Epoch of the last genuine-reanalysis timestep in a blended ERA5 field.

        Everything at/before this time is true ERA5 (what the wind *actually*
        did); anything after is forecast backfill. ``None`` when the field isn't
        a provenance-tagged blend (e.g. plain GFS, or an all-reanalysis window).
        """
        if self.src_time is None:
            return None
        genuine = np.where(self.src_time == 0)[0]
        if len(genuine) == 0:
            # nothing has settled into reanalysis yet — the whole field is
            # forecast, so the horizon sits just before its first hour.
            return int(self.times[0]) - 1
        return int(self.times[genuine[-1]])

    def is_forecast_at(self, when: dt.datetime) -> bool:
        """True if the field's value at ``when`` comes from forecast backfill."""
        h = self.hindsight_horizon()
        return h is not None and when.timestamp() > h

    # -- persistence ------------------------------------------------------
    def save(self, path: str) -> None:
        # npz can't hold None; store an empty array as the "no provenance" sentinel.
        st = self.src_time if self.src_time is not None else np.empty(0, dtype=np.uint8)
        np.savez_compressed(path, lats=self.lats, lons=self.lons, times=self.times,
                            u10=self.u10, v10=self.v10, t2m=self.t2m, mslp=self.mslp,
                            model=np.array(self.model), src_time=st)

    @classmethod
    def load(cls, path: str) -> "WeatherField":
        z = np.load(path, allow_pickle=False)
        st = z["src_time"] if "src_time" in z.files else None
        if st is not None and st.size == 0:
            st = None
        return cls(z["lats"], z["lons"], z["times"], z["u10"], z["v10"],
                   z["t2m"], z["mslp"], str(z["model"]), src_time=st)

    # -- frontend export --------------------------------------------------
    def to_overlay(self, path: str, time_index: int = 0) -> dict:
        """Export one time slice as JSON layers for the globe frontend.

        Wind is emitted as a u/v grid (the input a particle-advection layer
        wants); temperature and pressure as scalar grids for raster/contours.
        """
        k = int(time_index)
        horizon = self.hindsight_horizon()
        layer = {
            "model": self.model,
            "time": int(self.times[k]),
            "hindsight_horizon": horizon,
            "provenance": ("forecast" if horizon is not None and self.times[k] > horizon
                           else self.model),
            "bbox": [float(self.lats[0]), float(self.lons[0]),
                     float(self.lats[-1]), float(self.lons[-1])],
            "shape": [int(len(self.lats)), int(len(self.lons))],
            "wind_u": [round(float(x), 2) for x in self.u10[k].ravel()],
            "wind_v": [round(float(x), 2) for x in self.v10[k].ravel()],
            "temp_c": [round(float(x), 1) for x in self.t2m[k].ravel()],
            "mslp_hpa": [round(float(x), 1) for x in self.mslp[k].ravel()],
        }
        with open(path, "w") as f:
            json.dump(layer, f, separators=(",", ":"))
        return layer


# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------
class WeatherSource(ABC):
    @abstractmethod
    def load_field(self, lat0: float, lon0: float, lat1: float, lon1: float,
                   start: dt.datetime, end: dt.datetime, step_deg: float) -> WeatherField:
        ...


class OpenMeteoSource(WeatherSource):
    """Open-Meteo backend. ``model='gfs'`` -> forecast; ``model='era5'`` -> reanalysis.

    Fetches a whole corridor grid in batched multi-location requests and caches
    the assembled field on disk (keyed by bbox/window/model), so a route
    computation hits the network at most once.
    """

    FORECAST = "https://api.open-meteo.com/v1/gfs"
    ARCHIVE = "https://archive-api.open-meteo.com/v1/archive"
    HOURLY = "wind_speed_10m,wind_direction_10m,temperature_2m,pressure_msl"
    VARS = ("wind_speed_10m", "wind_direction_10m", "temperature_2m", "pressure_msl")
    # ERA5 reanalysis lags real time by ~5 days; for that trailing window the
    # archive API's default best_match silently substitutes forecast data. We
    # instead ask for both models explicitly and blend: genuine ERA5 where it
    # exists, ECMWF IFS forecast to fill (labeled via src_time), so "hindsight"
    # stays honest rather than being contaminated with unlabeled forecast.
    ERA5_FILL = "ecmwf_ifs025"
    BATCH = 100  # locations per request
    UA = "paccup-router/0.1 (personal race analysis)"
    SCHEMA = 2   # bump to invalidate on-disk fields when the fetch changes

    def __init__(self, model: str = "era5", cache_dir: str = "data/wx_cache",
                 past_days: Optional[int] = None):
        assert model in ("gfs", "era5")
        self.model = model
        self.cache_dir = cache_dir
        # GFS-only: pull this many days of recent history alongside the 16-day
        # forecast, giving a seamless [now-past_days, now+16d] field. The rolling
        # optimal routes to the finish on it from every past anchor.
        self.past_days = past_days
        os.makedirs(cache_dir, exist_ok=True)

    def _key(self, lat0, lon0, lat1, lon1, start, end, step) -> str:
        # 'era5b' marks the provenance-blended schema so pre-fix (silently
        # forecast-contaminated) era5_* caches are never reused.
        tag = "era5b" if self.model == "era5" else self.model
        pd = f"p{self.past_days}" if self.past_days else ""
        s = f"{tag}v{self.SCHEMA}{pd}_{lat0}_{lon0}_{lat1}_{lon1}_{start:%Y%m%d%H}_{end:%Y%m%d%H}_{step}"
        return os.path.join(self.cache_dir, s.replace(".", "p").replace("-", "m") + ".npz")

    def _blend_series(self, h: dict, var: str, nt: int):
        """One variable as (values[nt] with NaN gaps, fill_mask[nt]).

        For ERA5 the response carries ``<var>_era5`` and ``<var>_<fill>``; prefer
        reanalysis, fall back to forecast where it's null. For GFS it's a single
        plain series with no fill.
        """
        def arr(vals):
            if vals is None:
                return np.full(nt, np.nan)
            a = np.array([np.nan if v is None else v for v in vals], dtype=float)
            return a if a.shape[0] == nt else np.full(nt, np.nan)

        if self.model == "era5":
            e = arr(h.get(f"{var}_era5"))
            f = arr(h.get(f"{var}_{self.ERA5_FILL}"))
            fill = np.isnan(e)
            return np.where(fill, f, e), fill
        return arr(h.get(var)), np.zeros(nt, dtype=bool)

    def _get(self, url: str) -> dict:
        req = urllib.request.Request(url, headers={"User-Agent": self.UA})
        for attempt in range(4):
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    return json.loads(r.read())
            except Exception:
                if attempt == 3:
                    raise
                time.sleep(2 * (attempt + 1))  # gentle backoff on rate limit
        raise RuntimeError("unreachable")

    def load_field(self, lat0, lon0, lat1, lon1, start, end, step_deg=1.0) -> WeatherField:
        cache = self._key(lat0, lon0, lat1, lon1, start, end, step_deg)
        if os.path.exists(cache):
            return WeatherField.load(cache)

        lats = np.arange(math.floor(lat0), math.ceil(lat1) + 1e-9, step_deg)
        lons = np.arange(math.floor(lon0), math.ceil(lon1) + 1e-9, step_deg)
        grid = [(la, lo) for la in lats for lo in lons]

        base = _customer(self.FORECAST if self.model == "gfs" else self.ARCHIVE)
        common = {"hourly": self.HOURLY, "wind_speed_unit": "ms", "timeformat": "unixtime"}
        if _api_key():
            common["apikey"] = _api_key()
        if self.model == "gfs":
            common["forecast_days"] = "16"
            if self.past_days:
                common["past_days"] = str(min(int(self.past_days), 92))  # API cap
        else:
            common["start_date"] = f"{start:%Y-%m-%d}"
            common["end_date"] = f"{end:%Y-%m-%d}"
            # ask for reanalysis AND forecast on the same time grid so we can
            # blend per-hour and keep exact provenance (see _blend_series).
            common["models"] = f"era5,{self.ERA5_FILL}"

        # accumulate per-point hourly series keyed by (lat,lon)
        times_ref = None
        series = {}  # (la,lo) -> dict of arrays
        for b in range(0, len(grid), self.BATCH):
            chunk = grid[b:b + self.BATCH]
            q = dict(common)
            q["latitude"] = ",".join(f"{la:.4f}" for la, _ in chunk)
            q["longitude"] = ",".join(f"{lo:.4f}" for _, lo in chunk)
            data = self._get(base + "?" + urllib.parse.urlencode(q))
            # multi-location returns a list; single returns a dict
            if isinstance(data, dict):
                data = [data]
            for (la, lo), d in zip(chunk, data):
                h = d["hourly"]
                if times_ref is None:
                    times_ref = np.array(h["time"], dtype=np.int64)
                series[(round(la, 4), round(lo, 4))] = h

        nt, ny, nx = len(times_ref), len(lats), len(lons)
        u = np.full((nt, ny, nx), np.nan); v = np.full((nt, ny, nx), np.nan)
        tmp = np.full((nt, ny, nx), np.nan); pr = np.full((nt, ny, nx), np.nan)
        fill_count = np.zeros(nt); ncells = 0
        for j, la in enumerate(lats):
            for i, lo in enumerate(lons):
                h = series.get((round(float(la), 4), round(float(lo), 4)))
                if h is None:
                    continue
                spd, fill = self._blend_series(h, "wind_speed_10m", nt)   # m/s
                drc = np.radians(self._blend_series(h, "wind_direction_10m", nt)[0])
                # direction is FROM; components of the vector the wind blows TO
                u[:, j, i] = -spd * np.sin(drc)
                v[:, j, i] = -spd * np.cos(drc)
                tmp[:, j, i] = self._blend_series(h, "temperature_2m", nt)[0]
                pr[:, j, i] = self._blend_series(h, "pressure_msl", nt)[0]
                fill_count += fill.astype(float); ncells += 1

        # per-timestep provenance: ERA5 latency is temporal, so a given hour is
        # either genuine reanalysis everywhere or backfilled everywhere. Mark an
        # hour as forecast when the (rare) tie breaks toward fill.
        src_time = None
        if self.model == "era5" and ncells:
            src_time = (fill_count > ncells / 2.0).astype(np.uint8)

        field = WeatherField(lats=lats, lons=lons, times=times_ref.astype(float),
                             u10=u, v10=v, t2m=tmp, mslp=pr, model=self.model,
                             src_time=src_time)
        field.save(cache)
        return field


@dataclass
class MarineField:
    """A gridded (lat,lon,time) marine cube: ocean current + significant wave
    height, sampled for the physics-aware router (current set/drift + wave derate).
    """

    lats: np.ndarray
    lons: np.ndarray
    times: np.ndarray       # epoch seconds, ascending
    cu: np.ndarray          # current eastward, m/s, (ntime, nlat, nlon)
    cv: np.ndarray          # current northward, m/s
    hs: np.ndarray          # significant wave height, m
    wp: Optional[np.ndarray] = None   # wave period, s
    wd: Optional[np.ndarray] = None   # wave direction (deg the waves come FROM)

    def _sample(self, arr, when: dt.datetime, lat: float, lon: float) -> Optional[float]:
        t = when.timestamp()
        if t < self.times[0] or t > self.times[-1]:
            return None
        lat = min(max(lat, self.lats[0]), self.lats[-1])
        lon = min(max(lon, self.lons[0]), self.lons[-1])
        ti = np.searchsorted(self.times, t)
        if ti == 0:
            k0 = k1 = 0; ft = 0.0
        else:
            k0, k1 = ti - 1, min(ti, len(self.times) - 1)
            span = self.times[k1] - self.times[k0]
            ft = 0.0 if span == 0 else (t - self.times[k0]) / span

        def space(kt):
            j = min(np.searchsorted(self.lats, lat), len(self.lats) - 1); j0 = max(j - 1, 0)
            i = min(np.searchsorted(self.lons, lon), len(self.lons) - 1); i0 = max(i - 1, 0)
            fy = 0.0 if self.lats[j] == self.lats[j0] else (lat - self.lats[j0]) / (self.lats[j] - self.lats[j0])
            fx = 0.0 if self.lons[i] == self.lons[i0] else (lon - self.lons[i0]) / (self.lons[i] - self.lons[i0])
            a = arr[kt, j0, i0]; b = arr[kt, j0, i]; c = arr[kt, j, i0]; d = arr[kt, j, i]
            v = (a * (1 - fx) + b * fx) * (1 - fy) + (c * (1 - fx) + d * fx) * fy
            return v

        v = space(k0) * (1 - ft) + space(k1) * ft
        return None if (v != v) else float(v)  # NaN -> None

    def current_at(self, lat: float, lon: float, when: dt.datetime) -> Tuple[float, float]:
        """(set_deg, drift_kn): bearing the current flows TOWARD, and speed in knots."""
        u = self._sample(self.cu, when, lat, lon)
        v = self._sample(self.cv, when, lat, lon)
        if u is None or v is None:
            return (0.0, 0.0)
        drift_kn = math.hypot(u, v) / MS_PER_KT
        set_deg = math.degrees(math.atan2(u, v)) % 360
        return (set_deg, drift_kn)

    def wave_at(self, lat: float, lon: float, when: dt.datetime) -> float:
        """Significant wave height (m) at the point; 0 if outside the field."""
        h = self._sample(self.hs, when, lat, lon)
        return 0.0 if h is None or h < 0 else float(h)

    def wave_period_at(self, lat: float, lon: float, when: dt.datetime) -> float:
        """Wave period (s); a plausible default if unavailable (surf steepness needs it)."""
        if self.wp is None:
            return 8.0
        t = self._sample(self.wp, when, lat, lon)
        return 8.0 if t is None or t <= 0 else float(t)

    def wave_dir_at(self, lat: float, lon: float, when: dt.datetime) -> Optional[float]:
        """Direction (deg) the waves come FROM; None if unavailable."""
        if self.wd is None:
            return None
        return self._sample(self.wd, when, lat, lon)

    def save(self, path: str) -> None:
        d = dict(lats=self.lats, lons=self.lons, times=self.times,
                 cu=self.cu, cv=self.cv, hs=self.hs)
        if self.wp is not None:
            d["wp"] = self.wp
        if self.wd is not None:
            d["wd"] = self.wd
        np.savez_compressed(path, **d)

    @classmethod
    def load(cls, path: str) -> "MarineField":
        z = np.load(path, allow_pickle=False)
        return cls(z["lats"], z["lons"], z["times"], z["cu"], z["cv"], z["hs"],
                   wp=z["wp"] if "wp" in z.files else None,
                   wd=z["wd"] if "wd" in z.files else None)


class OpenMeteoMarineSource:
    """Ocean current + sea-surface-temperature grid from the Open-Meteo Marine API.

    Same batched, disk-cached pattern as :class:`OpenMeteoSource`. Currents are
    returned as u/v (m/s) so the frontend can draw them like wind; SST in deg C.
    ``slice`` serves a single time for overlays; ``load_field`` builds the
    time-evolving :class:`MarineField` the router samples.
    """

    MARINE = "https://marine-api.open-meteo.com/v1/marine"
    HOURLY = ("ocean_current_velocity,ocean_current_direction,sea_surface_temperature,"
              "wave_height,wave_direction,wave_period")
    FIELD_HOURLY = "ocean_current_velocity,ocean_current_direction,wave_height,wave_period,wave_direction"
    BATCH = 100
    UA = OpenMeteoSource.UA
    SCHEMA = 2   # 2: added wave period + direction to the field

    def __init__(self, cache_dir: str = "data/wx_cache", past_days: Optional[int] = None):
        self.cache_dir = cache_dir
        self.past_days = past_days
        os.makedirs(cache_dir, exist_ok=True)

    def load_field(self, lat0, lon0, lat1, lon1, start, end, step_deg=1.5,
                   forecast_days: int = 16) -> MarineField:
        """Time-evolving current + wave-height cube over the corridor/window.

        Matches the seamless GFS field the rolling router uses: ``past_days`` of
        recent marine history plus ``forecast_days`` ahead, so every anchor's
        route can sample current/waves from its start time to the finish.
        """
        pd = f"p{self.past_days}" if self.past_days else ""
        key = f"marfield_v{self.SCHEMA}{pd}_{lat0}_{lon0}_{lat1}_{lon1}_{start:%Y%m%d%H}_{end:%Y%m%d%H}_{step_deg}"
        cache = os.path.join(self.cache_dir, key.replace(".", "p").replace("-", "m") + ".npz")
        if os.path.exists(cache):
            return MarineField.load(cache)

        lats = np.arange(math.floor(lat0), math.ceil(lat1) + 1e-9, step_deg)
        lons = np.arange(math.floor(lon0), math.ceil(lon1) + 1e-9, step_deg)
        grid = [(la, lo) for la in lats for lo in lons]
        common = {"hourly": self.FIELD_HOURLY, "timeformat": "unixtime",
                  "forecast_days": str(forecast_days)}
        if self.past_days:
            common["past_days"] = str(min(int(self.past_days), 92))
        if _api_key():
            common["apikey"] = _api_key()

        times_ref = None
        series = {}
        for b in range(0, len(grid), self.BATCH):
            chunk = grid[b:b + self.BATCH]
            q = dict(common)
            q["latitude"] = ",".join(f"{la:.4f}" for la, _ in chunk)
            q["longitude"] = ",".join(f"{lo:.4f}" for _, lo in chunk)
            url = _customer(self.MARINE) + "?" + urllib.parse.urlencode(q)
            req = urllib.request.Request(url, headers={"User-Agent": self.UA})
            for attempt in range(4):
                try:
                    with urllib.request.urlopen(req, timeout=60) as r:
                        data = json.loads(r.read())
                    break
                except Exception:
                    if attempt == 3:
                        raise
                    time.sleep(2 * (attempt + 1))
            if isinstance(data, dict):
                data = [data]
            for (la, lo), d in zip(chunk, data):
                h = d.get("hourly", {})
                if times_ref is None and h.get("time"):
                    times_ref = np.array(h["time"], dtype=np.int64)
                series[(round(la, 4), round(lo, 4))] = h

        nt, ny, nx = len(times_ref), len(lats), len(lons)
        cu = np.full((nt, ny, nx), np.nan); cv = np.full((nt, ny, nx), np.nan)
        hs = np.full((nt, ny, nx), np.nan); wp = np.full((nt, ny, nx), np.nan)
        wd = np.full((nt, ny, nx), np.nan)
        _col = lambda h, k: np.array([np.nan if x is None else x for x in (h.get(k) or [])], dtype=float)
        for j, la in enumerate(lats):
            for i, lo in enumerate(lons):
                h = series.get((round(float(la), 4), round(float(lo), 4)))
                if not h:
                    continue
                vel = _col(h, "ocean_current_velocity"); drc = _col(h, "ocean_current_direction")
                if vel.shape[0] == nt and drc.shape[0] == nt:
                    rad = np.radians(drc)  # direction current flows TOWARD
                    cu[:, j, i] = vel * np.sin(rad)
                    cv[:, j, i] = vel * np.cos(rad)
                for arr, key in ((hs, "wave_height"), (wp, "wave_period"), (wd, "wave_direction")):
                    col = _col(h, key)
                    if col.shape[0] == nt:
                        arr[:, j, i] = col

        field = MarineField(lats=lats, lons=lons, times=times_ref.astype(float),
                            cu=cu, cv=cv, hs=hs, wp=wp, wd=wd)
        field.save(cache)
        return field

    def slice(self, lat0, lon0, lat1, lon1, when: dt.datetime, step_deg=1.5) -> dict:
        """One time-slice of currents + SST over the box (cached by box/hour)."""
        key = f"marine_{lat0}_{lon0}_{lat1}_{lon1}_{when:%Y%m%d%H}_{step_deg}"
        cache = os.path.join(self.cache_dir, key.replace(".", "p").replace("-", "m") + ".json")
        if os.path.exists(cache):
            return json.load(open(cache))

        lats = list(np.arange(math.floor(lat0), math.ceil(lat1) + 1e-9, step_deg))
        lons = list(np.arange(math.floor(lon0), math.ceil(lon1) + 1e-9, step_deg))
        grid = [(la, lo) for la in lats for lo in lons]
        ny, nx = len(lats), len(lons)
        cu = np.full((ny, nx), np.nan); cv = np.full((ny, nx), np.nan); sst = np.full((ny, nx), np.nan)
        wh = np.full((ny, nx), np.nan); wd = np.full((ny, nx), np.nan); wp = np.full((ny, nx), np.nan)
        # pick the hour index nearest `when`
        for b in range(0, len(grid), self.BATCH):
            chunk = grid[b:b + self.BATCH]
            q = {"hourly": self.HOURLY, "timeformat": "unixtime",
                 "latitude": ",".join(f"{la:.4f}" for la, _ in chunk),
                 "longitude": ",".join(f"{lo:.4f}" for _, lo in chunk)}
            if _api_key():
                q["apikey"] = _api_key()
            url = _customer(self.MARINE) + "?" + urllib.parse.urlencode(q)
            req = urllib.request.Request(url, headers={"User-Agent": self.UA})
            with urllib.request.urlopen(req, timeout=60) as r:
                data = json.loads(r.read())
            if isinstance(data, dict):
                data = [data]
            for (la, lo), d in zip(chunk, data):
                h = d.get("hourly", {})
                times = h.get("time", [])
                if not times:
                    continue
                k = int(np.argmin(np.abs(np.array(times) - when.timestamp())))
                j = lats.index(la); i = lons.index(lo)
                vel = (h.get("ocean_current_velocity") or [None])[k]
                dr = (h.get("ocean_current_direction") or [None])[k]
                stv = (h.get("sea_surface_temperature") or [None])[k]
                if vel is not None and dr is not None:
                    rad = math.radians(dr)  # direction current flows TOWARD
                    cu[j, i] = vel * math.sin(rad); cv[j, i] = vel * math.cos(rad)
                if stv is not None:
                    sst[j, i] = stv
                hv = (h.get("wave_height") or [None])[k]
                hd = (h.get("wave_direction") or [None])[k]
                hp = (h.get("wave_period") or [None])[k]
                if hv is not None:
                    wh[j, i] = hv
                if hd is not None:
                    wd[j, i] = hd
                if hp is not None:
                    wp[j, i] = hp
        _r = lambda a, n: [None if np.isnan(x) else round(float(x), n) for x in a.ravel()]
        out = {"lat0": float(lats[0]), "lat1": float(lats[-1]),
               "lon0": float(lons[0]), "lon1": float(lons[-1]), "ny": ny, "nx": nx,
               "wh": _r(wh, 1), "wd": _r(wd, 0), "wp": _r(wp, 1),
               "time": int(when.timestamp()),
               "u": [None if np.isnan(x) else round(float(x), 3) for x in cu.ravel()],
               "v": [None if np.isnan(x) else round(float(x), 3) for x in cv.ravel()],
               "sst": [None if np.isnan(x) else round(float(x), 1) for x in sst.ravel()]}
        with open(cache, "w") as f:
            json.dump(out, f)
        return out


# ---------------------------------------------------------------------------
# Router adapter
# ---------------------------------------------------------------------------
try:
    from weatherrouting import Grib as _Grib
except Exception:  # keep the module importable without the router installed
    _Grib = object


class RouterGrib(_Grib):
    """Adapt a :class:`WeatherField` to weatherrouting's Grib contract.

    Optionally carries a :class:`MarineField`; the physics-aware router reads
    ``get_current_at`` / ``get_wave_at`` off it. With no marine field both return
    the identity (no current, no waves) so wind-only routing is unchanged.
    """

    def __init__(self, field: WeatherField, marine: Optional["MarineField"] = None):
        self.field = field
        self.marine = marine

    def get_current_at(self, t, lat, lon):
        """(set_deg, drift_kn) — bearing the current flows toward, speed in knots."""
        return self.marine.current_at(lat, lon, t) if self.marine else (0.0, 0.0)

    def get_wave_at(self, t, lat, lon):
        """Significant wave height (m) at the point; 0 with no marine field."""
        return self.marine.wave_at(lat, lon, t) if self.marine else 0.0

    def get_wave_period_at(self, t, lat, lon):
        return self.marine.wave_period_at(lat, lon, t) if self.marine else 8.0

    def get_wave_dir_at(self, t, lat, lon):
        return self.marine.wave_dir_at(lat, lon, t) if self.marine else None

    def get_wind_at(self, t, lat, lon):
        # weatherrouting passes t as a datetime; return (twd_deg, tws_ms) or None
        w = self.field.wind(lat, lon, t)
        if w is None:
            return None
        twd, tws_kt = w
        return (twd, tws_kt * MS_PER_KT)
