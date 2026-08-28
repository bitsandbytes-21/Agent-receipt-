"""The wrapper: turn a plain Python function into an audited, undoable tool.

Two things happen here that the rest of the product depends on:

1. A mandatory `reason` parameter is injected into every tool's JSON schema, so
   the model has to state its intent *as part of calling the tool*. That is where
   the "why" column on the receipt comes from - not from post-hoc summarising.
2. A `snapshot` callable runs BEFORE the tool body and its return value is stored
   on the step. Undo is only possible because the pre-state was captured at
   execution time; it cannot be reconstructed from a log line afterwards.
"""
from __future__ import annotations

import inspect
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from receipt import ledger

REASON_DESC = (
    "One short sentence: why you are taking this action. Recorded verbatim on "
    "the audit receipt shown to the human, so write it for them, not for you."
)

RISKS = ("low", "medium", "high")
UNDO_KINDS = ("reversible", "compensable", "irreversible", "read_only")

_TYPES = {str: "string", int: "integer", float: "number", bool: "boolean",
          list: "array", dict: "object"}


@dataclass
class ToolSpec:
    name: str
    fn: Callable
    description: str
    schema: dict
    risk: str = "low"
    undo_kind: str = "irreversible"
    snapshot: Callable | None = None
    undo: Callable | None = None
    entity: Callable | None = None
    undo_label: str = ""

    @property
    def api_tool(self) -> dict:
        """Anthropic Messages API shape. `strict` guarantees the schema holds."""
        return {
            "name": self.name,
            "description": self.description,
            "strict": True,
            "input_schema": self.schema,
        }

    @property
    def gemini_tool(self) -> dict:
        """Gemini Interactions API shape. Its schema dialect is an OpenAPI
        subset with no `additionalProperties`, and it has no equivalent of
        `strict` - so the forced reason is enforced in execute() instead."""
        params = {k: v for k, v in self.schema.items() if k != "additionalProperties"}
        return {
            "type": "function",
            "name": self.name,
            "description": self.description,
            "parameters": params,
        }


REGISTRY: dict[str, ToolSpec] = {}


def _parse_doc(fn: Callable) -> tuple[str, dict[str, str]]:
    """Split a Google-style docstring into a summary and per-arg descriptions."""
    doc = inspect.getdoc(fn) or ""
    head, _, tail = doc.partition("Args:")
    args: dict[str, str] = {}
    for line in tail.splitlines():
        m = re.match(r"\s*(\w+)\s*:\s*(.+)", line)
        if m:
            args[m.group(1)] = m.group(2).strip()
    return head.strip(), args


def _build_schema(fn: Callable, arg_docs: dict[str, str]) -> dict:
    props: dict[str, Any] = {}
    required: list[str] = []
    for name, p in inspect.signature(fn).parameters.items():
        if name == "ctx":
            continue
        ann = p.annotation
        prop = {"type": _TYPES.get(ann, "string")}
        if name in arg_docs:
            prop["description"] = arg_docs[name]
        props[name] = prop
        if p.default is inspect.Parameter.empty:
            required.append(name)

    # The forced "why". Last in the schema so it reads last in the tool call.
    props["reason"] = {"type": "string", "description": REASON_DESC}
    required.append("reason")

    return {"type": "object", "properties": props, "required": required,
            "additionalProperties": False}


def tracked(*, risk: str = "low", undo_kind: str = "irreversible",
            snapshot: Callable | None = None, undo: Callable | None = None,
            entity: Callable | None = None, undo_label: str = ""):
    """Register a function as an audited tool.

    risk:      low | medium | high - drives the badge on the receipt.
    undo_kind: reversible (exact inverse) | compensable (offsetting action only)
               | irreversible (cannot be taken back - warn before running).
    snapshot:  snapshot(ctx, **args) -> Any, run before the body. Its return
               value is the undo payload.
    undo:      undo(ctx, args, result, snapshot) -> str, performs the reversal.
    entity:    entity(args, result) -> "invoice:42", used by the dependency guard.
    """
    assert risk in RISKS, risk
    assert undo_kind in UNDO_KINDS, undo_kind
    if undo_kind in ("reversible", "compensable") and undo is None:
        raise ValueError(f"undo_kind={undo_kind} requires an undo callable")

    def deco(fn: Callable) -> Callable:
        summary, arg_docs = _parse_doc(fn)
        spec = ToolSpec(
            name=fn.__name__, fn=fn, description=summary,
            schema=_build_schema(fn, arg_docs), risk=risk, undo_kind=undo_kind,
            snapshot=snapshot, undo=undo, entity=entity,
            undo_label=undo_label or f"Reverse {fn.__name__}",
        )
        REGISTRY[spec.name] = spec
        fn.spec = spec  # type: ignore[attr-defined]
        return fn

    return deco


def api_tools(provider: str = "anthropic") -> list[dict]:
    """Tool definitions for the given provider, in a stable order so the prompt
    prefix stays cacheable."""
    names = sorted(REGISTRY)
    if provider == "gemini":
        return [REGISTRY[n].gemini_tool for n in names]
    return [REGISTRY[n].api_tool for n in names]


def execute(conn, ctx, *, run_id: str, tool_name: str, args: dict,
            gate: str = "") -> dict:
    """Run one tool call and write exactly one immutable step. Never raises:
    a failed tool is a recorded line item, not a crashed agent."""
    args = dict(args)
    reason = str(args.pop("reason", "")).strip()
    spec = REGISTRY.get(tool_name)

    if spec is None:
        return ledger.append_step(
            conn, run_id=run_id, workspace_id=ctx.workspace_id, kind="tool",
            tool=tool_name, args=args, result={"error": "unknown tool"},
            status="error", reason=reason, gate=gate,
        )

    # Anthropic's `strict` makes this unreachable; Gemini has no strict mode,
    # so this is where "no action without a reason" stops being a request to
    # the model and becomes a property of the system.
    if not reason:
        return ledger.append_step(
            conn, run_id=run_id, workspace_id=ctx.workspace_id, kind="tool",
            tool=tool_name, args=args,
            result={"error": "Refused: every action requires a `reason` naming "
                             "why you are taking it. Call the tool again with one."},
            status="blocked", reason="", risk=spec.risk, undo_kind="read_only",
            gate=gate,
        )

    started = time.time()
    snap = None
    try:
        if spec.snapshot:
            snap = spec.snapshot(ctx, **args)
        result = spec.fn(ctx, **args)
        status = "ok"
    except Exception as exc:                       # noqa: BLE001 - recorded, not raised
        result = {"error": f"{type(exc).__name__}: {exc}"}
        status = "error"

    ent = ""
    if spec.entity and status == "ok":
        try:
            ent = spec.entity(args, result) or ""
        except Exception:                          # noqa: BLE001
            ent = ""

    return ledger.append_step(
        conn, run_id=run_id, workspace_id=ctx.workspace_id, kind="tool",
        tool=tool_name, args=args, result=result, status=status, reason=reason,
        risk=spec.risk,
        # A tool that failed left nothing behind, so there is nothing to undo.
        undo_kind=spec.undo_kind if status == "ok" else "irreversible",
        entity=ent, gate=gate,
        undo_payload={"args": args, "result": result, "snapshot": snap},
        started_at=started,
        duration_ms=int((time.time() - started) * 1000),
    )
