"""The SQLite database: the three tables and how records get saved.

Every table has a natural key (workouts: type + start time; steps and
resting heart rate: the date). Saving a record whose key already exists
updates that row instead of adding a second copy, so sending the same
data twice is always safe.
"""

import sqlite3
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS workouts (
    id            INTEGER PRIMARY KEY,
    type          TEXT    NOT NULL,   -- e.g. "running", "strength_training"
    start_utc     TEXT    NOT NULL,   -- ISO 8601 in UTC, e.g. 2026-11-30T23:05:00Z
    end_utc       TEXT    NOT NULL,
    time_zone     TEXT,               -- where it happened, e.g. America/Chicago
    duration_min  REAL    NOT NULL,
    active_cal    REAL,
    avg_hr        REAL,
    max_hr        REAL,
    distance_km   REAL,               -- runs, walks, rides; empty for lifts
    indoor        INTEGER,            -- 1 indoor, 0 outdoor, empty if unknown
    source        TEXT,               -- e.g. "Carter's Apple Watch"
    updated_at    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (type, start_utc)
);

CREATE TABLE IF NOT EXISTS daily_steps (
    date        TEXT    PRIMARY KEY,  -- local calendar day, YYYY-MM-DD
    steps       INTEGER NOT NULL,
    updated_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE TABLE IF NOT EXISTS resting_hr (
    date        TEXT    PRIMARY KEY,  -- local calendar day, YYYY-MM-DD
    bpm         REAL    NOT NULL,
    updated_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);
"""

# On a repeat workout, a missing value (None) never wipes out one we
# already have; a new value replaces the old one.
UPSERT_WORKOUT = """
INSERT INTO workouts (type, start_utc, end_utc, time_zone, duration_min,
                      active_cal, avg_hr, max_hr, distance_km, indoor, source)
VALUES (:type, :start_utc, :end_utc, :time_zone, :duration_min,
        :active_cal, :avg_hr, :max_hr, :distance_km, :indoor, :source)
ON CONFLICT (type, start_utc) DO UPDATE SET
    end_utc      = excluded.end_utc,
    time_zone    = COALESCE(excluded.time_zone,   workouts.time_zone),
    duration_min = excluded.duration_min,
    active_cal   = COALESCE(excluded.active_cal,  workouts.active_cal),
    avg_hr       = COALESCE(excluded.avg_hr,      workouts.avg_hr),
    max_hr       = COALESCE(excluded.max_hr,      workouts.max_hr),
    distance_km  = COALESCE(excluded.distance_km, workouts.distance_km),
    indoor       = COALESCE(excluded.indoor,      workouts.indoor),
    source       = COALESCE(excluded.source,      workouts.source),
    updated_at   = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
"""

# For steps, the newest total wins: an 8 PM post is lower than the real
# end-of-day number, and a later post (or the history import) corrects it.
UPSERT_STEPS = """
INSERT INTO daily_steps (date, steps) VALUES (:date, :steps)
ON CONFLICT (date) DO UPDATE SET
    steps      = excluded.steps,
    updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
"""

UPSERT_RESTING_HR = """
INSERT INTO resting_hr (date, bpm) VALUES (:date, :bpm)
ON CONFLICT (date) DO UPDATE SET
    bpm        = excluded.bpm,
    updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
"""


def init_db(path: str) -> None:
    """Create the database file and tables if they don't exist yet."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with connect(path) as conn:
        conn.executescript(SCHEMA)


@contextmanager
def connect(path: str):
    """Open the database; commit if everything worked, roll back if not."""
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _save(conn, rows, upsert_sql, exists_sql, key_fields) -> dict:
    """Save rows, counting how many were new and how many were repeats."""
    added = updated = 0
    for row in rows:
        key = {k: row[k] for k in key_fields}
        if conn.execute(exists_sql, key).fetchone():
            updated += 1
        else:
            added += 1
        conn.execute(upsert_sql, row)
    return {"added": added, "updated": updated}


def save_workouts(conn, rows: list[dict]) -> dict:
    return _save(
        conn, rows, UPSERT_WORKOUT,
        "SELECT 1 FROM workouts WHERE type = :type AND start_utc = :start_utc",
        ("type", "start_utc"),
    )


def save_daily_steps(conn, rows: list[dict]) -> dict:
    return _save(
        conn, rows, UPSERT_STEPS,
        "SELECT 1 FROM daily_steps WHERE date = :date",
        ("date",),
    )


def save_resting_hr(conn, rows: list[dict]) -> dict:
    return _save(
        conn, rows, UPSERT_RESTING_HR,
        "SELECT 1 FROM resting_hr WHERE date = :date",
        ("date",),
    )
