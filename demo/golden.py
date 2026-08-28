"""The golden run: the receipt a judge sees the instant the page loads.

Stored as an ordered list of tool calls rather than as pre-baked rows, so
"loading" it means replaying it through the real tools against a freshly seeded
workspace. The world state and the receipt can therefore never drift apart, and
a visitor's copy is genuinely undoable without a single inference call.

Regenerate from a real model run with:  python scripts/record_golden.py
"""
from __future__ import annotations

import json
import os

from demo import tools as _tools  # noqa: F401 - registers the tools
from demo.world import Ctx, reset_workspace, seed_workspace
from receipt import ledger
from receipt.wrap import execute

GOLDEN_WS = "ws_golden"
GOLDEN_FILE = os.path.join(os.path.dirname(__file__), "golden.json")


def read_file() -> dict:
    with open(GOLDEN_FILE) as f:
        return json.load(f)


def write_file(data: dict) -> None:
    with open(GOLDEN_FILE, "w") as f:
        json.dump(data, f, indent=2)


def _replay(conn, ws: str, data: dict) -> str:
    """Run the recorded calls against workspace `ws` and return the new run id."""
    ctx = Ctx(conn=conn, workspace_id=ws)
    run_id = ledger.new_run(conn, ws, data["task"], data.get("model", "unknown"),
                            mode="replay")
    total_cost = 0.0
    total_out = 0
    for call in data["calls"]:
        step = execute(conn, ctx, run_id=run_id, tool_name=call["tool"],
                       args=call["args"])
        cost = float(call.get("cost_usd", 0.0))
        out = int(call.get("out_tokens", 0))
        total_cost += cost
        total_out += out
        with ledger._write_lock:
            conn.execute("UPDATE steps SET cost_usd=?, out_tokens=?, in_tokens=? WHERE id=?",
                         (cost, out, int(call.get("in_tokens", 0)), step["id"]))
            conn.commit()
    ledger.finish_run(conn, run_id, "completed", summary=data.get("summary", ""),
                      in_tokens=sum(int(c.get("in_tokens", 0)) for c in data["calls"]),
                      out_tokens=total_out, cost_usd=total_cost)
    return run_id


def ensure_loaded(conn) -> str | None:
    """Idempotently materialise the golden receipt. Returns its run id."""
    row = conn.execute(
        "SELECT id FROM runs WHERE workspace_id=? ORDER BY started_at LIMIT 1",
        (GOLDEN_WS,),
    ).fetchone()
    if row:
        return row["id"]
    try:
        data = read_file()
    except (OSError, ValueError):
        return None
    seed_workspace(conn, GOLDEN_WS)
    return _replay(conn, GOLDEN_WS, data)


def clone_into(conn, ws: str) -> str | None:
    """Give a visitor their own undoable copy of the golden run. No inference."""
    try:
        data = read_file()
    except (OSError, ValueError):
        return None
    reset_workspace(conn, ws)
    return _replay(conn, ws, data)
