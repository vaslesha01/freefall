"""Token counts out of a provider's `usage` object, under one set of names."""

from __future__ import annotations

from typing import Any


def _number(*values: Any) -> int | float | None:
    """The first real, non-negative number: servers send null, strings and NaN."""
    for v in values:
        if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v < float("inf"):
            return v
    return None


def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def read_usage(raw: Any) -> dict[str, Any]:
    """Only the fields the server reported; {} for none or a malformed object.

    `cached_tokens` is the part of `input_tokens` read from the prompt cache.
    `cost_usd` is what the request was charged. `allowance_usd` is what it took
    from an OpenCode Go subscription, and `billing` says which of the two paid.
    """
    raw = _dict(raw)
    go = _dict(raw.get("opencode"))
    cached = _dict(raw.get("prompt_tokens_details")) or _dict(raw.get("input_tokens_details"))
    thought = _dict(raw.get("completion_tokens_details")) or _dict(raw.get("output_tokens_details"))
    out = {
        "input_tokens": _number(raw.get("prompt_tokens"), raw.get("input_tokens")),
        "cached_tokens": _number(cached.get("cached_tokens"), raw.get("cached_tokens")),
        "output_tokens": _number(raw.get("completion_tokens"), raw.get("output_tokens")),
        "reasoning_tokens": _number(thought.get("reasoning_tokens"), _dict(go.get("tokens")).get("reasoning")),
        "cost_usd": _number(raw.get("cost")),
        "allowance_usd": _number(go.get("allowance")),
        "billing": go["billing_source"][:20] if isinstance(go.get("billing_source"), str) else None,
    }
    return {k: v for k, v in out.items() if v is not None}
