"""Per-step sailing data and 'critical point' detection for an optimal route.

For each point on the weather-optimal route we compute what a navigator reads —
heading, true wind, VMG, polar target — plus a **criticality** score: how much
leverage a wrong decision *here* has on the rest of the passage. Three signals,
each computable from the weather field + polar already in hand:

* **turn** — a large course change is a decision (a gybe/tack); getting its
  timing wrong is expensive.
* **weather gradient** — where wind speed/direction change sharply over a short
  distance (a ridge or front), a small positioning error lands you in very
  different wind. This is the SF->Hawaii "when to gybe south around the High"
  crux.
* **angle sensitivity** — where the polar is sharply peaked at the sailing angle,
  holding course precisely matters; a flat optimum is forgiving.

The three are normalized across the route and combined; the dominant one names
the reason. This is a heuristic leverage score, not a full re-route sensitivity
analysis (that would re-optimize from a perturbed state at every point).
"""
from __future__ import annotations

import datetime as dt
import math
from typing import List, Optional

R_NM = 3440.065


def _bearing(a, b) -> float:
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    dlo = lo2 - lo1
    y = math.sin(dlo) * math.cos(la2)
    x = math.cos(la1) * math.sin(la2) - math.sin(la1) * math.cos(la2) * math.cos(dlo)
    return (math.degrees(math.atan2(y, x)) + 360) % 360


def _gc_nm(a, b) -> float:
    p1, p2 = math.radians(a[0]), math.radians(b[0])
    dp = math.radians(b[0] - a[0]); dl = math.radians(b[1] - a[1])
    x = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * R_NM * math.asin(math.sqrt(x))


def _reduce180(a) -> float:
    return (a + 180) % 360 - 180


def _norm(vals):
    m = max(vals) if vals else 0.0
    return [v / m if m > 0 else 0.0 for v in vals]


def annotate(points, field, polar, finish) -> dict:
    """Annotate route ``points`` (each with .lat/.lon/.at/.spd). Returns a dict
    with per-point metrics and the indices flagged critical."""
    n = len(points)
    if n < 2:
        return {"steps": [], "critical": []}

    latlon = [(p.lat, p.lon) for p in points]
    arrive = points[-1].at

    steps, turns, grads, sens = [], [], [], []
    for i, p in enumerate(points):
        nxt = latlon[i + 1] if i < n - 1 else finish
        cog = _bearing(latlon[i], nxt)
        brg_fin = _bearing(latlon[i], finish)
        when = dt.datetime.fromtimestamp(p.at, dt.timezone.utc)

        w = field.wind(p.lat, p.lon, when) if field else None
        twd, tws = (w if w else (0.0, 0.0))
        twa = abs(_reduce180(twd - cog))
        sog = (getattr(p, "speed", None) if getattr(p, "speed", None) is not None
               else getattr(p, "spd", 0.0)) or 0.0
        vmg_fin = sog * math.cos(math.radians(_reduce180(cog - brg_fin)))
        vmg_dn = sog * math.cos(math.radians(twa))  # straight-line downwind component
        dtf = _gc_nm(latlon[i], finish)

        target = polar.get_speed(tws, math.radians(min(max(twa, 1), 179))) if (polar and tws > 0) else 0.0
        polar_pct = (sog / target * 100) if target > 0 else None

        # --- criticality components ---
        turn = abs(_reduce180(cog - _bearing(latlon[i - 1], latlon[i]))) if i > 0 else 0.0
        # weather gradient around the point (~1 deg box)
        grad = 0.0
        if field:
            d = 1.0
            samples = []
            for dla, dlo in ((d, 0), (-d, 0), (0, d), (0, -d)):
                ww = field.wind(p.lat + dla, p.lon + dlo, when)
                if ww:
                    samples.append(ww)
            if len(samples) >= 2:
                tw_s = [s[1] for s in samples]; td_s = [s[0] for s in samples]
                spd_range = max(tw_s) - min(tw_s)
                dir_range = max(abs(_reduce180(a - b)) for a in td_s for b in td_s)
                grad = spd_range + dir_range / 15.0  # ~1 kt == ~15 deg of shift
        # angle sensitivity: relative VMG drop for a +/-15 deg heading error
        s = 0.0
        if polar and tws > 0 and vmg_fin > 0.1:
            alt = []
            for dh in (-15, 15):
                h = cog + dh
                twa_h = abs(_reduce180(twd - h))
                sp = polar.get_speed(tws, math.radians(min(max(twa_h, 1), 179)))
                alt.append(sp * math.cos(math.radians(_reduce180(h - brg_fin))))
            s = max(0.0, (vmg_fin - min(alt)) / vmg_fin)

        turns.append(turn); grads.append(grad); sens.append(s)
        steps.append({
            "lat": round(p.lat, 4), "lon": round(p.lon, 4), "at": p.at,
            "cog": round(cog), "sog": round(sog, 1),
            "twd": round(twd), "tws": round(tws, 1), "twa": round(twa),
            "vmg_finish": round(vmg_fin, 1), "vmg_down": round(vmg_dn, 1),
            "dtf_nm": round(dtf), "eta_from_here_h": round((arrive - p.at) / 3600, 1),
            "polar_target": round(target, 1) if target else None,
            "polar_pct": round(polar_pct) if polar_pct is not None else None,
        })

    tn, gn, sn = _norm(turns), _norm(grads), _norm(sens)
    labels = ("Course change — likely gybe/decision",
              "Wind transition / ridge — high leverage",
              "Sharp sailing angle — hold course")
    crit_scores = []
    for i in range(n):
        comps = [0.42 * tn[i], 0.34 * gn[i], 0.30 * sn[i]]
        score = sum(comps)
        steps[i]["criticality"] = round(score, 3)
        steps[i]["reason"] = labels[comps.index(max(comps))]
        crit_scores.append(score)

    # flag the standout points: clearly above the route's own average, capped
    if crit_scores:
        mean = sum(crit_scores) / len(crit_scores)
        sd = (sum((x - mean) ** 2 for x in crit_scores) / len(crit_scores)) ** 0.5
        thresh = mean + 0.8 * sd
        flagged = [i for i in range(n) if crit_scores[i] >= thresh and crit_scores[i] > 0.15]
        # thin adjacent flags, keep the local max
        critical = []
        for i in flagged:
            if critical and i - critical[-1] <= 2:
                if crit_scores[i] > crit_scores[critical[-1]]:
                    critical[-1] = i
            else:
                critical.append(i)
        critical = sorted(critical, key=lambda i: -crit_scores[i])[:6]
    else:
        critical = []
    return {"steps": steps, "critical": sorted(critical)}
