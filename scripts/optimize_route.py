#!/usr/bin/env python3
"""Compute an optimal route and export it (+ a wind overlay slice) as JSON.

    python scripts/optimize_route.py paccup2026 turbo-camper 38 --mode gfs --origin current

Writes:
    data/routes/<race>_<slug>_<mode>_<origin>.json     the optimal route
    data/routes/<race>_wind_<mode>.json                one wind field slice
"""
import argparse
import datetime as dt
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from paccup.router import optimize            # noqa: E402
from paccup.weather import OpenMeteoSource     # noqa: E402

DATA = os.path.join(os.path.dirname(__file__), "..", "data")
ROUTES = os.path.join(DATA, "routes")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("race", nargs="?", default="paccup2026")
    ap.add_argument("slug", nargs="?", default="turbo-camper")
    ap.add_argument("boat_id", nargs="?", type=int, default=38)
    ap.add_argument("--mode", choices=["gfs", "era5"], default="gfs")
    ap.add_argument("--origin", choices=["current", "start"], default="current")
    ap.add_argument("--step-hours", type=float, default=6.0)
    ap.add_argument("--grid-deg", type=float, default=1.5)
    ap.add_argument("--db", default=os.path.join(DATA, "positions.db"))
    args = ap.parse_args()

    os.makedirs(ROUTES, exist_ok=True)
    r = optimize(args.db, args.race, args.slug, args.boat_id,
                 mode=args.mode, origin=args.origin,
                 step_hours=args.step_hours, grid_deg=args.grid_deg,
                 wx_cache=os.path.join(DATA, "wx_cache"))

    route = {
        "boat": r.boat, "mode": r.mode, "origin": args.origin,
        "reached_finish": r.reached_finish, "eta_hours": round(r.hours, 1),
        "points": [{"lat": round(p.lat, 4), "lon": round(p.lon, 4), "at": p.at,
                    "twd": round(p.twd, 1), "tws": round(p.tws, 1),
                    "spd": round(p.speed, 1)} for p in r.points],
    }
    rp = os.path.join(ROUTES, f"{args.race}_{args.slug}_{args.mode}_{args.origin}.json")
    with open(rp, "w") as f:
        json.dump(route, f, separators=(",", ":"))

    print(f"route: {len(r.points)} pts, reached={r.reached_finish}, "
          f"ETA {r.hours/24:.1f} d -> {rp}")


if __name__ == "__main__":
    main()
