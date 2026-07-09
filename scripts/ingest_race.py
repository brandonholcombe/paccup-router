#!/usr/bin/env python3
"""Ingest a YB race into the positions DB.

    python scripts/ingest_race.py paccup2026

Defaults keep everything under data/ so a checkout is self-contained.
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from paccup.ingest import ingest_race  # noqa: E402

DATA = os.path.join(os.path.dirname(__file__), "..", "data")


def main():
    ap = argparse.ArgumentParser(description="Ingest a YB race into the positions DB.")
    ap.add_argument("race", nargs="?", default="paccup2026", help="Race code (default: paccup2026)")
    ap.add_argument("--db", default=os.path.join(DATA, "positions.db"))
    ap.add_argument("--cache", default=os.path.join(DATA, "yb_cache"))
    ap.add_argument("--min-interval", type=int, default=600,
                    help="Min seconds between live re-fetches (politeness).")
    args = ap.parse_args()

    report = ingest_race(args.db, args.race, cache_dir=args.cache,
                         min_interval=args.min_interval)
    print(report)


if __name__ == "__main__":
    main()
