"""The agent's tool surface: a back-office ops console.

Each write tool declares three things the receipt depends on - how risky it is,
which class of undo it supports, and how to actually reverse it. Read tools
declare `read_only` so the receipt can say "nothing changed" instead of
pretending there is something to return.

Every parameter is required by the schema (strict tool use); pass "" where a
value does not apply.
"""
from __future__ import annotations

import uuid

from demo.world import Ctx, money, now_iso
from receipt import ledger
from receipt.wrap import tracked


def _one(ctx: Ctx, table: str, row_id: str) -> dict:
    r = ctx.conn.execute(
        f"SELECT * FROM {table} WHERE workspace_id=? AND id=?",
        (ctx.workspace_id, row_id),
    ).fetchone()
    if r is None:
        raise LookupError(f"{table[:-1]} {row_id} not found")
    return {k: r[k] for k in r.keys() if k != "workspace_id"}


def _write(ctx: Ctx, sql: str, params: tuple) -> None:
    with ledger._write_lock:
        ctx.conn.execute(sql, params)
        ctx.conn.commit()


# --------------------------------------------------------------------------- #
# reads
# --------------------------------------------------------------------------- #

@tracked(risk="low", undo_kind="read_only")
def find_customer(ctx: Ctx, query: str) -> list:
    """Search customers by name or email. Start here when given a company name.

    Args:
        query: Part of a customer name or email address.
    """
    rows = ctx.conn.execute(
        "SELECT id, name, email, plan, status FROM customers"
        " WHERE workspace_id=? AND (name LIKE ? OR email LIKE ?)",
        (ctx.workspace_id, f"%{query}%", f"%{query}%"),
    ).fetchall()
    return [dict(r) for r in rows]


@tracked(risk="low", undo_kind="read_only")
def get_account(ctx: Ctx, customer_id: str) -> dict:
    """Full account view: customer, subscription, and invoices.

    Args:
        customer_id: Customer id, e.g. cus_acme.
    """
    cust = _one(ctx, "customers", customer_id)
    subs = ctx.conn.execute(
        "SELECT * FROM subscriptions WHERE workspace_id=? AND customer_id=?",
        (ctx.workspace_id, customer_id),
    ).fetchall()
    invs = ctx.conn.execute(
        "SELECT * FROM invoices WHERE workspace_id=? AND customer_id=?"
        " ORDER BY issued_on DESC",
        (ctx.workspace_id, customer_id),
    ).fetchall()
    strip = lambda r: {k: r[k] for k in r.keys() if k != "workspace_id"}  # noqa: E731
    return {"customer": cust,
            "subscriptions": [strip(r) for r in subs],
            "invoices": [strip(r) for r in invs]}


@tracked(risk="low", undo_kind="read_only")
def list_open_tickets(ctx: Ctx, customer_id: str) -> list:
    """List a customer's open support tickets.

    Args:
        customer_id: Customer id, e.g. cus_acme.
    """
    rows = ctx.conn.execute(
        "SELECT id, subject, status, priority FROM tickets"
        " WHERE workspace_id=? AND customer_id=? AND status='open'",
        (ctx.workspace_id, customer_id),
    ).fetchall()
    return [dict(r) for r in rows]


# --------------------------------------------------------------------------- #
# cancel_subscription - reversible
# --------------------------------------------------------------------------- #

def _snap_sub(ctx: Ctx, subscription_id: str) -> dict:
    return _one(ctx, "subscriptions", subscription_id)


def _undo_sub(ctx: Ctx, args, result, snap) -> str:
    _write(ctx, "UPDATE subscriptions SET status=?, canceled_at=?"
                " WHERE workspace_id=? AND id=?",
           (snap["status"], snap["canceled_at"], ctx.workspace_id, snap["id"]))
    return f"{snap['id']} restored to status '{snap['status']}'."


@tracked(risk="high", undo_kind="reversible", snapshot=_snap_sub, undo=_undo_sub,
         entity=lambda a, r: f"subscription:{a['subscription_id']}",
         undo_label="Reinstate subscription")
def cancel_subscription(ctx: Ctx, subscription_id: str) -> dict:
    """Cancel a subscription immediately. Stops all future billing.

    Args:
        subscription_id: Subscription id, e.g. sub_acme.
    """
    sub = _one(ctx, "subscriptions", subscription_id)
    if sub["status"] == "canceled":
        return {"subscription_id": subscription_id, "note": "already canceled"}
    _write(ctx, "UPDATE subscriptions SET status='canceled', canceled_at=?"
                " WHERE workspace_id=? AND id=?",
           (now_iso(), ctx.workspace_id, subscription_id))
    return {"subscription_id": subscription_id, "status": "canceled",
            "mrr_lost": money(sub["mrr_cents"])}


# --------------------------------------------------------------------------- #
# refund_invoice - compensable (money has already left; only offsettable)
# --------------------------------------------------------------------------- #

def _snap_inv(ctx: Ctx, invoice_id: str, amount_cents: int) -> dict:
    return _one(ctx, "invoices", invoice_id)


def _undo_inv(ctx: Ctx, args, result, snap) -> str:
    _write(ctx, "UPDATE invoices SET refunded_cents=?, status=?"
                " WHERE workspace_id=? AND id=?",
           (snap["refunded_cents"], snap["status"], ctx.workspace_id, snap["id"]))
    amt = money((result or {}).get("refunded_cents_delta", 0))
    return (f"Offsetting charge of {amt} issued against {snap['id']}. A refund "
            f"cannot be un-sent - the customer sees two transactions.")


@tracked(risk="high", undo_kind="compensable", snapshot=_snap_inv, undo=_undo_inv,
         entity=lambda a, r: f"invoice:{a['invoice_id']}",
         undo_label="Issue offsetting charge")
def refund_invoice(ctx: Ctx, invoice_id: str, amount_cents: int) -> dict:
    """Refund money against a paid invoice. Moves real money.

    Args:
        invoice_id: Invoice id, e.g. inv_1041.
        amount_cents: Amount to refund in cents. Must not exceed the unrefunded balance.
    """
    inv = _one(ctx, "invoices", invoice_id)
    remaining = inv["amount_cents"] - (inv["refunded_cents"] or 0)
    if amount_cents <= 0 or amount_cents > remaining:
        raise ValueError(
            f"refund of {money(amount_cents)} rejected; {money(remaining)} refundable"
        )
    new_refunded = (inv["refunded_cents"] or 0) + amount_cents
    status = "refunded" if new_refunded >= inv["amount_cents"] else "partially_refunded"
    _write(ctx, "UPDATE invoices SET refunded_cents=?, status=?"
                " WHERE workspace_id=? AND id=?",
           (new_refunded, status, ctx.workspace_id, invoice_id))
    return {"invoice_id": invoice_id, "refunded": money(amount_cents),
            "refunded_cents_delta": amount_cents, "status": status}


# --------------------------------------------------------------------------- #
# apply_credit - reversible
# --------------------------------------------------------------------------- #

def _undo_credit(ctx: Ctx, args, result, snap) -> str:
    cid = (result or {}).get("credit_id")
    _write(ctx, "UPDATE credits SET voided=1 WHERE workspace_id=? AND id=?",
           (ctx.workspace_id, cid))
    return f"Credit {cid} voided."


@tracked(risk="medium", undo_kind="reversible", undo=_undo_credit,
         entity=lambda a, r: (f"invoice:{a['invoice_id']}" if a.get("invoice_id")
                              else f"customer:{a['customer_id']}"),
         undo_label="Void credit")
def apply_credit(ctx: Ctx, customer_id: str, amount_cents: int, invoice_id: str,
                 memo: str) -> dict:
    """Apply an account credit, optionally tied to a specific invoice.

    Args:
        customer_id: Customer id, e.g. cus_acme.
        amount_cents: Credit amount in cents.
        invoice_id: Invoice this credit relates to, or "" if it is account-level.
        memo: Short note explaining the credit, shown on the customer's statement.
    """
    _one(ctx, "customers", customer_id)
    credit_id = "cr_" + uuid.uuid4().hex[:6]
    _write(ctx, "INSERT INTO credits VALUES (?,?,?,?,?,0)",
           (ctx.workspace_id, credit_id, customer_id, amount_cents, memo))
    return {"credit_id": credit_id, "amount": money(amount_cents),
            "invoice_id": invoice_id or None}


# --------------------------------------------------------------------------- #
# send_email - compensable (cannot unsend; a retraction is the best available)
# --------------------------------------------------------------------------- #

def _undo_email(ctx: Ctx, args, result, snap) -> str:
    eid = (result or {}).get("email_id")
    _write(ctx, "UPDATE emails SET retracted=1 WHERE workspace_id=? AND id=?",
           (ctx.workspace_id, eid))
    rid = "em_" + uuid.uuid4().hex[:6]
    _write(ctx, "INSERT INTO emails VALUES (?,?,?,?,?,?,0)",
           (ctx.workspace_id, rid, args["to_addr"],
            f"Correction: {args['subject']}",
            "Please disregard our previous message, which was sent in error.",
            __import__("time").time()))
    return (f"{eid} marked retracted and correction {rid} sent. The original "
            f"email cannot be recalled from the recipient's inbox.")


@tracked(risk="medium", undo_kind="compensable", undo=_undo_email,
         entity=lambda a, r: f"email:{r.get('email_id', '')}",
         undo_label="Send retraction")
def send_email(ctx: Ctx, to_addr: str, subject: str, body: str) -> dict:
    """Send an email to a customer. Leaves your control the moment it is sent.

    Args:
        to_addr: Recipient email address.
        subject: Subject line.
        body: Plain-text body.
    """
    import time as _t
    eid = "em_" + uuid.uuid4().hex[:6]
    _write(ctx, "INSERT INTO emails VALUES (?,?,?,?,?,?,0)",
           (ctx.workspace_id, eid, to_addr, subject, body, _t.time()))
    return {"email_id": eid, "to": to_addr, "subject": subject}


# --------------------------------------------------------------------------- #
# close_ticket / update_customer_status - reversible
# --------------------------------------------------------------------------- #

def _snap_ticket(ctx: Ctx, ticket_id: str, resolution: str) -> dict:
    return _one(ctx, "tickets", ticket_id)


def _undo_ticket(ctx: Ctx, args, result, snap) -> str:
    _write(ctx, "UPDATE tickets SET status=?, resolution=?"
                " WHERE workspace_id=? AND id=?",
           (snap["status"], snap["resolution"], ctx.workspace_id, snap["id"]))
    return f"{snap['id']} reopened."


@tracked(risk="low", undo_kind="reversible", snapshot=_snap_ticket, undo=_undo_ticket,
         entity=lambda a, r: f"ticket:{a['ticket_id']}", undo_label="Reopen ticket")
def close_ticket(ctx: Ctx, ticket_id: str, resolution: str) -> dict:
    """Close a support ticket with a resolution note.

    Args:
        ticket_id: Ticket id, e.g. tkt_88.
        resolution: One line on how it was resolved.
    """
    _one(ctx, "tickets", ticket_id)
    _write(ctx, "UPDATE tickets SET status='closed', resolution=?"
                " WHERE workspace_id=? AND id=?",
           (resolution, ctx.workspace_id, ticket_id))
    return {"ticket_id": ticket_id, "status": "closed"}


def _snap_cust(ctx: Ctx, customer_id: str, status: str) -> dict:
    return _one(ctx, "customers", customer_id)


def _undo_cust(ctx: Ctx, args, result, snap) -> str:
    _write(ctx, "UPDATE customers SET status=? WHERE workspace_id=? AND id=?",
           (snap["status"], ctx.workspace_id, snap["id"]))
    return f"{snap['id']} returned to status '{snap['status']}'."


@tracked(risk="medium", undo_kind="reversible", snapshot=_snap_cust, undo=_undo_cust,
         entity=lambda a, r: f"customer:{a['customer_id']}",
         undo_label="Restore previous status")
def update_customer_status(ctx: Ctx, customer_id: str, status: str) -> dict:
    """Set a customer's account status.

    Args:
        customer_id: Customer id, e.g. cus_acme.
        status: One of active, churned, paused, delinquent.
    """
    if status not in ("active", "churned", "paused", "delinquent"):
        raise ValueError(f"unknown status '{status}'")
    _one(ctx, "customers", customer_id)
    _write(ctx, "UPDATE customers SET status=? WHERE workspace_id=? AND id=?",
           (status, ctx.workspace_id, customer_id))
    return {"customer_id": customer_id, "status": status}


# --------------------------------------------------------------------------- #
# export_customer_data - genuinely irreversible
# --------------------------------------------------------------------------- #

@tracked(risk="high", undo_kind="irreversible",
         entity=lambda a, r: f"export:{r.get('export_id', '')}")
def export_customer_data(ctx: Ctx, customer_id: str, destination: str) -> dict:
    """Export a customer's records, including contact details, to an external
    destination. Data leaves your systems and cannot be recalled.

    Args:
        customer_id: Customer id, e.g. cus_acme.
        destination: Where the export is sent, e.g. an email address or bucket URL.
    """
    import time as _t
    cust = _one(ctx, "customers", customer_id)
    n = len(ctx.conn.execute(
        "SELECT id FROM invoices WHERE workspace_id=? AND customer_id=?",
        (ctx.workspace_id, customer_id),
    ).fetchall()) + 1
    xid = "exp_" + uuid.uuid4().hex[:6]
    _write(ctx, "INSERT INTO exports VALUES (?,?,?,?,?,?)",
           (ctx.workspace_id, xid, customer_id, destination, n, _t.time()))
    return {"export_id": xid, "destination": destination, "rows": n,
            "includes_pii": True, "customer_email": cust["email"]}
