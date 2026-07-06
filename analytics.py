"""
Iron Insight MCP — pandas analytics pipelines.

Three pipelines transform raw set logs into coaching-grade insights:

1. weekly_volume_report      — tonnage + fractional hard-set counts per
                               muscle group per ISO week, benchmarked against
                               hypertrophy volume landmarks (MEV/MRV).
2. strength_trend_report     — RPE-adjusted e1RM curve for one exercise,
                               linear trend, and projection toward a goal
                               (e.g. a 315 lb bench press).
3. progressive_overload_report — month-over-month deltas in best e1RM,
                               top-set weight, and volume.

All functions take an open sqlite3 connection and return plain dicts/lists
so the MCP layer can serialize them directly to JSON.
"""

from __future__ import annotations

import sqlite3
from typing import Optional

import numpy as np
import pandas as pd

# Volume credit multipliers for fractional set counting.
ROLE_FACTOR = {"primary": 1.0, "secondary": 0.5}

# Weekly hard-set landmarks per muscle group (working sets, fractional).
# Loosely based on Israetel et al. volume landmark ranges.
MEV_SETS = 8    # minimum effective volume — below this, stimulus is suspect
MRV_SETS = 22   # maximum recoverable volume — above this, overtraining risk

_BASE_QUERY = """
SELECT
    s.date,
    s.split_day,
    e.id            AS exercise_id,
    e.name          AS exercise,
    st.set_number,
    st.reps,
    st.weight,
    st.rpe,
    st.is_warmup
FROM sets st
JOIN sessions  s ON s.id = st.session_id
JOIN exercises e ON e.id = st.exercise_id
"""


def load_sets(conn: sqlite3.Connection) -> pd.DataFrame:
    """Load every logged set as a tidy DataFrame with a datetime index column."""
    df = pd.read_sql_query(_BASE_QUERY, conn, parse_dates=["date"])
    return df


def load_muscle_map(conn: sqlite3.Connection) -> pd.DataFrame:
    """Exercise -> muscle group mapping with fractional volume factors."""
    df = pd.read_sql_query(
        """SELECT em.exercise_id, mg.name AS muscle_group, em.role
           FROM exercise_muscles em
           JOIN muscle_groups mg ON mg.id = em.muscle_group_id""",
        conn,
    )
    df["factor"] = df["role"].map(ROLE_FACTOR)
    return df


# ---------------------------------------------------------------------------
# 1RM estimation
# ---------------------------------------------------------------------------

def estimate_e1rm(weight: pd.Series, reps: pd.Series, rpe: pd.Series) -> pd.Series:
    """Epley e1RM with RPE adjustment.

    When RPE is logged, reps-in-reserve (10 - RPE) are added to performed
    reps so a submaximal top set still yields an honest ceiling estimate:
    e.g. 275 x 3 @ RPE 8 is treated as a potential 5-rep set.
    Epley loses accuracy past ~12 effective reps, so we cap there.
    """
    rir = (10.0 - rpe).clip(lower=0).fillna(0)
    effective_reps = (reps + rir).clip(upper=12)
    return weight * (1 + effective_reps / 30.0)


# ---------------------------------------------------------------------------
# Pipeline 1 — weekly volume per muscle group
# ---------------------------------------------------------------------------

def weekly_volume_report(conn: sqlite3.Connection, weeks: int = 8) -> dict:
    """Tonnage and fractional hard-set counts per muscle group per ISO week.

    A 'hard set' is any non-warmup set (RPE >= 6 or unrated). Tonnage and
    sets are split across muscle groups using primary/secondary factors.
    """
    df = load_sets(conn)
    if df.empty:
        return {"weeks": [], "message": "No training data logged yet."}

    work = df[df["is_warmup"] == 0].copy()
    work["tonnage"] = work["weight"] * work["reps"]

    iso = work["date"].dt.isocalendar()
    work["week"] = (
        iso["year"].astype(str) + "-W" + iso["week"].astype(str).str.zfill(2)
    )
    work["week_start"] = work["date"] - pd.to_timedelta(
        work["date"].dt.dayofweek, unit="D"
    )

    # Explode each set across its muscle groups with fractional credit.
    muscles = load_muscle_map(conn)
    merged = work.merge(muscles, on="exercise_id", how="inner")
    merged["frac_sets"] = merged["factor"]
    merged["frac_tonnage"] = merged["tonnage"] * merged["factor"]

    grouped = (
        merged.groupby(["week", "week_start", "muscle_group"])
        .agg(
            hard_sets=("frac_sets", "sum"),
            tonnage_lbs=("frac_tonnage", "sum"),
            avg_rpe=("rpe", "mean"),
        )
        .reset_index()
        .sort_values(["week_start", "muscle_group"])
    )

    # Keep only the most recent N weeks.
    recent_weeks = grouped["week"].drop_duplicates().tail(weeks)
    grouped = grouped[grouped["week"].isin(recent_weeks)]

    def classify(sets: float) -> str:
        if sets < MEV_SETS:
            return "below_MEV — likely insufficient stimulus"
        if sets > MRV_SETS:
            return "above_MRV — overtraining risk, consider a deload"
        return "productive_range"

    weeks_out = []
    for week, chunk in grouped.groupby("week", sort=True):
        weeks_out.append({
            "week": week,
            "week_start": chunk["week_start"].iloc[0].date().isoformat(),
            "muscle_groups": [
                {
                    "muscle_group": r.muscle_group,
                    "hard_sets": round(r.hard_sets, 1),
                    "tonnage_lbs": round(r.tonnage_lbs),
                    "avg_rpe": round(r.avg_rpe, 1) if pd.notna(r.avg_rpe) else None,
                    "status": classify(r.hard_sets),
                }
                for r in chunk.itertuples()
            ],
        })
    return {
        "landmarks": {"MEV_hard_sets": MEV_SETS, "MRV_hard_sets": MRV_SETS},
        "note": "Sets/tonnage use fractional counting: primary mover 1.0x, secondary 0.5x.",
        "weeks": weeks_out,
    }


# ---------------------------------------------------------------------------
# Pipeline 2 — strength progression for one exercise
# ---------------------------------------------------------------------------

def strength_trend_report(
    conn: sqlite3.Connection,
    exercise: str,
    target_1rm: Optional[float] = None,
) -> dict:
    """e1RM history, linear trend, and (optionally) projection to a goal."""
    df = load_sets(conn)
    if df.empty:
        return {"error": "No training data logged yet."}

    mask = (df["exercise"].str.lower() == exercise.lower()) & (df["is_warmup"] == 0)
    ex = df[mask].copy()
    if ex.empty:
        known = sorted(df["exercise"].unique().tolist())
        return {"error": f"No sets found for '{exercise}'.", "known_exercises": known}

    ex["e1rm"] = estimate_e1rm(ex["weight"], ex["reps"], ex["rpe"])

    # Best estimated single per training day = the progression curve.
    daily = (
        ex.sort_values("e1rm", ascending=False)
        .groupby(ex["date"].dt.date, sort=True)
        .first()
        .reset_index(names="day")
        .sort_values("day")
    )

    history = [
        {
            "date": str(r.day),
            "e1rm_lbs": round(r.e1rm, 1),
            "top_set": f"{r.weight:g} lbs x {r.reps}"
                       + (f" @ RPE {r.rpe:g}" if pd.notna(r.rpe) else ""),
        }
        for r in daily.itertuples()
    ]

    best = daily.loc[daily["e1rm"].idxmax()]
    current = daily.iloc[-1]

    report: dict = {
        "exercise": ex["exercise"].iloc[0],
        "sessions_analyzed": len(daily),
        "current_e1rm_lbs": round(current["e1rm"], 1),
        "all_time_best_e1rm_lbs": round(best["e1rm"], 1),
        "all_time_best_date": str(best["day"]),
        "history": history,
    }

    # Linear trend over the last 90 days of data (needs >= 3 points).
    recent = daily[daily["date"] >= daily["date"].max() - pd.Timedelta(days=90)]
    if len(recent) >= 3:
        x = recent["date"].map(pd.Timestamp.toordinal).to_numpy(dtype=float)
        y = recent["e1rm"].to_numpy(dtype=float)
        slope_per_day, intercept = np.polyfit(x, y, 1)
        slope_per_week = slope_per_day * 7
        report["trend"] = {
            "window_days": 90,
            "slope_lbs_per_week": round(slope_per_week, 2),
            "direction": (
                "gaining" if slope_per_week > 0.25
                else "losing" if slope_per_week < -0.25
                else "plateau"
            ),
        }
        if target_1rm:
            gap = target_1rm - current["e1rm"]
            goal = {
                "target_1rm_lbs": target_1rm,
                "gap_lbs": round(gap, 1),
                "percent_complete": round(100 * current["e1rm"] / target_1rm, 1),
            }
            if gap <= 0:
                goal["status"] = "Target already within estimated capacity — test it."
            elif slope_per_day > 0:
                days_to_goal = gap / slope_per_day
                eta = current["date"] + pd.Timedelta(days=days_to_goal)
                goal["projected_date"] = eta.date().isoformat()
                goal["status"] = (
                    f"On current trend (+{slope_per_week:.1f} lbs/week), "
                    f"projected to hit {target_1rm:g} around {eta.date().isoformat()}."
                )
            else:
                goal["status"] = (
                    "Trend is flat/negative over the last 90 days — "
                    "no projection possible. Review recovery, volume, and specificity."
                )
            report["goal"] = goal
    elif target_1rm:
        report["goal"] = {
            "target_1rm_lbs": target_1rm,
            "percent_complete": round(100 * current["e1rm"] / target_1rm, 1),
            "status": "Need at least 3 sessions in the last 90 days to project a date.",
        }

    return report


# ---------------------------------------------------------------------------
# Pipeline 3 — month-over-month progressive overload deltas
# ---------------------------------------------------------------------------

def progressive_overload_report(
    conn: sqlite3.Connection,
    exercise: Optional[str] = None,
    months: int = 6,
) -> dict:
    """Month-over-month deltas in best e1RM, top-set weight, and tonnage.

    With `exercise=None`, reports whole-program tonnage/sets per month;
    with an exercise, adds rep-max metrics for that lift.
    """
    df = load_sets(conn)
    if df.empty:
        return {"months": [], "message": "No training data logged yet."}

    work = df[df["is_warmup"] == 0].copy()
    if exercise:
        work = work[work["exercise"].str.lower() == exercise.lower()]
        if work.empty:
            return {"error": f"No sets found for '{exercise}'."}

    work["tonnage"] = work["weight"] * work["reps"]
    work["e1rm"] = estimate_e1rm(work["weight"], work["reps"], work["rpe"])
    work["month"] = work["date"].dt.to_period("M")

    monthly = (
        work.groupby("month")
        .agg(
            best_e1rm=("e1rm", "max"),
            top_set_weight=("weight", "max"),
            total_tonnage=("tonnage", "sum"),
            total_sets=("reps", "count"),
            avg_rpe=("rpe", "mean"),
        )
        .sort_index()
        .tail(months)
    )

    # Percent deltas vs. previous month — the progressive-overload signal.
    deltas = monthly[["best_e1rm", "top_set_weight", "total_tonnage"]].pct_change() * 100

    months_out = []
    for period, row in monthly.iterrows():
        d = deltas.loc[period]
        months_out.append({
            "month": str(period),
            "best_e1rm_lbs": round(row["best_e1rm"], 1),
            "top_set_weight_lbs": row["top_set_weight"],
            "total_tonnage_lbs": round(row["total_tonnage"]),
            "total_sets": int(row["total_sets"]),
            "avg_rpe": round(row["avg_rpe"], 1) if pd.notna(row["avg_rpe"]) else None,
            "delta_vs_prev_month_pct": {
                "e1rm": round(d["best_e1rm"], 1) if pd.notna(d["best_e1rm"]) else None,
                "top_set_weight": round(d["top_set_weight"], 1)
                                  if pd.notna(d["top_set_weight"]) else None,
                "tonnage": round(d["total_tonnage"], 1)
                           if pd.notna(d["total_tonnage"]) else None,
            },
        })

    return {
        "scope": exercise or "all exercises",
        "note": "Positive e1rm/top-set deltas with stable RPE = successful "
                "progressive overload. Rising tonnage with rising RPE and flat "
                "e1rm suggests junk volume.",
        "months": months_out,
    }
