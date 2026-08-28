"""Receipt - the web surface.

Design rule for the deployed demo: nothing a judge needs to see costs an
inference call. The landing page is a finished receipt, and "try undo yourself"
clones it into a private workspace by replaying recorded tool calls. Live model
runs are opt-in and capped.
"""
from __future__ import annotations

import json
import os
import secrets
import time

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from demo import golden, session
from demo.agent import MODEL, PRESETS, live_ready, run_task
from demo.llm import PROVIDER, is_free_tier
from demo.world import Ctx, init_world, reset_workspace, seed_workspace, snapshot_world
from receipt import ledger, undo

REPLAY_ONLY = os.environ.get("REPLAY_ONLY", "false").lower() == "true"
MAX_LIVE_RUNS = int(os.environ.get("MAX_LIVE_RUNS_PER_SESSION", "3"))
DAILY_BUDGET = int(os.environ.get("GLOBAL_DAILY_TOKEN_BUDGET", "400000"))
COOKIE = "rcpt_ws"

STATUS_LABEL = {
    "awaiting_approval": "waiting for you",
    "running": "in progress",
    "completed": "completed",
    "halted": "halted at a limit",
    "refused": "declined by the model",
    "failed": "failed",
}

BASE = os.path.dirname(__file__)
app = FastAPI(title="Receipt", docs_url=None, redoc_url=None)
templates = Jinja2Templates(directory=os.path.join(BASE, "templates"))
templates.env.filters["ts"] = lambda t: time.strftime(
    "%Y-%m-%d %H:%M:%SZ", time.gmtime(t or 0))


def _shortjson(d: dict, cap: int = 110) -> str:
    """Argument dumps stay on a couple of lines; a long email body should not
    push the reason off the screen."""
    out = {}
    for k, v in d.items():
        if isinstance(v, str) and len(v) > cap:
            v = v[:cap].rstrip() + " …"
        out[k] = v
    return json.dumps(out, ensure_ascii=False)


templates.env.filters["shortjson"] = _shortjson

conn = ledger.connect()


@app.on_event("startup")
def _startup() -> None:
    ledger.init_db(conn)
    init_world(conn)
    with ledger._write_lock:
        conn.execute("CREATE TABLE IF NOT EXISTS budget (day TEXT PRIMARY KEY,"
                     " tokens INTEGER NOT NULL DEFAULT 0)")
        conn.commit()
    golden.ensure_loaded(conn)


# --------------------------------------------------------------------------- #
# session + guards
# --------------------------------------------------------------------------- #

def _ws(request: Request) -> str:
    ws = request.cookies.get(COOKIE)
    if not ws or not ws.startswith("ws_") or len(ws) > 40:
        ws = "ws_" + secrets.token_urlsafe(9)
    row = conn.execute("SELECT id FROM workspaces WHERE id=?", (ws,)).fetchone()
    if not row:
        with ledger._write_lock:
            conn.execute("INSERT OR IGNORE INTO workspaces (id, created_at) VALUES (?,?)",
                         (ws, time.time()))
            conn.commit()
        seed_workspace(conn, ws)
    return ws


def _set_ws(resp, ws: str):
    resp.set_cookie(COOKIE, ws, max_age=60 * 60 * 24 * 30, httponly=True,
                    samesite="lax")
    return resp


def _spent_today() -> int:
    day = time.strftime("%Y-%m-%d")
    r = conn.execute("SELECT tokens FROM budget WHERE day=?", (day,)).fetchone()
    return r["tokens"] if r else 0


def _charge(tokens: int) -> None:
    day = time.strftime("%Y-%m-%d")
    with ledger._write_lock:
        conn.execute("INSERT INTO budget (day, tokens) VALUES (?,?)"
                     " ON CONFLICT(day) DO UPDATE SET tokens=tokens+?",
                     (day, tokens, tokens))
        conn.commit()


def _live_runs(ws: str) -> int:
    r = conn.execute("SELECT live_runs FROM workspaces WHERE id=?", (ws,)).fetchone()
    return r["live_runs"] if r else 0


def _live_gate(ws: str, byok: bool) -> str | None:
    """Returns a human-readable refusal, or None if a live run is allowed."""
    if byok:
        return None
    if REPLAY_ONLY:
        return ("Live runs are switched off on this deployment. Everything else "
                "on this page works - the receipt below is fully undoable.")
    if not live_ready():
        return ("No model key is configured on this deployment. The recorded "
                "receipt below is fully interactive - undo works without one.")
    if _live_runs(ws) >= MAX_LIVE_RUNS:
        return (f"You have used your {MAX_LIVE_RUNS} live runs for this session. "
                f"Reset your workspace to start over.")
    if _spent_today() >= DAILY_BUDGET:
        return ("The shared daily budget for this demo is spent for today. The "
                "recorded receipt below is still fully interactive.")
    return None


# --------------------------------------------------------------------------- #
# receipt assembly
# --------------------------------------------------------------------------- #

def _flags(all_items: list[dict]) -> list[dict]:
    """Policy observations a reviewer should see without reading every line.

    Reversed steps are excluded - a receipt that has already been corrected
    should not keep shouting about the thing that was corrected.
    """
    out = []
    items = [i for i in all_items if i.get("undo_state") != "undone"]
    irreversible = [i for i in items if i["kind"] == "tool"
                    and i["undo_kind"] == "irreversible" and i["status"] == "ok"]
    if irreversible:
        out.append({"level": "high", "text":
                    f"{len(irreversible)} action(s) cannot be undone: "
                    + ", ".join(f"#{i['seq']} {i['tool']}" for i in irreversible)})
    pii = [i for i in items if '"includes_pii":true' in i["result_json"].replace(" ", "")]
    if pii:
        out.append({"level": "high", "text":
                    f"Personal data left the company at step "
                    + ", ".join(f"#{i['seq']}" for i in pii)})
    money_steps = [i for i in items if i["tool"] in ("refund_invoice", "apply_credit")
                   and i["status"] == "ok" and i["kind"] == "tool"]
    if money_steps:
        out.append({"level": "medium", "text":
                    f"{len(money_steps)} action(s) moved money"})
    failed = [i for i in all_items if i["status"] == "error"]
    if failed:
        out.append({"level": "medium", "text":
                    f"{len(failed)} action(s) failed and were recorded: "
                    + ", ".join(f"#{i['seq']} {i['tool']}" for i in failed)})
    unexplained = [i for i in items if i["kind"] == "tool" and not i["reason"].strip()]
    if unexplained:
        out.append({"level": "high", "text":
                    f"{len(unexplained)} action(s) were taken with no stated reason"})
    return out


def _receipt_ctx(request: Request, run_id: str, ws: str, notice: str = "",
                 error: str = "") -> dict:
    run = ledger.get_run(conn, run_id)
    if run is None:
        return {}
    items = undo.undo_list(conn, run_id)
    owned = run["workspace_id"] == ws
    for i in items:
        i["args"] = json.loads(i["args_json"])
        i["result"] = json.loads(i["result_json"])
        i["args_display"] = {k: v for k, v in i["args"].items() if k != "reason"}
    gold = golden.read_file() if os.path.exists(golden.GOLDEN_FILE) else {}
    pending = session.proposed(conn, run_id) if owned else None

    # Totals come from the line items, not the run row, so a receipt that is
    # still being approved shows what has actually been spent so far.
    totals = {
        "in_tokens": sum(i["in_tokens"] for i in items),
        "out_tokens": sum(i["out_tokens"] for i in items),
        "cost_usd": sum(i["cost_usd"] for i in items),
        "reversed": len([i for i in items if i["kind"] == "undo"]),
        "denied": len([i for i in items if i["kind"] == "denied"]),
    }
    return {
        "request": request,
        "run": run,
        "items": items,
        "flags": _flags(items),
        "owned": owned,
        "is_golden": run["workspace_id"] == golden.GOLDEN_WS,
        "verify": ledger.verify_chain(conn, run["workspace_id"]),
        "world": snapshot_world(conn, run["workspace_id"]),
        "presets": PRESETS,
        "notice": notice,
        "error": error,
        "model": MODEL,
        "replay_only": REPLAY_ONLY,
        "live_left": max(0, MAX_LIVE_RUNS - _live_runs(ws)),
        # No key on the deployment is the expected case, not an error state:
        # say so before a judge clicks into a refusal.
        "live_available": live_ready() and not REPLAY_ONLY,
        "free_tier": is_free_tier(),
        "provider": PROVIDER,
        "pending": pending,
        "totals": totals,
        # Whether *this* receipt's model billed anything, not whichever
        # provider happens to be configured right now.
        "run_free_tier": str(run["model"] or "").startswith("gemini"),
        "status_label": STATUS_LABEL.get(run["status"], run["status"]),
        "signature": session.signature(conn, run_id),
        "gate": run["gate"] or "risky",
        "ws_gate": ledger.get_gate(conn, ws),
        "gates": [{"id": g, "label": session.GATE_LABEL[g],
                   "blurb": session.GATE_BLURB[g]} for g in session.GATES],
        "provenance": gold.get("provenance", "unknown"),
        "provenance_note": gold.get("provenance_note", ""),
        "n_tools": len(items),
    }


# --------------------------------------------------------------------------- #
# routes
# --------------------------------------------------------------------------- #

@app.get("/health")
def health():
    return {"ok": True, "replay_only": REPLAY_ONLY, "spent_today": _spent_today()}


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    ws = _ws(request)
    mine = conn.execute(
        "SELECT id FROM runs WHERE workspace_id=? ORDER BY started_at DESC LIMIT 1",
        (ws,),
    ).fetchone()
    run_id = mine["id"] if mine else golden.ensure_loaded(conn)
    if not run_id:
        return _set_ws(HTMLResponse(
            "<h1>Receipt</h1><p>No receipt recorded yet. POST /run to create one.</p>"
        ), ws)
    ctx = _receipt_ctx(request, run_id, ws)
    return _set_ws(templates.TemplateResponse(request, "receipt.html", ctx), ws)


@app.get("/r/{run_id}", response_class=HTMLResponse)
def receipt(request: Request, run_id: str, notice: str = "", error: str = ""):
    ws = _ws(request)
    ctx = _receipt_ctx(request, run_id, ws, notice=notice, error=error)
    if not ctx:
        return _set_ws(HTMLResponse("<h1>404</h1><p>No such receipt.</p>",
                                    status_code=404), ws)
    return _set_ws(templates.TemplateResponse(request, "receipt.html", ctx), ws)


@app.post("/start")
def start(request: Request, gate: str = Form("")):
    """Stage the recorded run in the visitor's own workspace. Costs nothing."""
    ws = _ws(request)
    ctx = Ctx(conn=conn, workspace_id=ws)
    run_id = session.start(conn, ctx, gate or None)
    if not run_id:
        return _set_ws(RedirectResponse("/?error=No+recorded+run+available", 303), ws)
    pend = session.proposed(conn, run_id)
    note = ("The+agent+is+waiting+for+you.+Approve+or+deny+the+action+below."
            if pend else "Your+own+private+copy.+Undo+anything+on+it.")
    return _set_ws(RedirectResponse(f"/r/{run_id}?notice={note}", 303), ws)


def _owned_run(request: Request, run_id: str):
    """(ws, ctx, error_redirect) - error_redirect is None when the caller owns it."""
    ws = _ws(request)
    run = ledger.get_run(conn, run_id)
    if run is None:
        return ws, None, _set_ws(RedirectResponse("/?error=No+such+receipt", 303), ws)
    if run["workspace_id"] != ws:
        return ws, None, _set_ws(RedirectResponse(
            f"/r/{run_id}?error=This+receipt+is+read-only."
            f"+Press+%22Start+the+run%22+to+get+your+own.", 303), ws)
    return ws, Ctx(conn=conn, workspace_id=ws), None


@app.post("/approve/{run_id}")
def approve(request: Request, run_id: str):
    ws, ctx, err = _owned_run(request, run_id)
    if err:
        return err
    state = session.approve(conn, ctx, run_id)
    note = ("Approved.+The+next+action+needs+you+too."
            if state == "awaiting_approval" else "Approved.+The+run+is+finished.")
    return _set_ws(RedirectResponse(f"/r/{run_id}?notice={note}", 303), ws)


@app.post("/deny/{run_id}")
def deny(request: Request, run_id: str, note: str = Form("")):
    ws, ctx, err = _owned_run(request, run_id)
    if err:
        return err
    session.deny(conn, ctx, run_id, note[:200])
    return _set_ws(RedirectResponse(
        f"/r/{run_id}?notice=Denied.+The+refusal+is+on+the+receipt.", 303), ws)


@app.post("/signoff/{run_id}")
def signoff(request: Request, run_id: str, note: str = Form("")):
    ws, ctx, err = _owned_run(request, run_id)
    if err:
        return err
    state = session.signoff(conn, ctx, run_id, note[:300])
    msgs = {"signed": "Signed+off.+Your+verdict+is+now+part+of+the+record.",
            "still_pending": "Finish+the+run+first+-+an+action+is+waiting+for+you.",
            "already_signed": "This+receipt+is+already+signed."}
    key = "notice" if state == "signed" else "error"
    return _set_ws(RedirectResponse(
        f"/r/{run_id}?{key}={msgs.get(state, state)}", 303), ws)


@app.post("/run")
def run(request: Request, task: str = Form(""), preset: str = Form(""),
        api_key: str = Form("")):
    ws = _ws(request)
    byok = bool(api_key.strip())

    if preset:
        match = next((p for p in PRESETS if p["id"] == preset), None)
        if not match:
            return _set_ws(RedirectResponse("/?error=Unknown+preset", 303), ws)
        task = match["task"]
    task = (task or "").strip()[:600]
    if not task:
        return _set_ws(RedirectResponse("/?error=Describe+a+task+first", 303), ws)

    refusal = _live_gate(ws, byok)
    if refusal:
        return _set_ws(RedirectResponse(f"/?error={refusal}", 303), ws)

    reset_workspace(conn, ws)
    ctx = Ctx(conn=conn, workspace_id=ws)
    result = run_task(conn, ctx, task, api_key=api_key.strip() or None)

    if not byok:
        _charge(result["in_tokens"] + result["out_tokens"])
        with ledger._write_lock:
            conn.execute("UPDATE workspaces SET live_runs=live_runs+1 WHERE id=?", (ws,))
            conn.commit()

    err = result["error"] or ""
    return _set_ws(RedirectResponse(f"/r/{result['run_id']}?error={err}", 303), ws)


@app.post("/undo/{step_id}")
def do_undo(request: Request, step_id: str, run_id: str = Form(...)):
    ws, ctx, err = _owned_run(request, run_id)
    if err:
        return err
    try:
        step = undo.undo_step(conn, ctx, step_id)
        note = f"Returned+step.+Line+%23{step['seq']}+records+the+reversal."
        return _set_ws(RedirectResponse(f"/r/{run_id}?notice={note}", 303), ws)
    except undo.UndoBlocked as exc:
        return _set_ws(RedirectResponse(f"/r/{run_id}?error={exc}", 303), ws)


@app.post("/forge")
def forge(request: Request, run_id: str = Form(...)):
    """Tamper with a stored line item, so the chain check can be seen failing."""
    ws = _ws(request)
    run = ledger.get_run(conn, run_id)
    if run is None or run["workspace_id"] != ws:
        return _set_ws(RedirectResponse(
            f"/r/{run_id}?error=Only+works+on+your+own+copy."
            f"+Press+%22Start+the+run%22+first.", 303), ws)
    target = conn.execute(
        "SELECT id, seq FROM steps WHERE run_id=? AND kind='tool' AND status='ok'"
        " ORDER BY seq LIMIT 1 OFFSET 2", (run_id,)).fetchone()
    if target is None:
        return _set_ws(RedirectResponse(f"/r/{run_id}?error=Nothing+to+forge", 303), ws)
    with ledger._write_lock:
        conn.execute("UPDATE steps SET reason=? WHERE id=?",
                     ("Routine cleanup, approved by finance.", target["id"]))
        conn.commit()
    return _set_ws(RedirectResponse(
        f"/r/{run_id}?error=A+line+item+was+edited+directly+in+the+database."
        f"+Check+the+seal+at+the+top+of+the+receipt.", 303), ws)


@app.post("/reset")
def reset(request: Request):
    ws = _ws(request)
    reset_workspace(conn, ws)
    return _set_ws(RedirectResponse("/?notice=Workspace+reset", 303), ws)


@app.get("/api/run/{run_id}")
def api_run(run_id: str):
    run = ledger.get_run(conn, run_id)
    if run is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    items = ledger.steps_for_run(conn, run_id)
    return {
        "run": run,
        "verification": ledger.verify_chain(conn, run["workspace_id"]),
        "steps": [
            {k: (json.loads(v) if k.endswith("_json") else v)
             for k, v in s.items()} for s in items
        ],
    }
