"""Record the golden run from a real model run.

    GEMINI_API_KEY=... python scripts/record_golden.py [preset_id]

Runs the agent once for real, then rewrites demo/golden.json from the resulting
ledger so the deployed demo replays actual model behaviour - including the
model's own wording in every `reason` field. Commit the regenerated file.
"""
from __future__ import annotations

import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from demo import golden  # noqa: E402
from demo.agent import MODEL, PRESETS, run_task  # noqa: E402
from demo.llm import PROVIDER, key_for  # noqa: E402
from demo.world import Ctx, init_world, reset_workspace  # noqa: E402
from receipt import ledger  # noqa: E402

RECORD_WS = "ws_record"


def main() -> int:
    if not key_for():
        env = {"gemini": "GEMINI_API_KEY", "anthropic": "ANTHROPIC_API_KEY"}
        print(f"No key for provider '{PROVIDER}'. Set "
              f"{env.get(PROVIDER, 'the provider key')} and try again.",
              file=sys.stderr)
        return 2

    preset_id = sys.argv[1] if len(sys.argv) > 1 else "churn"
    preset = next((p for p in PRESETS if p["id"] == preset_id), None)
    if preset is None:
        print(f"Unknown preset '{preset_id}'. Choose from: "
              + ", ".join(p["id"] for p in PRESETS), file=sys.stderr)
        return 2

    conn = ledger.connect()
    ledger.init_db(conn)
    init_world(conn)
    with ledger._write_lock:
        conn.execute("INSERT OR IGNORE INTO workspaces (id, created_at) VALUES (?, 0)",
                     (RECORD_WS,))
        conn.commit()
    reset_workspace(conn, RECORD_WS)

    print(f"Running '{preset['id']}' against {MODEL} ({PROVIDER}) ...")
    result = run_task(conn, Ctx(conn=conn, workspace_id=RECORD_WS), preset["task"])
    print(f"  status={result['status']} steps={result['steps']} "
          f"cost=${result['cost_usd']:.4f}")
    if result["error"]:
        print(f"  note: {result['error']}")

    steps = [s for s in ledger.steps_for_run(conn, result["run_id"])
             if s["kind"] == "tool"]
    if not steps:
        print("No tool calls were recorded; leaving golden.json alone.", file=sys.stderr)
        return 1

    calls = []
    for s in steps:
        args = json.loads(s["args_json"])
        args["reason"] = s["reason"]
        calls.append({"tool": s["tool"], "args": args,
                      "in_tokens": s["in_tokens"], "out_tokens": s["out_tokens"],
                      "cost_usd": round(s["cost_usd"], 6)})

    golden.write_file({
        "provenance": "recorded from a live run",
        "provenance_note": f"Recorded {time.strftime('%Y-%m-%d')} from a real "
                           f"{MODEL} run. Every reason below is the model's own wording.",
        "model": MODEL,
        "task": preset["task"],
        "summary": result["summary"],
        "calls": calls,
    })
    print(f"Wrote {len(calls)} calls to {golden.GOLDEN_FILE}")
    print("Delete the deployed database (or reset the golden workspace) so the new "
          "recording loads on next boot.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
