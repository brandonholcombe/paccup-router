"""SQLite positions database — the normalized store the rest of the app reads.

SQLite is enough to start (README open-question); the schema is plain enough to
lift to Postgres later. One file holds every race, boat, position and course
mark, so a single DB can back multi-race comparisons.
"""
from __future__ import annotations

import sqlite3
from typing import Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS races (
    race_code   TEXT PRIMARY KEY,
    title       TEXT,
    start       INTEGER,   -- race gun, epoch seconds
    stop        INTEGER,   -- tracker window end, epoch seconds
    setup_json  TEXT,      -- full RaceSetup, for anything not broken out here
    updated_at  INTEGER
);

CREATE TABLE IF NOT EXISTS boats (
    race_code   TEXT NOT NULL,
    boat_id     INTEGER NOT NULL,   -- YB numeric id, stable within a race
    name        TEXT,
    sail        TEXT,
    model       TEXT,
    type        TEXT,
    captain     TEXT,
    start       INTEGER,            -- this boat's start, epoch seconds
    tcf1        REAL,
    tcf2        REAL,
    tcf3        REAL,
    status      TEXT,
    division    TEXT,               -- specific scoring division (from RaceSetup tags)
    PRIMARY KEY (race_code, boat_id)
);

CREATE TABLE IF NOT EXISTS positions (
    race_code   TEXT NOT NULL,
    boat_id     INTEGER NOT NULL,
    at          INTEGER NOT NULL,   -- fix time, epoch seconds
    lat         REAL NOT NULL,
    lon         REAL NOT NULL,
    dtf         INTEGER,            -- tracker distance-to-finish counter
    PRIMARY KEY (race_code, boat_id, at)
);
CREATE INDEX IF NOT EXISTS idx_positions_boat_time
    ON positions (race_code, boat_id, at);

CREATE TABLE IF NOT EXISTS course_marks (
    race_code   TEXT NOT NULL,
    seq         INTEGER NOT NULL,   -- order along the course
    name        TEXT,
    lat         REAL NOT NULL,
    lon         REAL NOT NULL,
    PRIMARY KEY (race_code, seq)
);
"""


def connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    # lightweight migrations for columns added after first release
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(boats)")}
    if "division" not in cols:
        conn.execute("ALTER TABLE boats ADD COLUMN division TEXT")
    conn.commit()


def track(conn: sqlite3.Connection, race_code: str, boat_id: int):
    """Return a boat's fixes in chronological order (list of Row)."""
    return conn.execute(
        "SELECT at, lat, lon, dtf FROM positions "
        "WHERE race_code=? AND boat_id=? ORDER BY at ASC",
        (race_code, boat_id),
    ).fetchall()


def boat_by_sail(conn: sqlite3.Connection, race_code: str, sail: str) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM boats WHERE race_code=? AND sail=?", (race_code, sail)
    ).fetchone()
