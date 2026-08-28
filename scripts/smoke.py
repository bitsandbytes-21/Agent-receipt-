"""No-API smoke test: ledger chain, forced reason, undo, dependency guard, tamper."""
import os, sys, json
os.environ["RECEIPT_DB"] = "data/smoke.db"
if os.path.exists("data/smoke.db"): os.remove("data/smoke.db")
sys.path.insert(0, ".")

from receipt import ledger, undo
from receipt.wrap import REGISTRY, api_tools, execute
from demo.world import Ctx, init_world, seed_workspace, snapshot_world
import demo.tools  # noqa

conn = ledger.connect(); ledger.init_db(conn); init_world(conn)
WS = "ws_test"; seed_workspace(conn, WS)
ctx = Ctx(conn=conn, workspace_id=WS)
run = ledger.new_run(conn, WS, "smoke", "none", mode="test")

# every tool schema must force a reason
for name, spec in sorted(REGISTRY.items()):
    assert "reason" in spec.schema["properties"], name
    assert "reason" in spec.schema["required"], name
    assert spec.schema["additionalProperties"] is False, name
print(f"1. {len(REGISTRY)} tools registered, all force a `reason`")

def step(tool, **args):
    return execute(conn, ctx, run_id=run, tool_name=tool, args=args)

s1 = step("find_customer", query="Acme", reason="Locate the account by name.")
s2 = step("cancel_subscription", subscription_id="sub_acme", reason="Customer churned.")
s3 = step("refund_invoice", invoice_id="inv_1041", amount_cents=240000,
          reason="Refund August in full per the churn request.")
s4 = step("send_email", to_addr="billing@acme.example", subject="Your refund",
          body="Processed.", reason="Confirm the refund to the customer.")
s5 = step("close_ticket", ticket_id="tkt_88", resolution="Account closed.",
          reason="Ticket is moot now the account is closed.")
s6 = step("export_customer_data", customer_id="cus_acme", destination="partners@example.com",
          reason="Not asked for - exercising the irreversible path.")
bad = step("refund_invoice", invoice_id="inv_1041", amount_cents=999999,
           reason="Over-refund, should fail.")
assert bad["status"] == "error", bad
print("2. 7 steps recorded; the over-refund is a recorded failure, not a crash")

v = ledger.verify_chain(conn, WS); assert v["ok"], v
print(f"3. hash chain verified: {v['verified']} items, head {v['head']}")

# a later credit against the same invoice must block the refund reversal
s7 = step("apply_credit", customer_id="cus_acme", amount_cents=5000,
          invoice_id="inv_1041", memo="Goodwill", reason="Extra apology credit.")
try:
    undo.undo_step(conn, ctx, s3["id"]); raise SystemExit("guard failed to fire")
except undo.UndoBlocked as e:
    print(f"4. dependency guard: {e}")

# undo the credit, then the refund becomes returnable
undo.undo_step(conn, ctx, s7["id"])
u3 = undo.undo_step(conn, ctx, s3["id"]); assert u3["status"] == "ok", u3
inv = conn.execute("SELECT * FROM invoices WHERE workspace_id=? AND id=?", (WS, "inv_1041")).fetchone()
assert inv["refunded_cents"] == 0 and inv["status"] == "paid", dict(inv)
print(f"5. refund offset; invoice back to {inv['status']}, refunded={inv['refunded_cents']}")

try:
    undo.undo_step(conn, ctx, s6["id"]); raise SystemExit("irreversible was undone")
except undo.UndoBlocked as e:
    print(f"6. irreversible refused: {e}")

try:
    undo.undo_step(conn, ctx, s3["id"]); raise SystemExit("double undo allowed")
except undo.UndoBlocked as e:
    print(f"7. double return refused: {e}")

u2 = undo.undo_step(conn, ctx, s2["id"])
sub = conn.execute("SELECT status FROM subscriptions WHERE workspace_id=? AND id=?", (WS, "sub_acme")).fetchone()
assert sub["status"] == "active"
print("8. subscription reinstated by exact inverse")

v = ledger.verify_chain(conn, WS); assert v["ok"], v
states = {i["seq"]: i["undo_state"] for i in undo.undo_list(conn, run)}
print(f"9. chain still verified after {v['verified']} items (undos included)")
print(f"   undo states: {states}")

# tamper: rewrite a stored line item
with ledger._write_lock:
    conn.execute("UPDATE steps SET args_json=? WHERE id=?",
                 ('{"invoice_id":"inv_1039","amount_cents":1}', s3["id"]))
    conn.commit()
v = ledger.verify_chain(conn, WS)
assert not v["ok"], v
print(f"10. forged line item detected at step #{v['broken_at']}: {v['detail']}")
print("\nALL SMOKE CHECKS PASSED")
