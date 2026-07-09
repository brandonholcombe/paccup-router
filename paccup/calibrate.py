"""Data-calibrated boat performance — learn the surf/plane speed gain from the
fleet's own GPS tracks so the router's downwind speeds reflect reality, not just
the flat-water VPP polar.

For each consecutive fix pair we recover the boat's speed THROUGH WATER (GPS
speed-over-ground minus the ocean-current vector), the true wind angle (from the
wind field) and the sea state (from the marine field). Comparing that to the
polar's flat-water speed at the same wind gives a residual; we regress the
residual onto a physics-motivated surf term:

    gain_fraction ≈ k · planing(STW) · steepness(Hs, T) · following(heading, wavedir)

and write per-class coefficients the router applies. `planing` ramps in as the
boat approaches planing speed, `steepness = Hs / L` (L = 1.56·T² m) measures how
much energy is in the face, and `following` is +1 dead downwind of the swell,
0 abeam. With today's modest ~2 m seas the fit correctly returns ~0 gain — it
earns its keep as the big Pacific swells build toward the islands.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
from typing import List, Optional

import numpy as np

from weatherrouting import Polar

from . import db as dbmod
from .weather import (MS_PER_KT, OpenMeteoSource, OpenMeteoMarineSource,
                      WeatherField, MarineField)

FLEET = os.path.join(os.path.dirname(__file__), "..", "data", "fleet")
FLEET_INDEX = os.path.join(os.path.dirname(__file__), "..", "data", "fleet_index.json")
CALIB_PATH = os.path.join(os.path.dirname(__file__), "..", "data", "surf_calibration.json")

# planing ramp (kt) — surf gain fades in between these boat speeds
PLANE_LO, PLANE_HI = 8.0, 14.0
R_NM = 3440.065


def _gc(a, b):
    p1, p2 = math.radians(a[0]), math.radians(b[0])
    dp = math.radians(b[0] - a[0]); dl = math.radians(b[1] - a[1])
    x = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * R_NM * math.asin(math.sqrt(x))


def _brg(a, b):
    la1, la2 = math.radians(a[0]), math.radians(b[0]); dlo = math.radians(b[1] - a[1])
    y = math.sin(dlo) * math.cos(la2)
    x = math.cos(la1) * math.sin(la2) - math.sin(la1) * math.cos(la2) * math.cos(dlo)
    return (math.degrees(math.atan2(y, x)) + 360) % 360


def planing(stw: float) -> float:
    return max(0.0, min(1.0, (stw - PLANE_LO) / (PLANE_HI - PLANE_LO)))


def steepness(hs: float, period: float) -> float:
    if hs <= 0 or period <= 0:
        return 0.0
    L = 1.56 * period * period          # deep-water wavelength, m
    return hs / L


def surf_feature(stw, hs, period, heading, wave_from) -> float:
    """The dimensionless surf driver at one sample (>=0)."""
    foll = 1.0
    if wave_from is not None:
        travel = (wave_from + 180.0) % 360.0     # direction the swell travels TO
        foll = max(0.0, math.cos(math.radians(heading - travel)))
    return planing(stw) * steepness(hs, period) * foll


def _boat_class(slug, info, boat_row) -> str:
    return (info.get("approx_class") or info.get("class")
            or (boat_row["model"] if boat_row and boat_row["model"] else "unknown"))


def observe(conn, race, boat_id, wf: WeatherField, mf: MarineField, polar: Polar) -> List[dict]:
    """One sample per usable fix pair: through-water speed vs VPP + the surf driver."""
    tr = dbmod.track(conn, race, boat_id)
    out = []
    for i in range(len(tr) - 1):
        a = (tr[i]["lat"], tr[i]["lon"]); b = (tr[i + 1]["lat"], tr[i + 1]["lon"])
        dth = (tr[i + 1]["at"] - tr[i]["at"]) / 3600.0
        if dth <= 0 or dth > 2:
            continue
        sog = _gc(a, b) / dth; cog = _brg(a, b)
        when = dt.datetime.fromtimestamp((tr[i]["at"] + tr[i + 1]["at"]) // 2, dt.timezone.utc)
        w = wf.wind(a[0], a[1], when)
        if not w:
            continue
        twd, tws = w
        # speed through water = SOG vector minus the current vector
        set_deg, drift = mf.current_at(a[0], a[1], when)
        ve = sog * math.sin(math.radians(cog)) - drift * math.sin(math.radians(set_deg))
        vn = sog * math.cos(math.radians(cog)) - drift * math.cos(math.radians(set_deg))
        stw = math.hypot(ve, vn)
        heading = (math.degrees(math.atan2(ve, vn)) + 360) % 360
        twa = abs(((heading - twd + 180) % 360) - 180)
        vpp = polar.get_speed(tws, math.radians(twa))
        if vpp < 1.5 or tws < 5:                 # skip near-becalmed / unreliable
            continue
        hs = mf.wave_at(a[0], a[1], when)
        period = mf.wave_period_at(a[0], a[1], when)
        wfrom = mf.wave_dir_at(a[0], a[1], when)
        out.append({"twa": twa, "tws": tws, "hs": hs, "period": period,
                    "stw": stw, "vpp": vpp, "ratio": stw / vpp,
                    "feat": surf_feature(stw, hs, period, heading, wfrom)})
    return out


def fit_k(samples: List[dict]) -> dict:
    """Least-squares k for ratio ≈ 1 + k·feature over downwind samples (k>=0)."""
    dw = [s for s in samples if s["twa"] > 90 and s["feat"] > 0]
    if len(dw) < 8:
        return {"k": 0.0, "n": len(dw), "reason": "insufficient downwind/sea-state data"}
    feat = np.array([s["feat"] for s in dw]); resid = np.array([s["ratio"] - 1 for s in dw])
    denom = float(np.sum(feat * feat))
    k = float(np.sum(feat * resid) / denom) if denom > 0 else 0.0
    k = max(0.0, k)                              # surf only ever helps
    hs = np.array([s["hs"] for s in dw])
    return {"k": round(k, 2), "n": len(dw),
            "hs_min": round(float(hs.min()), 1), "hs_max": round(float(hs.max()), 1),
            "mean_ratio": round(float(np.mean([s["ratio"] for s in dw])), 3),
            "feat_p90": round(float(np.percentile(feat, 90)), 4)}


def calibrate_fleet(db_path: str, race: str, wx_cache: str = "data/wx_cache") -> dict:
    """Build the observed dataset across the fleet and fit surf coefficients.

    Writes ``data/surf_calibration.json``: a fleet-wide k plus per-class fits and
    a coverage report. Returns the same dict.
    """
    conn = dbmod.connect(db_path)
    marks = conn.execute("SELECT lat, lon FROM course_marks WHERE race_code=? ORDER BY seq",
                         (race,)).fetchall()
    gun = conn.execute("SELECT MIN(start) s FROM boats WHERE race_code=?", (race,)).fetchone()["s"]
    lats = [m["lat"] for m in marks]; lons = [m["lon"] for m in marks]
    lat0, lat1 = min(lats) - 5, max(lats) + 5; lon0, lon1 = min(lons) - 5, max(lons) + 5
    now = dt.datetime.now(dt.timezone.utc)
    t0 = dt.datetime.fromtimestamp(gun, dt.timezone.utc)
    past_days = max(1, math.ceil((now - t0).total_seconds() / 86400) + 1)
    wf = OpenMeteoSource("gfs", cache_dir=wx_cache, past_days=past_days).load_field(
        lat0, lon0, lat1, lon1, now, now + dt.timedelta(days=1), step_deg=1.5)
    mf = OpenMeteoMarineSource(cache_dir=wx_cache, past_days=past_days).load_field(
        lat0, lon0, lat1, lon1, now, now + dt.timedelta(days=1), step_deg=1.5)

    idx = json.load(open(FLEET_INDEX))
    name_to_id = {r["name"]: r["boat_id"] for r in
                  conn.execute("SELECT name, boat_id FROM boats WHERE race_code=?", (race,))}
    all_samples: List[dict] = []
    by_class: dict = {}
    n_boats = 0
    for slug, info in idx.items():
        bid = name_to_id.get(info["boat"])
        if bid is None:
            continue
        pol_path = os.path.join(FLEET, slug, "polar.pol")
        if not os.path.exists(pol_path):
            continue
        boat_row = conn.execute("SELECT model FROM boats WHERE race_code=? AND boat_id=?",
                                (race, bid)).fetchone()
        try:
            s = observe(conn, race, bid, wf, mf, Polar(pol_path))
        except Exception as e:
            print(f"[calibrate] {slug}: {e}")
            continue
        all_samples.extend(s)
        by_class.setdefault(_boat_class(slug, info, boat_row), []).extend(s)
        n_boats += 1
    conn.close()

    result = {
        "generated_for_latest_fix": int(now.timestamp()),
        "fleet": fit_k(all_samples),
        "by_class": {cls: fit_k(s) for cls, s in sorted(by_class.items())},
        "n_boats": n_boats, "n_samples": len(all_samples),
        "note": ("Surf/plane speed gain learned from tracks. k is the fraction of "
                 "VPP speed added per unit surf-feature; ~0 means seas so far don't "
                 "lift the fleet's downwind average above the polar."),
    }
    with open(CALIB_PATH, "w") as f:
        json.dump(result, f, indent=1)
    return result


def load_calibration() -> dict:
    try:
        return json.load(open(CALIB_PATH))
    except Exception:
        return {}


def k_for_class(calib: dict, boat_class: Optional[str]) -> float:
    """Best k for a class: its own fit if it has data, else the fleet fit."""
    if not calib:
        return 0.0
    bc = (calib.get("by_class") or {}).get(boat_class or "")
    if bc and bc.get("n", 0) >= 8:
        return float(bc.get("k", 0.0))
    return float((calib.get("fleet") or {}).get("k", 0.0))
