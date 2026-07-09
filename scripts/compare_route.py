#!/usr/bin/env python3
"""Optimal-vs-actual comparison for a boat over the sailed-so-far window.

    python scripts/compare_route.py paccup2026 turbo-camper 38

Uses ERA5 reanalysis (hindsight) by default and writes the full comparison to
data/routes/<race>_<slug>_compare.json.
"""
import argparse
import json
import os
import sys
from dataclasses import asdict

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from paccup.compare import compare  # noqa: E402

DATA = os.path.join(os.path.dirname(__file__), "..", "data")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("race", nargs="?", default="paccup2026")
    ap.add_argument("slug", nargs="?", default="turbo-camper")
    ap.add_argument("boat_id", nargs="?", type=int, default=38)
    ap.add_argument("--mode", choices=["era5", "gfs"], default="era5")
    ap.add_argument("--step-hours", type=float, default=1.0)
    ap.add_argument("--grid-deg", type=float, default=1.0)
    ap.add_argument("--db", default=os.path.join(DATA, "positions.db"))
    args = ap.parse_args()

    c = compare(args.db, args.race, args.slug, args.boat_id, mode=args.mode,
                step_hours=args.step_hours, grid_deg=args.grid_deg,
                wx_cache=os.path.join(DATA, "wx_cache"))

    d = asdict(c)
    d["extra_distance_nm"] = round(c.extra_distance_nm, 1)
    d["time_lost_hours"] = round(c.time_lost_hours, 2)
    d["corrected_time_lost_hours"] = (None if c.corrected_time_lost_hours is None
                                      else round(c.corrected_time_lost_hours, 2))
    d["max_divergence_nm"] = c.max_divergence_nm
    out = os.path.join(DATA, "routes", f"{args.race}_{args.slug}_compare.json")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w") as f:
        json.dump(d, f, separators=(",", ":"))

    print(f"{c.boat}: time lost {c.time_lost_hours:+.1f} h, extra {c.extra_distance_nm:+.1f} nm, "
          f"max divergence {c.max_divergence_nm:.1f} nm -> {out}")


if __name__ == "__main__":
    main()
