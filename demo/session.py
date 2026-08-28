"""Staged runs: the human is a gatekeeper, not just a cleanup crew.

A run holds a queue of tool calls and executes them one at a time. When the next
call crosses the workspace's approval threshold, the run stops and waits for a
person. Nothing about this needs a model: the queue comes from a recorded run, so
the approval experience works with no API key at all.

Every human decision — approve, deny, sign off — becomes its own immutable line
on the receipt, for the same reason undos do: the record should show who decided
what, not just what happened.
"""
from __future__ import annotations

import json
import time

from demo import golden
from demo.world import Ctx, reset_workspace
from receipt import ledger
from receipt.wrap import REGISTRY, execute

GATES = ("all", "risky", "none")

GATE_LABEL = {
    "all": "Every action",
    "risky": "Risky actions only",
    "none": "Nothing — run unattended",
}

GATE_BLURB = {
    "all": "You are asked before every single call, including lookups.",
    "risky": "You are asked before anything high-risk, irreversible, or that "
             "cannot be cleanly undone.",
    "none": "The agent runs start to finish; you review afterwards.",
}


def needs_approval(gate: str, tool: str) -> bool:
    spec = REGISTRY.get(tool)
    if spec is None:
        return True                      # unknown tool: always ask
    if gate == "none":
        return False
    if gate == "all":
        return True                      # lookups included, as advertised
    return spec.risk == "high" or spec.undo_kind in ("irreversible", "compensable")


def _apply_cost(conn, step_id: str, call: dict) -> None:
    with ledger._write_lock:
        conn.execute(
            "UPDATE steps SET cost_usd=?, in_tokens=?, out_tokens=? WHERE id=?",
            (float(call.get("cost_usd", 0.0)), int(call.get("in_tokens", 0)),
             int(call.get("out_tokens", 0)), step_id),
        )
        conn.commit()


def _run_one(conn, ctx: Ctx, run_id: str, call: dict, gate_mark: str) -> dict:
    step = execute(conn, ctx, run_id=run_id, tool_name=call["tool"],
                   args=call["args"], gate=gate_mark)
    _apply_cost(conn, step["id"], call)
    return step


def proposed(conn, run_id: str) -> dict | None:
    """The call at the head of the queue, dressed for the approval prompt."""
    pending = ledger.get_pending(conn, run_id)
    if not pending:
        return None
    call = pending[0]
    spec = REGISTRY.get(call["tool"])
    args = dict(call.get("args", {}))
    return {
        "tool": call["tool"],
        "reason": args.pop("reason", ""),
        "args": args,
        "risk": spec.risk if spec else "high",
        "undo_kind": spec.undo_kind if spec else "irreversible",
        "description": spec.description if spec else "",
        "remaining": len(pending),
    }


def _finish(conn, run_id: str) -> None:
    steps = ledger.steps_for_run(conn, run_id)
    denied = [s for s in steps if s["kind"] == "denied"]
    try:
        summary = golden.read_file().get("summary", "")
    except (OSError, ValueError):
        summary = ""
    if denied:
        names = ", ".join(f"#{s['seq']} {s['tool']}" for s in denied)
        summary = (f"You denied {names}, so the agent's plan was not carried out "
                   f"in full. Its original intent was: {summary}")
    ledger.finish_run(
        conn, run_id, "completed", summary=summary,
        in_tokens=sum(s["in_tokens"] for s in steps),
        out_tokens=sum(s["out_tokens"] for s in steps),
        cost_usd=sum(s["cost_usd"] for s in steps),
    )


def advance(conn, ctx: Ctx, run_id: str) -> str:
    """Run queued calls until one needs a human or the queue empties."""
    run = ledger.get_run(conn, run_id)
    if run is None:
        return "missing"
    gate = run["gate"] or "risky"
    pending = ledger.get_pending(conn, run_id)

    while pending:
        if needs_approval(gate, pending[0]["tool"]):
            ledger.set_pending(conn, run_id, pending, "awaiting_approval")
            return "awaiting_approval"
        call = pending.pop(0)
        _run_one(conn, ctx, run_id, call, gate_mark="auto")
        ledger.set_pending(conn, run_id, pending, "running")

    ledger.set_pending(conn, run_id, [], "running")
    _finish(conn, run_id)
    return "completed"


def start(conn, ctx: Ctx, gate: str | None = None) -> str | None:
    """Give the visitor a fresh staged run of the recorded task."""
    try:
        data = golden.read_file()
    except (OSError, ValueError):
        return None
    gate = gate if gate in GATES else ledger.get_gate(conn, ctx.workspace_id)
    reset_workspace(conn, ctx.workspace_id)
    ledger.set_gate(conn, ctx.workspace_id, gate)
    run_id = ledger.new_run(conn, ctx.workspace_id, data["task"],
                            data.get("model", "unknown"), mode="replay",
                            pending=data["calls"], gate=gate)
    advance(conn, ctx, run_id)
    return run_id


def approve(conn, ctx: Ctx, run_id: str) -> str:
    pending = ledger.get_pending(conn, run_id)
    if not pending:
        return "nothing_pending"
    call = pending.pop(0)
    _run_one(conn, ctx, run_id, call, gate_mark="approved")
    ledger.set_pending(conn, run_id, pending, "running")
    return advance(conn, ctx, run_id)


def deny(conn, ctx: Ctx, run_id: str, note: str = "") -> str:
    pending = ledger.get_pending(conn, run_id)
    if not pending:
        return "nothing_pending"
    call = pending.pop(0)
    spec = REGISTRY.get(call["tool"])
    args = dict(call.get("args", {}))
    agent_reason = args.pop("reason", "")

    # A refusal is a fact about the run and belongs on the receipt, together with
    # what the agent wanted to do and the reason it gave for wanting to.
    ledger.append_step(
        conn, run_id=run_id, workspace_id=ctx.workspace_id, kind="denied",
        tool=call["tool"], args=args,
        result={"denied_by": "the reviewer",
                "note": note.strip() or "No note given.",
                "agent_intended": agent_reason},
        status="blocked", reason=agent_reason,
        risk=spec.risk if spec else "high", undo_kind="read_only",
        gate="denied", started_at=time.time(),
    )
    ledger.set_pending(conn, run_id, pending, "running")
    return advance(conn, ctx, run_id)


def signoff(conn, ctx: Ctx, run_id: str, note: str = "") -> str:
    """The reviewer's verdict on a finished receipt."""
    run = ledger.get_run(conn, run_id)
    if run is None:
        return "missing"
    if ledger.get_pending(conn, run_id):
        return "still_pending"
    if signature(conn, run_id):
        return "already_signed"

    steps = ledger.steps_for_run(conn, run_id)
    counted = [s for s in steps if s["kind"] in ("tool", "denied")]
    reversed_n = len([s for s in steps if s["kind"] == "undo"])
    ledger.append_step(
        conn, run_id=run_id, workspace_id=ctx.workspace_id, kind="signoff",
        tool="human_review",
        args={"lines_reviewed": len(counted)},
        result={"verdict": "approved", "lines_reviewed": len(counted),
                "actions_reversed": reversed_n,
                "note": note.strip() or "No note given."},
        status="ok", reason=note.strip() or "Reviewed the receipt and accept it.",
        risk="low", undo_kind="read_only", gate="approved",
        started_at=time.time(),
    )
    return "signed"


def signature(conn, run_id: str) -> dict | None:
    r = conn.execute("SELECT * FROM steps WHERE run_id=? AND kind='signoff'"
                     " ORDER BY seq DESC LIMIT 1", (run_id,)).fetchone()
    if r is None:
        return None
    row = dict(r)
    row["result"] = json.loads(row["result_json"])
    return row
