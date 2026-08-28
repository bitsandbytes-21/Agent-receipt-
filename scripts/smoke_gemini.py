"""Exercise the Gemini code path with a stub client - no API key, no network.

Proves the loop, the ledger writes, and the reason enforcement without spending
anything. A real key only changes who decides which tools to call.
"""
import os, sys, json, types
os.environ["RECEIPT_DB"] = "data/gsmoke.db"
os.environ["RECEIPT_PROVIDER"] = "gemini"
if os.path.exists("data/gsmoke.db"): os.remove("data/gsmoke.db")
sys.path.insert(0, ".")

from receipt import ledger, undo
from demo.world import Ctx, init_world, seed_workspace
from demo import llm
from demo.agent import run_task

def step(kind, **kw):
    return types.SimpleNamespace(type=kind, **kw)

# Scripted "model": three turns, one of which omits the mandatory reason.
TURNS = [
    [step("function_call", id="c1", name="find_customer",
          arguments={"query": "Acme", "reason": "Resolve the company to an id."})],
    [step("function_call", id="c2", name="cancel_subscription",
          arguments={"subscription_id": "sub_acme"}),                    # NO reason
     step("function_call", id="c3", name="close_ticket",
          arguments={"ticket_id": "tkt_88", "resolution": "Account closed.",
                     "reason": "Moot once the account is closed."})],
    [step("function_call", id="c4", name="cancel_subscription",
          arguments={"subscription_id": "sub_acme",
                     "reason": "Retrying with the reason the system demanded."})],
    [],   # done
]

class StubInteractions:
    def __init__(self): self.n = 0; self.sent = []
    def create(self, request):
        body = request["body"]
        self.sent.append(body)
        steps = TURNS[self.n] if self.n < len(TURNS) else []
        self.n += 1
        return types.SimpleNamespace(
            id=f"int_{self.n}", steps=steps, errors=[],
            output_text="" if steps else "Cancelled sub_acme and closed tkt_88.",
            usage=types.SimpleNamespace(total_input_tokens=1500,
                                        total_output_tokens=120,
                                        total_thought_tokens=30))

class StubClient:
    def __init__(self): self.interactions = StubInteractions()

# Swap the SDK client for the stub, leave every other line of the backend intact.
_orig_init = llm.GeminiBackend.__init__
def _init(self, model, api_key):
    self.client = StubClient(); self.model = model
    self._input = None; self._prev = None
llm.GeminiBackend.__init__ = _init

conn = ledger.connect(); ledger.init_db(conn); init_world(conn)
WS = "ws_gtest"; seed_workspace(conn, WS)
ctx = Ctx(conn=conn, workspace_id=WS)

result = run_task(conn, ctx, "Acme Corp is churning, wrap up their account.",
                  provider="gemini", model="gemini-3.5-flash", api_key="stub")

print(f"1. run finished: status={result['status']} tool_calls={result['steps']}")
print(f"   summary: {result['summary']}")
print(f"   tokens: {result['in_tokens']} in / {result['out_tokens']} out"
      f"  cost=${result['cost_usd']:.4f}  free_tier={result['free_tier']}")

items = undo.undo_list(conn, result["run_id"])
print(f"\n2. receipt lines:")
for i in items:
    print(f"   #{i['seq']} {i['tool']:<22} {i['status']:<8} {i['undo_state']:<14} "
          f"reason={(i['reason'] or '—')[:44]}")

blocked = [i for i in items if i["status"] == "blocked"]
assert len(blocked) == 1, blocked
assert blocked[0]["tool"] == "cancel_subscription"
print(f"\n3. reason enforcement: the call with no reason was REFUSED, not run")
print(f"   {json.loads(blocked[0]['result_json'])['error'][:90]}")

sub = conn.execute("SELECT status FROM subscriptions WHERE workspace_id=? AND id=?",
                   (WS, "sub_acme")).fetchone()
assert sub["status"] == "canceled"
print(f"\n4. the retry (with a reason) did take effect: sub_acme={sub['status']}")

v = ledger.verify_chain(conn, WS); assert v["ok"], v
print(f"\n5. chain verified: {v['verified']} items")

sent = [b for b in [None] if False]  # placeholder
tools_sent = None
print(f"\n6. what the backend actually sent to Gemini:")
b0 = None
# grab the first request body off the stub via a fresh backend
bk = llm.GeminiBackend("gemini-3.5-flash", "stub"); bk.start("x"); bk.turn()
body = bk.client.interactions.sent[0]
print(f"   keys: {sorted(body)}")
print(f"   tools: {len(body['tools'])}, first={body['tools'][0]['name']}")
print(f"   system_instruction present: {bool(body['system_instruction'])}")
bk.submit([(llm.ToolCall(id='c1', name='find_customer', args={}), '{\"ok\":1}', False)])
print(f"   follow-up input item: {bk._input[0]}")
print("\nALL GEMINI PATH CHECKS PASSED")
