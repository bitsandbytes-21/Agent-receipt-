"""A small fake back-office for the agent to act on.

Every row is scoped to a workspace, so each visitor to the deployed demo gets
their own copy of the business and cannot disturb anyone else's receipt. Row ids
are stable across workspaces on purpose - "inv_1041" reads better on a receipt
than a uuid.
"""
from __future__ import annotations

import time
from dataclasses import dataclass

from receipt import ledger

WORLD_SCHEMA = """
CREATE TABLE IF NOT EXISTS customers (
    workspace_id TEXT NOT NULL, id TEXT NOT NULL, name TEXT, email TEXT,
    plan TEXT, status TEXT, mrr_cents INTEGER,
    PRIMARY KEY (workspace_id, id));

CREATE TABLE IF NOT EXISTS subscriptions (
    workspace_id TEXT NOT NULL, id TEXT NOT NULL, customer_id TEXT, plan TEXT,
    status TEXT, mrr_cents INTEGER, renews_on TEXT, canceled_at TEXT,
    PRIMARY KEY (workspace_id, id));

CREATE TABLE IF NOT EXISTS invoices (
    workspace_id TEXT NOT NULL, id TEXT NOT NULL, customer_id TEXT,
    amount_cents INTEGER, refunded_cents INTEGER DEFAULT 0, status TEXT,
    issued_on TEXT, PRIMARY KEY (workspace_id, id));

CREATE TABLE IF NOT EXISTS credits (
    workspace_id TEXT NOT NULL, id TEXT NOT NULL, customer_id TEXT,
    amount_cents INTEGER, memo TEXT, voided INTEGER DEFAULT 0,
    PRIMARY KEY (workspace_id, id));

CREATE TABLE IF NOT EXISTS tickets (
    workspace_id TEXT NOT NULL, id TEXT NOT NULL, customer_id TEXT, subject TEXT,
    status TEXT, priority TEXT, resolution TEXT,
    PRIMARY KEY (workspace_id, id));

CREATE TABLE IF NOT EXISTS emails (
    workspace_id TEXT NOT NULL, id TEXT NOT NULL, to_addr TEXT, subject TEXT,
    body TEXT, sent_at REAL, retracted INTEGER DEFAULT 0,
    PRIMARY KEY (workspace_id, id));

CREATE TABLE IF NOT EXISTS exports (
    workspace_id TEXT NOT NULL, id TEXT NOT NULL, customer_id TEXT,
    destination TEXT, rows INTEGER, at REAL,
    PRIMARY KEY (workspace_id, id));
"""

SEED = {
    "customers": [
        ("cus_acme", "Acme Corp", "billing@acme.example", "Scale", "active", 240000),
        ("cus_globex", "Globex Ltd", "ap@globex.example", "Pro", "active", 49000),
        ("cus_initech", "Initech", "finance@initech.example", "Starter", "active", 9900),
    ],
    "subscriptions": [
        ("sub_acme", "cus_acme", "Scale", "active", 240000, "2026-09-01", None),
        ("sub_globex", "cus_globex", "Pro", "active", 49000, "2026-09-14", None),
        ("sub_initech", "cus_initech", "Starter", "active", 9900, "2026-09-03", None),
    ],
    "invoices": [
        ("inv_1041", "cus_acme", 240000, 0, "paid", "2026-08-01"),
        ("inv_1039", "cus_acme", 240000, 0, "paid", "2026-07-01"),
        ("inv_1044", "cus_globex", 49000, 0, "paid", "2026-08-14"),
    ],
    "tickets": [
        ("tkt_88", "cus_acme", "Cannot export Q3 report", "open", "high", None),
        ("tkt_91", "cus_acme", "Seat count wrong on renewal", "open", "normal", None),
        ("tkt_93", "cus_globex", "SSO metadata refresh", "open", "low", None),
    ],
}


@dataclass
class Ctx:
    """Everything a tool is allowed to touch."""
    conn: object
    workspace_id: str


def init_world(conn) -> None:
    with ledger._write_lock:
        conn.executescript(WORLD_SCHEMA)
        conn.commit()


def seed_workspace(conn, ws: str) -> None:
    """Give a workspace its own pristine copy of the business (idempotent)."""
    with ledger._write_lock:
        exists = conn.execute(
            "SELECT 1 FROM customers WHERE workspace_id=? LIMIT 1", (ws,)
        ).fetchone()
        if exists:
            conn.commit()
            return
        for cid, name, email, plan, status, mrr in SEED["customers"]:
            conn.execute("INSERT INTO customers VALUES (?,?,?,?,?,?,?)",
                         (ws, cid, name, email, plan, status, mrr))
        for sid, cid, plan, status, mrr, renews, canceled in SEED["subscriptions"]:
            conn.execute("INSERT INTO subscriptions VALUES (?,?,?,?,?,?,?,?)",
                         (ws, sid, cid, plan, status, mrr, renews, canceled))
        for iid, cid, amt, ref, status, issued in SEED["invoices"]:
            conn.execute("INSERT INTO invoices VALUES (?,?,?,?,?,?,?)",
                         (ws, iid, cid, amt, ref, status, issued))
        for tid, cid, subj, status, prio, res in SEED["tickets"]:
            conn.execute("INSERT INTO tickets VALUES (?,?,?,?,?,?,?)",
                         (ws, tid, cid, subj, status, prio, res))
        conn.commit()


def reset_workspace(conn, ws: str) -> None:
    """Wipe a visitor's world and their receipts, then reseed."""
    with ledger._write_lock:
        for t in ("customers", "subscriptions", "invoices", "credits", "tickets",
                  "emails", "exports", "steps", "runs"):
            conn.execute(f"DELETE FROM {t} WHERE workspace_id=?", (ws,))
        conn.execute("UPDATE workspaces SET live_runs=0 WHERE id=?", (ws,))
        conn.commit()
    seed_workspace(conn, ws)


def snapshot_world(conn, ws: str) -> dict:
    """The whole visible business, for the state panel next to the receipt."""
    out = {}
    for t in ("customers", "subscriptions", "invoices", "credits", "tickets",
              "emails", "exports"):
        rows = conn.execute(
            f"SELECT * FROM {t} WHERE workspace_id=? ORDER BY id", (ws,)
        ).fetchall()
        out[t] = [{k: r[k] for k in r.keys() if k != "workspace_id"} for r in rows]
    return out


def money(cents: int | None) -> str:
    return f"${(cents or 0) / 100:,.2f}"


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
