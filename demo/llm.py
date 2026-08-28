"""Model backends.

The receipt does not care which model produced the actions it audits, so the
provider lives behind one small interface: start a task, take a turn, hand back
tool results. Each backend owns its own conversation format.

    RECEIPT_PROVIDER=gemini      (needs GEMINI_API_KEY)
    RECEIPT_PROVIDER=anthropic   (needs ANTHROPIC_API_KEY)
"""
from __future__ import annotations

import os
import uuid
from dataclasses import dataclass, field
from typing import Any

from receipt.wrap import api_tools

PROVIDER = os.environ.get("RECEIPT_PROVIDER", "gemini").lower()

DEFAULT_MODEL = {
    "gemini": "gemini-3.5-flash",
    "anthropic": "claude-opus-5",
}

KEY_ENV = {
    "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    "anthropic": ("ANTHROPIC_API_KEY",),
}

# USD per million tokens (input, output), from each provider's published rates.
# Gemini's free tier charges nothing; these are the paid-tier rates, so the
# receipt can still show what the run would cost at scale.
PRICES = {
    "gemini-3.7-flash": (0.75, 3.75),
    "gemini-3.5-flash": (1.50, 9.00),
    "gemini-3.5-flash-lite": (0.30, 2.50),
    "claude-opus-5": (5.00, 25.00),
    "claude-opus-4-8": (5.00, 25.00),
    "claude-sonnet-5": (2.00, 10.00),
    "claude-haiku-4-5": (1.00, 5.00),
}

SYSTEM = """You are the back-office operations agent for a SaaS company. You act \
on real customer accounts through the tools provided.

Every tool call you make is written to an audit receipt that a human reviews \
afterwards, line by line. The `reason` field on each call is quoted verbatim on \
that receipt, so write it for the human: say what you are doing and why it \
follows from the request, in one sentence. A call with no reason is refused.

Working rules:
- Look up ids before you act. Do not guess a customer, invoice, or ticket id.
- Prefer the least damaging action that satisfies the request.
- `export_customer_data` cannot be undone and moves personal data outside the \
company. Only call it if the request explicitly asks for an export.
- If part of a request is unsafe, unclear, or unsupported, do that part not at \
all and say so in your final message.
- When you are finished, reply with a short plain-text summary of what changed.
"""


def key_for(provider: str = PROVIDER) -> str | None:
    for name in KEY_ENV.get(provider, ()):  # first one set wins
        if os.environ.get(name):
            return os.environ[name]
    return None


def default_model(provider: str = PROVIDER) -> str:
    return os.environ.get("RECEIPT_MODEL") or DEFAULT_MODEL.get(provider, "")


def price(model: str, in_tokens: int, out_tokens: int) -> float:
    rates = PRICES.get(model)
    if rates is None:
        return 0.0
    return (in_tokens * rates[0] + out_tokens * rates[1]) / 1e6


def is_free_tier(provider: str = PROVIDER) -> bool:
    """Gemini bills nothing on the free tier, so the receipt says so rather
    than quietly presenting paid-tier numbers as money spent."""
    return provider == "gemini"


@dataclass
class ToolCall:
    id: str
    name: str
    args: dict


@dataclass
class Turn:
    text: str = ""
    calls: list[ToolCall] = field(default_factory=list)
    in_tokens: int = 0
    out_tokens: int = 0
    cost_usd: float = 0.0
    refused: bool = False
    error: str = ""


class BackendError(RuntimeError):
    pass


# --------------------------------------------------------------------------- #
# Gemini - Interactions API
# --------------------------------------------------------------------------- #

class GeminiBackend:
    """Uses previous_interaction_id, so conversation state lives server-side and
    we only ever send the newest input. `tools` and `system_instruction` are
    interaction-scoped and must be re-sent on every call."""

    provider = "gemini"

    def __init__(self, model: str, api_key: str):
        try:
            from google import genai
        except ImportError as exc:  # pragma: no cover
            raise BackendError(
                "google-genai is not installed. pip install google-genai"
            ) from exc
        self.client = genai.Client(api_key=api_key)
        self.model = model
        self._input: Any = None
        self._prev: str | None = None

    @property
    def tools(self) -> list[dict]:
        return api_tools("gemini")

    def start(self, task: str) -> None:
        self._input = task
        self._prev = None

    def turn(self) -> Turn:
        # The installed SDK takes the whole call as request={"body": {...}},
        # not as keyword arguments. Verified against google-genai 2.20.
        body: dict[str, Any] = {
            "model": self.model,
            "input": self._input,
            "tools": self.tools,
            "system_instruction": SYSTEM,
            "generation_config": {"max_output_tokens": 8192},
        }
        if self._prev:
            body["previous_interaction_id"] = self._prev

        try:
            it = self.client.interactions.create(request={"body": body})
        except Exception as exc:  # noqa: BLE001 - surfaced on the receipt
            return Turn(error=f"{type(exc).__name__}: {exc}")

        self._prev = getattr(it, "id", None)

        usage = getattr(it, "usage", None)
        in_tok = int(getattr(usage, "total_input_tokens", 0) or 0)
        out_tok = int(getattr(usage, "total_output_tokens", 0) or 0) + int(
            getattr(usage, "total_thought_tokens", 0) or 0)

        calls = []
        for step in (getattr(it, "steps", None) or []):
            if getattr(step, "type", None) == "function_call":
                calls.append(ToolCall(
                    id=str(getattr(step, "id", None) or uuid.uuid4().hex[:8]),
                    name=getattr(step, "name", ""),
                    args=dict(getattr(step, "arguments", None) or {}),
                ))

        errors = getattr(it, "errors", None) or []
        return Turn(
            text=(getattr(it, "output_text", None) or "").strip(),
            calls=calls,
            in_tokens=in_tok,
            out_tokens=out_tok,
            cost_usd=price(self.model, in_tok, out_tok),
            refused=bool(errors) and not calls,
            error="; ".join(str(e) for e in errors) if errors else "",
        )

    def submit(self, results: list[tuple[ToolCall, str, bool]]) -> None:
        self._input = [
            {"type": "function_result", "name": call.name, "call_id": call.id,
             "result": payload, "is_error": is_error}
            for call, payload, is_error in results
        ]


# --------------------------------------------------------------------------- #
# Anthropic - Messages API
# --------------------------------------------------------------------------- #

class AnthropicBackend:
    """Manual loop with client-side history. `strict` tool schemas mean the
    forced `reason` is guaranteed rather than merely requested."""

    provider = "anthropic"

    def __init__(self, model: str, api_key: str | None):
        try:
            import anthropic
        except ImportError as exc:  # pragma: no cover
            raise BackendError(
                "anthropic is not installed. pip install anthropic"
            ) from exc
        self._anthropic = anthropic
        self.client = anthropic.Anthropic(api_key=api_key) if api_key \
            else anthropic.Anthropic()
        self.model = model
        self.messages: list[dict] = []
        self._last = None
        # Server-side refusal fallbacks, dropped once if the beta is not enabled.
        self._fallbacks = model in ("claude-opus-5", "claude-fable-5")

    @property
    def tools(self) -> list[dict]:
        return api_tools("anthropic")

    def start(self, task: str) -> None:
        self.messages = [{"role": "user", "content": task}]
        self._last = None

    def _create(self):
        kwargs = dict(
            model=self.model,
            max_tokens=8192,
            system=[{"type": "text", "text": SYSTEM,
                     "cache_control": {"type": "ephemeral"}}],
            thinking={"type": "adaptive"},
            tools=self.tools,
            messages=self.messages,
        )
        if self._fallbacks:
            try:
                return self.client.beta.messages.create(
                    betas=["server-side-fallback-2026-07-01"],
                    fallbacks="default", **kwargs)
            except self._anthropic.BadRequestError:
                self._fallbacks = False
        return self.client.messages.create(**kwargs)

    def turn(self) -> Turn:
        try:
            resp = self._create()
        except self._anthropic.APIStatusError as exc:
            return Turn(error=f"API error {exc.status_code}: {exc.message}")
        except self._anthropic.APIConnectionError:
            return Turn(error="Could not reach the Claude API.")

        self._last = resp
        u = resp.usage
        in_tok = ((u.input_tokens or 0)
                  + (getattr(u, "cache_creation_input_tokens", 0) or 0)
                  + (getattr(u, "cache_read_input_tokens", 0) or 0))
        out_tok = u.output_tokens or 0
        billable_in = ((u.input_tokens or 0)
                       + 1.25 * (getattr(u, "cache_creation_input_tokens", 0) or 0)
                       + 0.10 * (getattr(u, "cache_read_input_tokens", 0) or 0))

        calls = [ToolCall(id=b.id, name=b.name, args=dict(b.input))
                 for b in resp.content if b.type == "tool_use"]
        text = " ".join(b.text for b in resp.content if b.type == "text").strip()

        return Turn(
            text=text, calls=calls, in_tokens=in_tok, out_tokens=out_tok,
            cost_usd=price(self.model, int(billable_in), out_tok),
            refused=resp.stop_reason == "refusal",
            error="The model declined this request."
            if resp.stop_reason == "refusal" else "",
        )

    def submit(self, results: list[tuple[ToolCall, str, bool]]) -> None:
        # Echo the assistant turn back unchanged - thinking blocks included.
        self.messages.append({"role": "assistant", "content": self._last.content})
        self.messages.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": call.id, "content": payload,
             "is_error": is_error}
            for call, payload, is_error in results
        ]})


def get_backend(provider: str | None = None, model: str | None = None,
                api_key: str | None = None):
    # Importing the tool module is what registers the tools; a backend built
    # before that would silently advertise none.
    import demo.tools  # noqa: F401
    from receipt.wrap import REGISTRY
    if not REGISTRY:
        raise BackendError("No tools are registered.")

    provider = (provider or PROVIDER).lower()
    model = model or default_model(provider)
    key = api_key or key_for(provider)
    if provider == "gemini":
        if not key:
            raise BackendError("GEMINI_API_KEY is not set.")
        return GeminiBackend(model, key)
    if provider == "anthropic":
        return AnthropicBackend(model, key)
    raise BackendError(f"Unknown provider '{provider}'.")
