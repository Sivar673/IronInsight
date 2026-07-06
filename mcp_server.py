"""
Iron Insight MCP — FastMCP server exposing workout analytics to AI assistants.

Run locally:
    python mcp_server.py                # stdio transport (Claude Desktop / Code)
    fastmcp run mcp_server.py:mcp       # equivalent, via the fastmcp CLI

Set IRON_INSIGHT_DB to point at a custom database file; defaults to
./iron_insight.db next to this script. The schema is auto-initialized on boot.
"""

from __future__ import annotations

import os
from datetime import date
from pathlib import Path
from typing import Literal, Optional

from fastmcp import FastMCP
from pydantic import BaseModel, Field, field_validator

import analytics
import database

DB_PATH = Path(os.environ.get("IRON_INSIGHT_DB", database.DEFAULT_DB_PATH))

mcp = FastMCP(
    name="Iron Insight",
    instructions=(
        "Local strength & hypertrophy analytics over the user's SQLite workout "
        "log. The user runs a 6-day Arnold split (Chest/Back, Shoulders/Arms, "
        "Legs, repeated twice weekly) and trains for both hypertrophy and "
        "strength — notably a 315 lb bench press goal. Weights are in pounds; "
        "RPE is on the 6-10 scale. Use log_workout_session to record training, "
        "get_weekly_volume_metrics to audit stimulus vs. recovery, and "
        "analyze_strength_trend / get_progressive_overload_deltas to assess "
        "long-term progress."
    ),
)

SplitDay = Literal["Chest/Back", "Shoulders/Arms", "Legs", "Rest"]
Equipment = Literal["barbell", "dumbbell", "cable", "machine", "bodyweight", "other"]


# ---------------------------------------------------------------------------
# Pydantic schemas — strict validation at the tool boundary
# ---------------------------------------------------------------------------

class SetEntry(BaseModel):
    """One performed set of one exercise."""

    exercise: str = Field(
        ..., min_length=2, max_length=80,
        description="Exercise name, e.g. 'Bench Press' or 'Incline Dumbbell Curl'. "
                    "Matched case-insensitively; unknown names are auto-registered.",
    )
    reps: int = Field(..., ge=1, le=100, description="Repetitions completed.")
    weight: float = Field(
        ..., ge=0, le=2000,
        description="Load in pounds. Use 0 for unweighted bodyweight work.",
    )
    rpe: Optional[float] = Field(
        None, ge=5, le=10,
        description="Rate of Perceived Exertion, 5-10 in 0.5 steps. "
                    "Strongly recommended on top sets — enables RPE-adjusted 1RM.",
    )
    is_warmup: bool = Field(False, description="True for warmup sets (excluded from analytics).")
    equipment: Equipment = Field(
        "other", description="Only used when auto-registering a new exercise."
    )
    primary_muscle: Optional[str] = Field(
        None,
        description="Primary muscle group (e.g. 'Chest') — only needed when "
                    "logging an exercise not yet in the catalog, so its volume "
                    "is attributed correctly.",
    )

    @field_validator("rpe")
    @classmethod
    def rpe_half_steps(cls, v: Optional[float]) -> Optional[float]:
        if v is not None and (v * 2) % 1 != 0:
            raise ValueError("RPE must be in 0.5 increments (e.g. 7.5, 8, 8.5).")
        return v


class WorkoutSession(BaseModel):
    """A full training session on one day of the Arnold split."""

    session_date: str = Field(
        default_factory=lambda: date.today().isoformat(),
        description="ISO date YYYY-MM-DD. Defaults to today.",
    )
    split_day: SplitDay = Field(..., description="Which Arnold-split day this was.")
    sets: list[SetEntry] = Field(..., min_length=1, max_length=200)
    notes: Optional[str] = Field(None, max_length=500, description="Freeform session notes.")

    @field_validator("session_date")
    @classmethod
    def valid_iso_date(cls, v: str) -> str:
        parsed = date.fromisoformat(v)  # raises ValueError on bad input
        if parsed > date.today():
            raise ValueError("session_date cannot be in the future.")
        return v


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

@mcp.tool
def log_workout_session(session: WorkoutSession) -> dict:
    """Log a complete workout session (all sets, reps, weights, RPEs).

    If a session already exists for that date + split day, new sets are
    appended to it, so a workout can be logged in multiple calls.
    """
    with database.get_connection(DB_PATH) as conn:
        return database.insert_session(
            conn,
            date=session.session_date,
            split_day=session.split_day,
            sets=[s.model_dump() for s in session.sets],
            notes=session.notes,
        )


@mcp.tool
def get_weekly_volume_metrics(
    weeks: int = Field(8, ge=1, le=52, description="How many recent weeks to include."),
) -> dict:
    """Weekly training volume per muscle group: fractional hard-set counts,
    tonnage (lbs), and average RPE, benchmarked against MEV/MRV hypertrophy
    landmarks. Use this to check whether each muscle group is getting enough
    stimulus without drifting into overtraining."""
    with database.get_connection(DB_PATH) as conn:
        return analytics.weekly_volume_report(conn, weeks=weeks)


@mcp.tool
def analyze_strength_trend(
    exercise: str = Field(..., description="Exercise to analyze, e.g. 'Bench Press'."),
    target_1rm: Optional[float] = Field(
        None, gt=0, le=2000,
        description="Optional goal 1RM in lbs (e.g. 315) to get gap, percent "
                    "complete, and a projected achievement date.",
    ),
) -> dict:
    """Strength progression for one exercise: per-session RPE-adjusted e1RM
    history, 90-day linear trend (lbs/week), all-time best, and optional
    projection toward a target 1RM such as a 315 lb bench press."""
    with database.get_connection(DB_PATH) as conn:
        return analytics.strength_trend_report(conn, exercise, target_1rm)


@mcp.tool
def get_progressive_overload_deltas(
    exercise: Optional[str] = Field(
        None, description="Limit to one exercise; omit for whole-program view."
    ),
    months: int = Field(6, ge=2, le=24, description="How many recent months to compare."),
) -> dict:
    """Month-over-month progressive overload audit: best e1RM, top-set weight,
    total tonnage, and set counts with percent deltas vs. the prior month."""
    with database.get_connection(DB_PATH) as conn:
        return analytics.progressive_overload_report(conn, exercise, months)


# ---------------------------------------------------------------------------
# Resources — cheap read-only context for the assistant
# ---------------------------------------------------------------------------

@mcp.resource("ironinsight://exercises")
def exercise_catalog() -> list[dict]:
    """The exercise catalog with muscle-group mappings and volume factors."""
    with database.get_connection(DB_PATH) as conn:
        rows = conn.execute(
            """SELECT e.name, e.equipment, mg.name AS muscle, em.role
               FROM exercises e
               LEFT JOIN exercise_muscles em ON em.exercise_id = e.id
               LEFT JOIN muscle_groups mg    ON mg.id = em.muscle_group_id
               ORDER BY e.name, em.role"""
        ).fetchall()
    catalog: dict[str, dict] = {}
    for r in rows:
        entry = catalog.setdefault(
            r["name"], {"name": r["name"], "equipment": r["equipment"],
                        "primary": [], "secondary": []}
        )
        if r["muscle"]:
            entry[r["role"]].append(r["muscle"])
    return list(catalog.values())


@mcp.resource("ironinsight://recent-sessions")
def recent_sessions() -> list[dict]:
    """The last 10 logged sessions (date, split day, set count, notes)."""
    with database.get_connection(DB_PATH) as conn:
        rows = conn.execute(
            """SELECT s.date, s.split_day, s.notes, COUNT(st.id) AS total_sets
               FROM sessions s LEFT JOIN sets st ON st.session_id = s.id
               GROUP BY s.id ORDER BY s.date DESC LIMIT 10"""
        ).fetchall()
    return [dict(r) for r in rows]


if __name__ == "__main__":
    database.init_db(DB_PATH)  # idempotent: creates schema + catalog if missing
    mcp.run()  # stdio transport by default
