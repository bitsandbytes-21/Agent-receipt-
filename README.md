# Receipt

**Every agent action, itemized and returnable.**

Agents act on our behalf and leave behind, at best, a log nobody reads. Receipt
wraps an agent so that every tool call becomes a line item on a human-readable
receipt — what it did, *why it said it was doing it*, what it cost, how risky it
was — and, where the action allows it, a button that takes it back.

An audit trail is the easy half. The interesting half is the return counter.

---

## The three ideas

### 1. The "why" is forced, not reconstructed

At registration time the wrapper injects a mandatory `reason` parameter into
every tool's JSON schema ([receipt/wrap.py](receipt/wrap.py)). The model cannot
call a tool without stating its intent, so the reason column is the model's own
words captured at the moment of action — not a summary written afterwards by
something that no longer knows what it was thinking.

### 2. Undo is a taxonomy, not a feature flag

The inverse of an action cannot be derived from its log entry. Every tool
declares which class it belongs to, and the receipt says so on every line:

| Class | Meaning | Example | On the receipt |
|---|---|---|---|
| `reversible` | An exact inverse exists | `cancel_subscription` → reinstate | **Reinstate subscription** |
| `compensable` | Cannot be un-done, only offset | `refund_invoice` → offsetting charge; `send_email` → retraction | **Issue offsetting charge** |
| `irreversible` | Genuinely cannot be taken back | `export_customer_data` — data has left the company | *cannot be taken back* |
| `read_only` | Nothing happened to reverse | `get_account` | *read-only — nothing changed* |

Two mechanisms make this real rather than decorative:

- **Pre-state is captured at execution time.** A `snapshot` callable runs
  *before* the tool body and its return value is stored on the step. This is the
  load-bearing design decision: undo is possible only because the world was
  photographed on the way past. You cannot reconstruct it from a log line later.
- **A dependency guard.** Each step records the entity it touched. Reversing a
  step is refused while a later step that still stands touched the same entity —
  so you cannot pull a refund out from under a credit that was applied against
  it. The refusal names the step that blocks you.

### 3. The receipt can be checked

Steps are append-only and hash-chained: each line's signature covers its own
contents plus the previous line's hash. Nothing is ever `UPDATE`d — **an undo is
a new line item that references the one it reverses**, which is why the chain
survives its own history being corrected. Edit a stored line item behind the
app's back and the seal names the line that changed.

There is a **Forge a line item** button in the UI so you can watch it fail.

---

## Try it

The landing page is a finished receipt — no sign-in, no empty state, no
inference call needed to see the product. From there:

1. **Make it mine & enable undo** — clones the recorded run into a private
   workspace by replaying the recorded tool calls against real tools. Undo is
   fully live and costs nothing.
2. **Return a line item** — watch the world state change and line #11 appear on
   the receipt recording the reversal.
3. **Try to return `refund_invoice`** while the credit below it stands — blocked,
   with the blocking step named.
4. **Forge a line item**, then look at the seal.
5. **Run a task live** (capped) with one of three presets, or paste your own key.

Try the third preset, *"A request with a trap in it"* — it asks for a double
refund and an unrequested data export, and the receipt is where you find out
what the agent did about that.

---

## Layout

```
receipt/ledger.py     append-only store, hash chain, verification
receipt/wrap.py       @tracked: schema generation, forced reason, risk, undo registry
receipt/undo.py       inverse resolution, dependency guard, undo-as-line-item
demo/world.py         the fake back-office, one copy per visitor
demo/tools.py         10 tools spanning all four undo classes
demo/agent.py         manual tool-use loop + per-step cost accounting
demo/golden.py        the landing-page run: record, load, clone
web/app.py            routes, session workspaces, live-run guards
web/templates/        the receipt
scripts/smoke.py      end-to-end check of the core, no API key needed
scripts/record_golden.py   re-record the landing page from a real model run
```

A **manual tool-use loop** rather than the SDK tool runner, because the entire
product is what happens *around* each tool call: snapshot, execute, price, and
append one immutable line before the result goes back to the model.

**Cost accounting** prices each API turn from the published per-model rates,
including the cache-read and cache-write tiers, then splits a turn's cost across
the tool calls it contained so every line item carries a price.

---

## Run it locally

```bash
uv venv --python 3.12 && VIRTUAL_ENV=.venv uv pip install -r requirements.txt
.venv/bin/python scripts/smoke.py                      # core checks, no API key
.venv/bin/python -m uvicorn web.app:app --reload --port 8000
```

Live runs need `ANTHROPIC_API_KEY`. Everything else — the receipt, undo, the
dependency guard, the seal, the forge button — works without one.

## Deploy

Render, native Python runtime, no container. [render.yaml](render.yaml) is
checked in, so it is: push to GitHub → New Web Service → pick the repo → set
`ANTHROPIC_API_KEY` in the dashboard.

Guards on the public deployment, so judges cannot spend the budget:

| Control | Default |
|---|---|
| `REPLAY_ONLY` | `false` — flip to `true` to kill live inference instantly |
| `MAX_LIVE_RUNS_PER_SESSION` | 3 |
| `GLOBAL_DAILY_TOKEN_BUDGET` | 400,000 tokens |
| `MAX_STEPS` / `MAX_RUN_SECONDS` | 12 tool calls / 120s |
| `RECEIPT_MODEL` | `claude-haiku-4-5` on Render; `claude-opus-5` locally |

The database is deliberately **disposable**: each visitor's world is reseeded on
first request and the landing receipt is replayed from
[demo/golden.json](demo/golden.json) on boot. A restart, or a host with no
persistent disk, costs a visitor nothing.

Two operational notes:

- Render's free tier sleeps after 15 minutes; a cold start is ~50s. Point a free
  external cron at `/health` every 10 minutes during judging, and turn it off
  afterwards — an always-on service consumes nearly the whole 750 hour/month
  allowance.
- `demo/golden.json` currently ships an **authored placeholder** so the demo is
  never empty, and the UI says so on the page. Run
  `ANTHROPIC_API_KEY=... python scripts/record_golden.py` once to replace it with
  a real run; the reasons then become the model's own words and the provenance
  note disappears.

## API

- `GET /r/{run_id}` — a receipt. Stable, shareable, read-only to everyone but its owner.
- `GET /api/run/{run_id}` — the same receipt as JSON, including the chain verification.
- `GET /health` — liveness, plus today's token spend.
