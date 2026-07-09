#!/usr/bin/env python3
"""Post-race: recompute each boat's DEFINITIVE optimal on settled ERA5 reanalysis.

The "actual most efficient path" is the hindsight-optimal on genuine reanalysis,
which settles ~5 days after each timestamp. Run this once the race is over and
reanalysis has caught up. It recomputes every boat's compare on ERA5 (from the
retained positions.db tracks; ERA5 is re-fetched from the archive) and reports
each boat's forecast_frac:

    forecast_frac 0.0  -> fully settled reanalysis: this is the definitive optimal
    forecast_frac > 0  -> still partly forecast-backed: re-run later

    python scripts/finalize.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from paccup import api, db as dbmod  # noqa: E402


def main():
    conn = dbmod.connect(api.DB)
    fleet = api._fleet_boats(conn)
    conn.close()
    print(f"{'boat':24} {'time lost h':>11} {'corr h':>8} {'forecast':>9}")
    print("-" * 56)
    pending = 0
    for slug, bid, name in fleet:
        try:
            c = api.compute_compare(api.RACE, slug, bid, mode="era5")
            api.warm(api.key_compare(api.RACE, slug, "era5"), c)
            ff = c.get("forecast_frac") or 0.0
            pending += ff > 0.01
            tl = c.get("time_lost_hours"); ch = c.get("corrected_time_lost_hours")
            print(f"{name[:24]:24} {('—' if tl is None else f'{tl:.1f}'):>11} "
                  f"{('—' if ch is None else f'{ch:.2f}'):>8} {round(ff*100):>8}%")
        except Exception as e:
            print(f"{name[:24]:24} ERROR: {e}")
    print("-" * 56)
    if pending:
        print(f"{pending} boats still partly forecast-backed — re-run once ERA5 settles "
              "(~5 days after the last fix) for the definitive numbers.")
    else:
        print("All boats on fully-settled reanalysis — these are the definitive optimals.")


if __name__ == "__main__":
    main()
