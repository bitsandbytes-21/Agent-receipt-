"""Append-only, hash-chained ledger of agent actions.

Nothing in here ever UPDATEs a step. An undo is a new step that points back at
the step it reverses, which is why the chain stays verifiable: the bytes that
were hashed are the bytes that are still on disk.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
import uuid
from typing import Any

DB_PATH = os.environ.get("RECEIPT_DB", "data/receipt.db")
_write_lock = threading.Lock()

GENESIS = "0" * 64

# Fields covered by the hash. Everything else on a step row is derived or
# presentational, so adding a column later does not invalidate old receipts.
_HASHED = (
    "run_id", "workspace_id", "seq", "kind", "tool", "args_json", "result_json",
    "status", "reason", "risk", "undo_kind", "entity", "undoes_step",
    "started_at", "duration_ms", "gate",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS workspaces (
    id          TEXT PRIMARY KEY,
    created_at  REAL NOT NULL,
    live_runs   INTEGER NOT NULL DEFAULT 0,
    seeded      INTEGER NOT NULL DEFAULT 0,
    gate        TEXT NOT NULL DEFAULT 'risky'   -- all | risky | none
);

CREATE TABLE IF NOT EXISTS runs (
    id            TEXT PRIMARY KEY,
    workspace_id  TEXT NOT NULL,
    task          TEXT NOT NULL,
    model         TEXT,
    mode          TEXT NOT NULL DEFAULT 'live',
    status        TEXT NOT NULL,
    started_at    REAL NOT NULL,
    ended_at      REAL,
    in_tokens     INTEGER NOT NULL DEFAULT 0,
    out_tokens    INTEGER NOT NULL DEFAULT 0,
    cost_usd      REAL NOT NULL DEFAULT 0.0,
    summary       TEXT,
    error         TEXT,
    pending_json  TEXT NOT NULL DEFAULT '[]',   -- queued calls not yet run
    gate          TEXT NOT NULL DEFAULT 'risky'
);

CREATE TABLE IF NOT EXISTS steps (
    id                TEXT PRIMARY KEY,
    run_id            TEXT NOT NULL,
    workspace_id      TEXT NOT NULL,
    seq               INTEGER NOT NULL,
    kind              TEXT NOT NULL,          -- tool | undo | note
    tool              TEXT NOT NULL,
    args_json         TEXT NOT NULL,
    result_json       TEXT NOT NULL,
    status            TEXT NOT NULL,          -- ok | error | blocked
    reason            TEXT NOT NULL DEFAULT '',
    risk              TEXT NOT NULL DEFAULT 'low',
    undo_kind         TEXT NOT NULL DEFAULT 'irreversible',
    entity            TEXT NOT NULL DEFAULT '',
    gate              TEXT NOT NULL DEFAULT '',  -- '' | auto | approved | denied
    undo_payload_json TEXT NOT NULL DEFAULT 'null',
    undoes_step       TEXT,
    started_at        REAL NOT NULL,
    duration_ms       INTEGER NOT NULL DEFAULT 0,
    in_tokens         INTEGER NOT NULL DEFAULT 0,
    out_tokens        INTEGER NOT NULL DEFAULT 0,
    cost_usd          REAL NOT NULL DEFAULT 0.0,
    prev_hash         TEXT NOT NULL,
    hash              TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS steps_ws_seq ON steps (workspace_id, seq);
CREATE INDEX IF NOT EXISTS steps_run    ON steps (run_id, seq);
"""


def canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


def connect() -> sqlite3.Connection:
    d = os.path.dirname(DB_PATH)
    if d:
        os.makedirs(d, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


# Columns added after the first release. The demo database is disposable, but a
# developer's local copy should survive a pull.
_MIGRATIONS = (
    ("workspaces", "gate", "TEXT NOT NULL DEFAULT 'risky'"),
    ("runs", "pending_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("runs", "gate", "TEXT NOT NULL DEFAULT 'risky'"),
    ("steps", "gate", "TEXT NOT NULL DEFAULT ''"),
)


def init_db(conn: sqlite3.Connection) -> None:
    with _write_lock:
        conn.executescript(SCHEMA)
        for table, column, decl in _MIGRATIONS:
            cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
            if column not in cols:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
        conn.commit()


def step_hash(row: dict, prev_hash: str) -> str:
    material = {k: row.get(k) for k in _HASHED}
    material["prev_hash"] = prev_hash
    return hashlib.sha256(canonical(material).encode()).hexdigest()


# --------------------------------------------------------------------------- #
# writes
# --------------------------------------------------------------------------- #

def new_run(conn, workspace_id: str, task: str, model: str, mode: str = "live",
            pending: Any = None, gate: str = "none") -> str:
    run_id = uuid.uuid4().hex[:12]
    with _write_lock:
        conn.execute(
            "INSERT INTO runs (id, workspace_id, task, model, mode, status,"
            " started_at, pending_json, gate) VALUES (?,?,?,?,?,?,?,?,?)",
            (run_id, workspace_id, task, model, mode, "running", time.time(),
             canonical(pending or []), gate),
        )
        conn.commit()
    return run_id


def set_pending(conn, run_id: str, pending: list, status: str) -> None:
    with _write_lock:
        conn.execute("UPDATE runs SET pending_json=?, status=? WHERE id=?",
                     (canonical(pending), status, run_id))
        conn.commit()


def get_pending(conn, run_id: str) -> list:
    r = conn.execute("SELECT pending_json FROM runs WHERE id=?", (run_id,)).fetchone()
    return json.loads(r["pending_json"] or "[]") if r else []


def set_gate(conn, workspace_id: str, gate: str) -> None:
    with _write_lock:
        conn.execute("UPDATE workspaces SET gate=? WHERE id=?", (gate, workspace_id))
        conn.commit()


def get_gate(conn, workspace_id: str) -> str:
    r = conn.execute("SELECT gate FROM workspaces WHERE id=?", (workspace_id,)).fetchone()
    return (r["gate"] if r else "risky") or "risky"


def finish_run(conn, run_id: str, status: str, summary: str = "",
               error: str = "", in_tokens: int = 0, out_tokens: int = 0,
               cost_usd: float = 0.0) -> None:
    with _write_lock:
        conn.execute(
            "UPDATE runs SET status=?, ended_at=?, summary=?, error=?,"
            " in_tokens=?, out_tokens=?, cost_usd=? WHERE id=?",
            (status, time.time(), summary, error, in_tokens, out_tokens, cost_usd, run_id),
        )
        conn.commit()


def append_step(conn, *, run_id: str, workspace_id: str, kind: str, tool: str,
                args: Any, result: Any, status: str, reason: str = "",
                risk: str = "low", undo_kind: str = "irreversible",
                entity: str = "", gate: str = "", undo_payload: Any = None,
                undoes_step: str | None = None, started_at: float | None = None,
                duration_ms: int = 0, in_tokens: int = 0, out_tokens: int = 0,
                cost_usd: float = 0.0) -> dict:
    """Append one immutable line item. Returns the stored row as a dict."""
    row = {
        "id": uuid.uuid4().hex[:12],
        "run_id": run_id,
        "workspace_id": workspace_id,
        "kind": kind,
        "tool": tool,
        "args_json": canonical(args),
        "result_json": canonical(result),
        "status": status,
        "reason": reason or "",
        "risk": risk,
        "undo_kind": undo_kind,
        "entity": entity or "",
        "gate": gate or "",
        "undo_payload_json": canonical(undo_payload),
        "undoes_step": undoes_step,
        "started_at": started_at if started_at is not None else time.time(),
        "duration_ms": duration_ms,
        "in_tokens": in_tokens,
        "out_tokens": out_tokens,
        "cost_usd": cost_usd,
    }
    with _write_lock:
        cur = conn.execute(
            "SELECT seq, hash FROM steps WHERE workspace_id=? ORDER BY seq DESC LIMIT 1",
            (workspace_id,),
        ).fetchone()
        row["seq"] = (cur["seq"] + 1) if cur else 1
        row["prev_hash"] = cur["hash"] if cur else GENESIS
        row["hash"] = step_hash(row, row["prev_hash"])
        cols = ",".join(row)
        conn.execute(
            f"INSERT INTO steps ({cols}) VALUES ({','.join('?' * len(row))})",
            tuple(row.values()),
        )
        conn.commit()
    return row


# --------------------------------------------------------------------------- #
# reads
# --------------------------------------------------------------------------- #

def get_run(conn, run_id: str) -> dict | None:
    r = conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
    return dict(r) if r else None

def steps_for_run(conn, run_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM steps WHERE run_id=? ORDER BY seq", (run_id,)
    ).fetchall()
    return [dict(r) for r in rows]

def steps_for_workspace(conn, workspace_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM steps WHERE workspace_id=? ORDER BY seq", (workspace_id,)
    ).fetchall()
    return [dict(r) for r in rows]

def get_step(conn, step_id: str) -> dict | None:
    r = conn.execute("SELECT * FROM steps WHERE id=?", (step_id,)).fetchone()
    return dict(r) if r else None

def undo_map(conn, workspace_id: str) -> dict[str, str]:
    """step_id -> id of the undo step that reversed it (derived, never stored)."""
    rows = conn.execute(
        "SELECT id, undoes_step FROM steps WHERE workspace_id=? AND undoes_step IS NOT NULL",
        (workspace_id,),
    ).fetchall()
    return {r["undoes_step"]: r["id"] for r in rows}


def verify_chain(conn, workspace_id: str) -> dict:
    """Recompute every hash. Returns the first break, if any."""
    rows = steps_for_workspace(conn, workspace_id)
    prev = GENESIS
    for row in rows:
        if row["prev_hash"] != prev:
            return {"ok": False, "broken_at": row["seq"], "step_id": row["id"],
                    "detail": "prev_hash does not match the preceding step"}
        if step_hash(row, prev) != row["hash"]:
            return {"ok": False, "broken_at": row["seq"], "step_id": row["id"],
                    "detail": "line item contents no longer match their signature"}
        prev = row["hash"]
    return {"ok": True, "verified": len(rows), "head": prev[:16]}
