"""Tie fetch + decode + DB together: pull a race and normalize it into SQLite.

This is Component 1 of the project (README): produce a normalized
``(boat_id, at, lat, lon)`` positions table plus boat metadata for the whole
fleet. Idempotent — re-running upserts, so it doubles as the live-poll step.
"""
from __future__ import annotations

import hashlib
import os
import time
from dataclasses import dataclass
from typing import Optional

from . import db as dbmod
from . import ybdecode
from .ybclient import YBClient


def _archive_raw(cache_dir: str, positions: bytes) -> None:
    """Keep an immutable, timestamped copy of every *distinct* raw AllPositions
    pull (yb_cache only holds the latest). positions.db is the durable decoded
    archive; this preserves the raw feed too, so after the race the definitive
    optimal can be recomputed from source. Deduped by content hash.
    """
    try:
        archive = os.path.join(os.path.dirname(os.path.abspath(cache_dir)), "yb_archive")
        os.makedirs(archive, exist_ok=True)
        h = hashlib.sha256(positions).hexdigest()[:16]
        seen_path = os.path.join(archive, "seen.txt")
        seen = set(open(seen_path).read().split()) if os.path.exists(seen_path) else set()
        if h in seen:
            return
        with open(os.path.join(archive, f"AllPositions3_{int(time.time())}_{h}.bin"), "wb") as f:
            f.write(positions)
        with open(seen_path, "a") as f:
            f.write(h + "\n")
    except Exception as e:  # archival is best-effort, never break ingest
        print(f"[archive] {e}")


def _num(x) -> Optional[float]:
    """RaceSetup encodes TCFs as strings like "1.0791"; coerce leniently."""
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


@dataclass
class IngestReport:
    race_code: str
    boats: int
    positions_written: int
    from_cache: bool

    def __str__(self) -> str:
        src = "cache" if self.from_cache else "network"
        return (
            f"{self.race_code}: {self.boats} boats, "
            f"{self.positions_written} positions upserted (positions from {src})"
        )


def upsert_setup(conn, race_code: str, setup: dict) -> int:
    """Write race metadata, boats and course marks. Returns boat count."""
    conn.execute(
        "INSERT INTO races (race_code, title, start, stop, setup_json, updated_at) "
        "VALUES (?,?,?,?,?,?) "
        "ON CONFLICT(race_code) DO UPDATE SET "
        "title=excluded.title, start=excluded.start, stop=excluded.stop, "
        "setup_json=excluded.setup_json, updated_at=excluded.updated_at",
        (
            race_code,
            setup.get("title"),
            setup.get("start"),
            setup.get("stop"),
            None,  # setup_json kept null for now; raw file is cached on disk
            int(time.time()),
        ),
    )

    # tag id -> name, to resolve each boat's specific scoring division
    tagmap = {tg.get("id"): tg.get("name") for tg in (setup.get("tags") or [])}

    def division_of(team) -> Optional[str]:
        # a boat's specific division is the tag named "... Division"; skip the
        # umbrella ("Pac Cup ORR/PHRF") and "Line Honours" cross-cuts.
        names = [tagmap.get(x, "") for x in (team.get("tags") or [])]
        specific = [n for n in names if "Division" in n]
        if specific:
            return specific[0]
        return next((n for n in names if n and "Line Honours" not in n), None)

    teams = setup.get("teams") or []
    for t in teams:
        conn.execute(
            "INSERT INTO boats "
            "(race_code, boat_id, name, sail, model, type, captain, start, tcf1, tcf2, tcf3, status, division) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(race_code, boat_id) DO UPDATE SET "
            "name=excluded.name, sail=excluded.sail, model=excluded.model, type=excluded.type, "
            "captain=excluded.captain, start=excluded.start, tcf1=excluded.tcf1, "
            "tcf2=excluded.tcf2, tcf3=excluded.tcf3, status=excluded.status, division=excluded.division",
            (
                race_code,
                t.get("id"),
                t.get("name"),
                t.get("sail"),
                t.get("model"),
                t.get("type"),
                t.get("captain"),
                t.get("start"),
                _num(t.get("tcf1")),
                _num(t.get("tcf2")),
                _num(t.get("tcf3")),
                t.get("status"),
                division_of(t),
            ),
        )

    conn.execute("DELETE FROM course_marks WHERE race_code=?", (race_code,))
    nodes = (setup.get("course") or {}).get("nodes") or []
    for seq, node in enumerate(nodes):
        conn.execute(
            "INSERT INTO course_marks (race_code, seq, name, lat, lon) VALUES (?,?,?,?,?)",
            (race_code, seq, (node.get("name") or "").strip() or None, node["lat"], node["lon"]),
        )
    return len(teams)


def upsert_positions(conn, race_code: str, tracks) -> int:
    """Upsert every boat's fixes. Returns rows written."""
    rows = []
    for bt in tracks:
        for m in bt.moments:
            rows.append((race_code, bt.id, m.at, m.lat, m.lon, m.dtf))
    conn.executemany(
        "INSERT INTO positions (race_code, boat_id, at, lat, lon, dtf) VALUES (?,?,?,?,?,?) "
        "ON CONFLICT(race_code, boat_id, at) DO UPDATE SET "
        "lat=excluded.lat, lon=excluded.lon, dtf=excluded.dtf",
        rows,
    )
    return len(rows)


def ingest_race(db_path: str, race_code: str, cache_dir: str,
                min_interval: int = 600) -> IngestReport:
    client = YBClient(race_code, cache_dir=cache_dir, min_interval=min_interval)
    setup = client.race_setup()
    positions = client.all_positions()
    _archive_raw(cache_dir, positions)   # preserve the raw feed history
    tracks = ybdecode.decode(positions)

    conn = dbmod.connect(db_path)
    try:
        dbmod.init_db(conn)
        n_boats = upsert_setup(conn, race_code, setup)
        n_pos = upsert_positions(conn, race_code, tracks)
        conn.commit()
    finally:
        conn.close()

    # from_cache reflects the (larger, live-changing) positions payload.
    return IngestReport(race_code=race_code, boats=n_boats,
                        positions_written=n_pos, from_cache=False)
