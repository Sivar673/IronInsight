"""
Iron Insight MCP — SQLite persistence layer.

Schema overview
---------------
muscle_groups     Canonical muscle-group taxonomy (Chest, Back, Quads, ...).
exercises         Exercise catalog (unique name + equipment).
exercise_muscles  Junction: which muscle groups an exercise trains, with a
                  role of 'primary' (1.0x volume credit) or 'secondary'
                  (0.5x credit) — enables fractional set counting.
sessions          One row per training day (date + Arnold-split day label).
sets              One row per set: reps, weight, RPE, warmup flag.

All weights are stored in pounds. RPE follows the 6-10 scale (0.5 steps).
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional

DEFAULT_DB_PATH = Path(__file__).parent / "iron_insight.db"

# Arnold split day labels. 'Rest' allowed so deload/off days can hold notes.
SPLIT_DAYS = ("Chest/Back", "Shoulders/Arms", "Legs", "Rest")

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS muscle_groups (
    id   INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS exercises (
    id        INTEGER PRIMARY KEY,
    name      TEXT NOT NULL UNIQUE COLLATE NOCASE,
    equipment TEXT NOT NULL DEFAULT 'barbell'
              CHECK (equipment IN ('barbell', 'dumbbell', 'cable',
                                   'machine', 'bodyweight', 'other'))
);

CREATE TABLE IF NOT EXISTS exercise_muscles (
    exercise_id     INTEGER NOT NULL REFERENCES exercises(id) ON DELETE CASCADE,
    muscle_group_id INTEGER NOT NULL REFERENCES muscle_groups(id) ON DELETE CASCADE,
    role            TEXT NOT NULL CHECK (role IN ('primary', 'secondary')),
    PRIMARY KEY (exercise_id, muscle_group_id)
);

CREATE TABLE IF NOT EXISTS sessions (
    id        INTEGER PRIMARY KEY,
    date      TEXT NOT NULL,                       -- ISO-8601 YYYY-MM-DD
    split_day TEXT NOT NULL
              CHECK (split_day IN ('Chest/Back', 'Shoulders/Arms', 'Legs', 'Rest')),
    notes     TEXT,
    UNIQUE (date, split_day)                       -- supports 2x/day Arnold split
);

CREATE TABLE IF NOT EXISTS sets (
    id          INTEGER PRIMARY KEY,
    session_id  INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    exercise_id INTEGER NOT NULL REFERENCES exercises(id),
    set_number  INTEGER NOT NULL CHECK (set_number >= 1),
    reps        INTEGER NOT NULL CHECK (reps >= 1),
    weight      REAL    NOT NULL CHECK (weight >= 0),   -- lbs; 0 = bodyweight
    rpe         REAL             CHECK (rpe BETWEEN 5 AND 10),
    is_warmup   INTEGER NOT NULL DEFAULT 0 CHECK (is_warmup IN (0, 1))
);

CREATE INDEX IF NOT EXISTS idx_sessions_date      ON sessions(date);
CREATE INDEX IF NOT EXISTS idx_sets_session       ON sets(session_id);
CREATE INDEX IF NOT EXISTS idx_sets_exercise      ON sets(exercise_id);
"""

MUSCLE_GROUPS = (
    "Chest", "Back", "Front Delts", "Side Delts", "Rear Delts",
    "Biceps", "Triceps", "Forearms", "Quads", "Hamstrings",
    "Glutes", "Calves", "Abs",
)

# Seed catalog: name -> (equipment, primary muscles, secondary muscles).
# Covers the staples of a 6-day Arnold split; log_workout_session can
# auto-register anything not listed here.
EXERCISE_CATALOG: dict[str, tuple[str, list[str], list[str]]] = {
    # --- Chest/Back day ---
    "Bench Press":               ("barbell",   ["Chest"], ["Front Delts", "Triceps"]),
    "Incline Bench Press":       ("barbell",   ["Chest"], ["Front Delts", "Triceps"]),
    "Incline Dumbbell Press":    ("dumbbell",  ["Chest"], ["Front Delts", "Triceps"]),
    "Weighted Dip":              ("bodyweight", ["Chest"], ["Triceps", "Front Delts"]),
    "Cable Fly":                 ("cable",     ["Chest"], []),
    "Barbell Row":               ("barbell",   ["Back"], ["Biceps", "Rear Delts"]),
    "Pull-Up":                   ("bodyweight", ["Back"], ["Biceps"]),
    "Lat Pulldown":              ("cable",     ["Back"], ["Biceps"]),
    "Seated Cable Row":          ("cable",     ["Back"], ["Biceps", "Rear Delts"]),
    "Deadlift":                  ("barbell",   ["Back"], ["Hamstrings", "Glutes"]),
    # --- Shoulders/Arms day ---
    "Overhead Press":            ("barbell",   ["Front Delts"], ["Side Delts", "Triceps"]),
    "Seated Dumbbell Press":     ("dumbbell",  ["Front Delts"], ["Side Delts", "Triceps"]),
    "Lateral Raise":             ("dumbbell",  ["Side Delts"], []),
    "Rear Delt Fly":             ("dumbbell",  ["Rear Delts"], []),
    "Barbell Curl":              ("barbell",   ["Biceps"], ["Forearms"]),
    "Incline Dumbbell Curl":     ("dumbbell",  ["Biceps"], ["Forearms"]),
    "Hammer Curl":               ("dumbbell",  ["Biceps"], ["Forearms"]),
    "Seated Overhead Skull Crusher": ("barbell", ["Triceps"], []),
    "Skull Crusher":             ("barbell",   ["Triceps"], []),
    "Cable Pushdown":            ("cable",     ["Triceps"], []),
    # --- Legs day ---
    "Back Squat":                ("barbell",   ["Quads"], ["Glutes", "Hamstrings"]),
    "Front Squat":               ("barbell",   ["Quads"], ["Glutes", "Abs"]),
    "Romanian Deadlift":         ("barbell",   ["Hamstrings"], ["Glutes", "Back"]),
    "Leg Press":                 ("machine",   ["Quads"], ["Glutes"]),
    "Leg Curl":                  ("machine",   ["Hamstrings"], []),
    "Leg Extension":             ("machine",   ["Quads"], []),
    "Hip Thrust":                ("barbell",   ["Glutes"], ["Hamstrings"]),
    "Standing Calf Raise":       ("machine",   ["Calves"], []),
    "Hanging Leg Raise":         ("bodyweight", ["Abs"], []),
}


@contextmanager
def get_connection(db_path: Path | str = DEFAULT_DB_PATH) -> Iterator[sqlite3.Connection]:
    """Yield a connection with foreign keys enforced and dict-style rows."""
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: Path | str = DEFAULT_DB_PATH) -> None:
    """Create tables and seed the muscle-group taxonomy and exercise catalog."""
    with get_connection(db_path) as conn:
        conn.executescript(SCHEMA_SQL)
        conn.executemany(
            "INSERT OR IGNORE INTO muscle_groups (name) VALUES (?)",
            [(m,) for m in MUSCLE_GROUPS],
        )
        for name, (equipment, primaries, secondaries) in EXERCISE_CATALOG.items():
            conn.execute(
                "INSERT OR IGNORE INTO exercises (name, equipment) VALUES (?, ?)",
                (name, equipment),
            )
            ex_id = conn.execute(
                "SELECT id FROM exercises WHERE name = ?", (name,)
            ).fetchone()["id"]
            for muscle, role in [(m, "primary") for m in primaries] + [
                (m, "secondary") for m in secondaries
            ]:
                conn.execute(
                    """INSERT OR IGNORE INTO exercise_muscles
                       (exercise_id, muscle_group_id, role)
                       VALUES (?, (SELECT id FROM muscle_groups WHERE name = ?), ?)""",
                    (ex_id, muscle, role),
                )


def get_or_create_exercise(
    conn: sqlite3.Connection,
    name: str,
    equipment: str = "other",
    primary_muscle: Optional[str] = None,
) -> int:
    """Look up an exercise by name (case-insensitive); auto-register if new.

    Unknown exercises get a primary-muscle mapping when provided so their
    volume still lands in the weekly muscle-group report.
    """
    row = conn.execute("SELECT id FROM exercises WHERE name = ?", (name,)).fetchone()
    if row:
        return row["id"]
    cur = conn.execute(
        "INSERT INTO exercises (name, equipment) VALUES (?, ?)", (name, equipment)
    )
    ex_id = cur.lastrowid
    if primary_muscle:
        conn.execute(
            """INSERT OR IGNORE INTO exercise_muscles (exercise_id, muscle_group_id, role)
               VALUES (?, (SELECT id FROM muscle_groups WHERE name = ?), 'primary')""",
            (ex_id, primary_muscle),
        )
    return ex_id


def insert_session(
    conn: sqlite3.Connection,
    date: str,
    split_day: str,
    sets: list[dict],
    notes: Optional[str] = None,
) -> dict:
    """Insert (or append to) a session and its sets. Returns a summary dict.

    `sets` items: {exercise, reps, weight, rpe?, is_warmup?, equipment?,
                   primary_muscle?}. Set numbers are assigned per exercise in
    the order given, continuing from any sets already logged that day.
    """
    row = conn.execute(
        "SELECT id FROM sessions WHERE date = ? AND split_day = ?", (date, split_day)
    ).fetchone()
    if row:
        session_id = row["id"]
        if notes:  # append notes rather than silently dropping them
            conn.execute(
                "UPDATE sessions SET notes = COALESCE(notes || ' | ', '') || ? WHERE id = ?",
                (notes, session_id),
            )
    else:
        session_id = conn.execute(
            "INSERT INTO sessions (date, split_day, notes) VALUES (?, ?, ?)",
            (date, split_day, notes),
        ).lastrowid

    set_counter: dict[int, int] = {}
    for s in sets:
        ex_id = get_or_create_exercise(
            conn, s["exercise"], s.get("equipment", "other"), s.get("primary_muscle")
        )
        if ex_id not in set_counter:
            existing = conn.execute(
                "SELECT COALESCE(MAX(set_number), 0) AS n FROM sets "
                "WHERE session_id = ? AND exercise_id = ?",
                (session_id, ex_id),
            ).fetchone()["n"]
            set_counter[ex_id] = existing
        set_counter[ex_id] += 1
        conn.execute(
            """INSERT INTO sets (session_id, exercise_id, set_number, reps,
                                 weight, rpe, is_warmup)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                session_id,
                ex_id,
                set_counter[ex_id],
                s["reps"],
                s["weight"],
                s.get("rpe"),
                1 if s.get("is_warmup") else 0,
            ),
        )
    return {
        "session_id": session_id,
        "date": date,
        "split_day": split_day,
        "sets_logged": len(sets),
        "exercises": sorted({s["exercise"] for s in sets}),
    }


def _seed_demo_data(db_path: Path | str) -> None:
    """Generate ~16 weeks of plausible Arnold-split training for testing."""
    import random
    from datetime import date, timedelta

    random.seed(42)
    start = date.today() - timedelta(weeks=16)
    # (split_day, exercise, start_weight, weekly_gain, rep_range)
    plan = [
        ("Chest/Back", "Bench Press", 245, 1.6, (4, 8)),
        ("Chest/Back", "Incline Dumbbell Press", 80, 0.6, (8, 12)),
        ("Chest/Back", "Barbell Row", 205, 1.0, (6, 10)),
        ("Chest/Back", "Lat Pulldown", 160, 0.8, (8, 12)),
        ("Shoulders/Arms", "Overhead Press", 135, 0.7, (5, 8)),
        ("Shoulders/Arms", "Lateral Raise", 25, 0.15, (12, 15)),
        ("Shoulders/Arms", "Incline Dumbbell Curl", 35, 0.2, (8, 12)),
        ("Shoulders/Arms", "Seated Overhead Skull Crusher", 75, 0.4, (8, 12)),
        ("Legs", "Back Squat", 315, 1.8, (4, 8)),
        ("Legs", "Romanian Deadlift", 245, 1.2, (6, 10)),
        ("Legs", "Leg Extension", 140, 0.8, (10, 15)),
        ("Legs", "Standing Calf Raise", 180, 0.5, (10, 15)),
    ]
    day_order = ["Chest/Back", "Shoulders/Arms", "Legs"] * 2  # 6-day split
    with get_connection(db_path) as conn:
        for week in range(16):
            for day_idx, split in enumerate(day_order):
                d = (start + timedelta(weeks=week, days=day_idx)).isoformat()
                sets = []
                for split_day, ex, w0, gain, (lo, hi) in plan:
                    if split_day != split:
                        continue
                    top = round((w0 + gain * week) / 5) * 5
                    for set_n in range(4):
                        back_off = 0.9 if set_n >= 2 else 1.0
                        sets.append({
                            "exercise": ex,
                            "reps": random.randint(lo, hi),
                            "weight": round(top * back_off / 5) * 5,
                            "rpe": random.choice([7.0, 7.5, 8.0, 8.5, 9.0]),
                        })
                insert_session(conn, d, split, sets)
    print(f"Seeded 16 weeks of demo training data into {db_path}")


if __name__ == "__main__":
    import sys

    init_db(DEFAULT_DB_PATH)
    print(f"Initialized schema + exercise catalog at {DEFAULT_DB_PATH}")
    if "--demo" in sys.argv:
        _seed_demo_data(DEFAULT_DB_PATH)
