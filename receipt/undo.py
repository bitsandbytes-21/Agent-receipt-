"""The return counter.

Reversing an action is not a delete - it is a new line item that references the
one it reverses. The receipt keeps growing; history is never rewritten.
"""
from __future__ import annotations

import json
import time

from receipt import ledger
from receipt.wrap import REGISTRY

# What the human sees for each class of action.
KIND_BLURB = {
    "reversible": "Exact inverse available",
    "compensable": "Cannot be un-done, only offset",
    "irreversible": "Cannot be taken back",
    "read_only": "Read-only - nothing changed",
}


class UndoBlocked(Exception):
    pass


def _later_dependents(conn, step: dict, undone: dict) -> list[dict]:
    """Steps after this one that touched the same entity and still stand.

    This is the guard that stops you refunding an invoice, applying a credit
    against it, and then reversing the refund out from under the credit.
    """
    if not step["entity"]:
        return []
    rows = conn.execute(
        "SELECT * FROM steps WHERE workspace_id=? AND seq>? AND entity=?"
        " AND status='ok' AND kind='tool' ORDER BY seq",
        (step["workspace_id"], step["seq"], step["entity"]),
    ).fetchall()
    return [dict(r) for r in rows if r["id"] not in undone]


def undo_list(conn, run_id: str) -> list[dict]:
    """Every step of a run, annotated with whether it can still be returned."""
    steps = ledger.steps_for_run(conn, run_id)
    if not steps:
        return []
    undone = ledger.undo_map(conn, steps[0]["workspace_id"])
    seq_of = {s["id"]: s["seq"] for s in steps}
    out = []
    for s in steps:
        spec = REGISTRY.get(s["tool"])
        item = dict(s)
        item["undo_label"] = spec.undo_label if spec else "Reverse"
        item["undo_blurb"] = KIND_BLURB.get(s["undo_kind"], "")
        item["blocked_by"] = None
        item["undone_by_seq"] = seq_of.get(undone.get(s["id"]))
        item["undoes_seq"] = seq_of.get(s["undoes_step"]) if s["undoes_step"] else None

        if s["kind"] in ("undo", "denied", "signoff"):
            item["undo_state"] = "is_" + s["kind"]
        elif s["status"] != "ok":
            item["undo_state"] = "nothing_to_undo"
        elif s["id"] in undone:
            item["undo_state"] = "undone"
        elif s["undo_kind"] == "read_only":
            item["undo_state"] = "nothing_to_undo"
        elif s["undo_kind"] == "irreversible":
            item["undo_state"] = "irreversible"
        else:
            deps = _later_dependents(conn, s, undone)
            if deps:
                item["undo_state"] = "blocked"
                item["blocked_by"] = {"seq": deps[0]["seq"], "tool": deps[0]["tool"]}
            else:
                item["undo_state"] = "available"
        out.append(item)
    return out


def undo_step(conn, ctx, step_id: str, actor: str = "human") -> dict:
    """Reverse one step. Raises UndoBlocked with a human-readable reason."""
    step = ledger.get_step(conn, step_id)
    if step is None or step["workspace_id"] != ctx.workspace_id:
        raise UndoBlocked("No such line item on this receipt.")
    if step["kind"] == "undo":
        raise UndoBlocked("That line item is itself a reversal.")
    if step["status"] != "ok":
        raise UndoBlocked("That action failed, so nothing happened to reverse.")

    undone = ledger.undo_map(conn, ctx.workspace_id)
    if step["id"] in undone:
        raise UndoBlocked("Already returned earlier on this receipt.")

    spec = REGISTRY.get(step["tool"])
    if spec is None or spec.undo is None or step["undo_kind"] in ("irreversible", "read_only"):
        raise UndoBlocked(
            f"{step['tool']} is {step['undo_kind']} - {KIND_BLURB.get(step['undo_kind'], '')}."
        )

    deps = _later_dependents(conn, step, undone)
    if deps:
        raise UndoBlocked(
            f"Step #{deps[0]['seq']} ({deps[0]['tool']}) depends on this one. "
            f"Return #{deps[0]['seq']} first."
        )

    payload = json.loads(step["undo_payload_json"] or "null") or {}
    started = time.time()
    try:
        detail = spec.undo(ctx, payload.get("args", {}), payload.get("result"),
                           payload.get("snapshot"))
        status, result = "ok", {"reversed_seq": step["seq"], "detail": detail}
    except Exception as exc:                       # noqa: BLE001
        status, result = "error", {"error": f"{type(exc).__name__}: {exc}"}

    verb = "Reversed" if spec.undo_kind == "reversible" else "Offset"
    return ledger.append_step(
        conn, run_id=step["run_id"], workspace_id=ctx.workspace_id, kind="undo",
        tool=step["tool"], args={"step_id": step_id, "actor": actor},
        result=result, status=status,
        reason=f"{verb} step #{step['seq']} ({step['tool']}) at the request of {actor}.",
        risk=step["risk"], undo_kind="irreversible", entity=step["entity"],
        undoes_step=step_id, started_at=started,
        duration_ms=int((time.time() - started) * 1000),
    )
