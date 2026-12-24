"""OpenCode Go: one subscription key (OPENCODE_API_KEY), models from many labs.

Spec `opencode-go:<model id>`, e.g. `opencode-go:deepseek-v4.1-flash`. The
gateway speaks OpenAI Chat Completions for every text model it serves and
answers HTTP 400 (MissingSessionID) to a request without a session id, so each
provider instance sends its own in `x-opencode-session`.

Its Jev models work as the decider through the existing `jev:` adapter: point
the `typesafe` base URL at https://opencode.ai/inference/go/systemone/v1.
"""

from __future__ import annotations

import logging
from typing import AsyncIterator, Sequence
from uuid import uuid4

from ..commands import NORM1000
from .base import Frame, Message, ProviderError, ToolSpec
from .openai_compatible import OpenAICompatibleProvider

log = logging.getLogger(__name__)

KEY_ENV = "OPENCODE_API_KEY"
# Reasoning tokens count against max_tokens: room for a model that has to think.
REASONING_HEADROOM = 2048


class OpenCodeGoProvider(OpenAICompatibleProvider):
    vendor = "opencode-go"
    # Set after the gateway refused a request with thinking off.
    thinking_required = False

    def __init__(self, model: str, api_key: str | None, base_url: str, reasoning_effort: str = ""):
        super().__init__(model, api_key, base_url, reasoning_effort=reasoning_effort)
        self.session_id = f"freefall-{uuid4().hex}"
        if model.lower().startswith("deepseek"):
            # Same grid as providers/deepseek.py: pixels miss vertically.
            self.coordinate_space = NORM1000

    def headers(self) -> dict[str, str]:
        if not self._key:
            raise ProviderError(f"no OpenCode Go API key (set {KEY_ENV})")
        h = super().headers()
        h["x-opencode-session"] = self.session_id
        return h

    def payload(self, messages: list[Message], images: Sequence[Frame], max_tokens: int) -> dict:
        if self.thinking_required:
            p = super().payload(messages, images, max_tokens + REASONING_HEADROOM)
            p.setdefault("reasoning_effort", "low")
            return p
        p = super().payload(messages, images, max_tokens)
        if not self.reasoning_effort:
            # Thinking would delay the first command and can use up max_tokens.
            p["thinking"] = {"type": "disabled"}
        return p

    async def stream(
        self,
        messages: list[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 800,
    ) -> AsyncIterator[str]:
        try:
            async for text in super().stream(messages, images=images, tools=tools, max_tokens=max_tokens):
                yield text
            return
        except ProviderError as exc:
            # The status comes before any text, so nothing was yielded yet.
            if self.thinking_required or self.reasoning_effort or exc.status not in (400, 422):
                raise
        self.thinking_required = True
        log.warning("opencode-go: %s refused thinking off; asking once more with low reasoning effort", self.model)
        async for text in super().stream(messages, images=images, tools=tools, max_tokens=max_tokens):
            yield text


def create(model: str, config) -> OpenCodeGoProvider:
    return OpenCodeGoProvider(
        model,
        config.api_key("opencode-go"),
        config.base_url("opencode-go"),
        reasoning_effort=config.reasoning_effort,
    )
