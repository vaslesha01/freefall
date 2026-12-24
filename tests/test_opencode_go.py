"""OpenCode Go provider: session header, thinking off and its retry, Jev decider."""

from __future__ import annotations

import asyncio
import json

import pytest
from test_providers_plus import FRAME, collect, offline, server, sse  # noqa: F401

from freefall.commands import NORM1000
from freefall.config import Config
from freefall.decide import get_decider
from freefall.decide.base import Question
from freefall.providers import get_provider
from freefall.providers.base import ProviderError

KEY = "oc_sk_test0000secret0000value0000"
CHAT = ("POST", "/v1/chat/completions")
REPLY = sse({"choices": [{"delta": {"content": "click 500 500\n"}}]})


@pytest.fixture
def cfg(monkeypatch, server) -> Config:  # noqa: F811
    monkeypatch.setenv("OPENCODE_API_KEY", KEY)
    monkeypatch.setenv("FREEFALL_OPENCODE_GO_BASE_URL", server.url + "/v1")
    return Config()


def test_defaults_and_missing_key(monkeypatch):
    monkeypatch.delenv("OPENCODE_API_KEY", raising=False)
    monkeypatch.delenv("FREEFALL_OPENCODE_GO_BASE_URL", raising=False)
    p = get_provider("opencode-go:deepseek-v4.1-flash", Config())
    assert p.base_url == "https://opencode.ai/inference/go/openai/v1"
    assert p.coordinate_space == NORM1000
    with pytest.raises(ProviderError, match="OPENCODE_API_KEY"):
        collect(p)


def test_every_turn_of_a_provider_sends_one_session_id(offline, server, cfg):  # noqa: F811
    server.routes[CHAT] = lambda body: REPLY
    p = get_provider("opencode-go:deepseek-v4.1-flash", cfg)
    assert collect(p, images=[FRAME]) == "click 500 500\n"
    collect(p)
    collect(get_provider("opencode-go:deepseek-v4.1-flash", cfg))
    first, second, other = server.requests
    sessions = [r["headers"]["x-opencode-session"] for r in (first, second, other)]
    assert sessions[0].startswith("freefall-") and sessions[0] == sessions[1] != sessions[2]
    assert first["headers"]["authorization"] == f"Bearer {KEY}"
    assert first["headers"]["user-agent"].startswith("freefall/")
    assert first["body"]["thinking"] == {"type": "disabled"}
    assert first["body"]["messages"][-1]["content"][0]["type"] == "image_url"
    assert offline == []


def test_a_model_that_must_think_is_asked_once_more_and_remembered(offline, server, cfg):  # noqa: F811
    def route(body):
        return (400, "application/json", b'{"error":{"message":"bad thinking"}}') if "thinking" in body else REPLY

    server.routes[CHAT] = route
    p = get_provider("opencode-go:kimi-k3.2-flash", cfg)
    assert collect(p, max_tokens=600) == "click 500 500\n"
    collect(p, max_tokens=600)
    bodies = [r["body"] for r in server.requests]
    assert ["thinking" in b for b in bodies] == [True, False, False]
    assert bodies[1]["reasoning_effort"] == "low" and bodies[1]["max_tokens"] == 600 + 2048


def test_a_bad_key_is_not_retried_and_never_shown(offline, server, cfg):  # noqa: F811
    echo = json.dumps({"error": {"message": f"Invalid credential {KEY}"}}).encode()
    server.routes[CHAT] = lambda body: (401, "application/json", echo)
    with pytest.raises(ProviderError) as exc:
        collect(get_provider("opencode-go:deepseek-v4.1-flash", cfg))
    assert len(server.requests) == 1 and "401" in str(exc.value) and KEY not in str(exc.value)


def test_jev_decider_through_go(offline, server, monkeypatch):  # noqa: F811
    monkeypatch.setenv("OPENCODE_API_KEY", KEY)
    config = Config()
    config.set_key_env("typesafe", "OPENCODE_API_KEY")
    config.base_urls["typesafe"] = server.url + "/systemone/v1"
    reply = json.dumps({"answers": {"q": {"type": "noul", "noul": 0.9}}}).encode()
    server.routes[("POST", "/systemone/v1/systemone")] = lambda body: (200, "application/json", reply)
    decider = get_decider("jev:jev-1.16", config)
    (answer,) = asyncio.run(decider.decide([Question("q", "predicate", "Is it a greeting?")], text="hi"))
    assert answer.probability == 0.9
    (req,) = server.requests
    headers = {k.lower(): v for k, v in req["headers"].items()}
    assert req["body"]["model"] == "jev-1.16" and headers["authorization"] == f"Bearer {KEY}"
