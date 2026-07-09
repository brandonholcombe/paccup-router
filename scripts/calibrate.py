#!/usr/bin/env python3
"""Re-run the fleet surf/plane calibration and print the report.

    python scripts/calibrate.py

Writes data/surf_calibration.json (the router loads it for physics routing).
Re-run as the race develops — the surf coefficient stays ~0 until the big
downwind swells build, then lifts the calibrated boats' downwind speed.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from paccup import calibrate  # noqa: E402

if __name__ == "__main__":
    r = calibrate.calibrate_fleet("data/positions.db", "paccup2026")
    print(f"{r['n_boats']} boats · {r['n_samples']} fix-pairs")
    print("fleet:", r["fleet"])
    for cls, fit in r["by_class"].items():
        if fit.get("n", 0) >= 8:
            print(f"  {cls:22} k={fit['k']}  n={fit['n']}  Hs {fit.get('hs_min')}-{fit.get('hs_max')}m  ratio {fit.get('mean_ratio')}")
    print(f"\nwrote {calibrate.CALIB_PATH}")
