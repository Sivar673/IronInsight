# Iron Insight MCP

A local [FastMCP](https://gofastmcp.com) server that lets AI assistants log,
query, and interpret your SQLite workout journal — built around a 6-day Arnold
split (Chest/Back, Shoulders/Arms, Legs ×2) with competitive hypertrophy and
strength goals in mind.

## Layout

| File | Responsibility |
|---|---|
| `database.py` | SQLite schema, seed exercise catalog, insert helpers |
| `analytics.py` | pandas pipelines: weekly volume, e1RM trends, overload deltas |
| `mcp_server.py` | FastMCP server, Pydantic-validated tools & resources |

## Setup

```bash
cd ~/IronInsight
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Create the database + exercise catalog
python database.py

# Optional: seed 16 weeks of realistic demo data to try the analytics
python database.py --demo
```

## Run the server

```bash
python mcp_server.py            # stdio transport
# or
fastmcp run mcp_server.py:mcp
```

### Register with Claude Code

```bash
claude mcp add iron-insight -- ~/IronInsight/.venv/bin/python ~/IronInsight/mcp_server.py
```

### Register with Claude Desktop (`claude_desktop_config.json`)

```json
{
  "mcpServers": {
    "iron-insight": {
      "command": "/Users/rithish/IronInsight/.venv/bin/python",
      "args": ["/Users/rithish/IronInsight/mcp_server.py"],
      "env": { "IRON_INSIGHT_DB": "/Users/rithish/IronInsight/iron_insight.db" }
    }
  }
}
```

## Tools

- **`log_workout_session`** — insert a session with sets/reps/weight/RPE.
  Re-logging the same date + split day appends sets, so you can log mid-workout.
- **`get_weekly_volume_metrics`** — weekly tonnage + fractional hard-set counts
  per muscle group, flagged against MEV (8) / MRV (22) set landmarks.
- **`analyze_strength_trend`** — RPE-adjusted Epley e1RM curve per exercise,
  90-day trend slope, and projected date for a goal (e.g. `target_1rm=315`).
- **`get_progressive_overload_deltas`** — month-over-month % change in best
  e1RM, top-set weight, and tonnage.

Resources: `ironinsight://exercises` (catalog + muscle mappings) and
`ironinsight://recent-sessions` (last 10 sessions).

## Sports-science conventions

- **Fractional volume counting** — primary movers get 1.0× credit, secondary
  movers 0.5× (incline bench: 1.0 chest, 0.5 front delts, 0.5 triceps).
- **RPE-adjusted e1RM** — reps-in-reserve (10 − RPE) are added to performed
  reps before the Epley estimate, capped at 12 effective reps.
- Weights in **lbs**; RPE on the **6–10 scale** in 0.5 steps; warmups are
  stored but excluded from all analytics.
