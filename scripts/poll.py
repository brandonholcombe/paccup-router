#!/usr/bin/env python3
"""Poll YB and recompute routes on an interval.

    python scripts/poll.py --interval 900        # every 15 min

Runs forever. Locally this keeps the app's cache live; in Kubernetes the same
refresh runs as a CronJob instead (see K8s/). YB pucks report every ~15-60 min,
so intervals below ~600 s just serve cached data.
"""
import argparse
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from paccup.refresh import refresh_once  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--interval", type=int, default=900, help="Seconds between passes")
    ap.add_argument("--once", action="store_true", help="Run a single pass and exit")
    ap.add_argument("--no-recompute", action="store_true", help="Ingest only, skip routing")
    args = ap.parse_args()

    while True:
        try:
            refresh_once(recompute=not args.no_recompute)
        except Exception as e:
            print(f"[poll] pass failed: {e}")
        if args.once:
            break
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
