"""Token accounting: usage objects, per-request log events, `freefall stats`."""

from __future__ import annotations

import asyncio
import json
import time

import pytest
from test_providers_plus import collect, offline, server, sse  # noqa: F401

from freefall.cli import main
from freefall.config import Config
from freefall.decide import get_decider
from freefall.decide.base import Question
from freefall.providers import get_provider
from freefall.stats import load, read_stats, run_line
from freefall.usage import read_usage

GO = {
    "prompt_tokens": 907,
    "completion_tokens": 8,
    "cached_tokens": 768,
    "prompt_tokens_details": {"cached_tokens": 768},
    "completion_tokens_details": {},
    "cost": 0,
    "opencode": {"billing_source": "go", "allowance": 1.677e-05, "tokens": {"input": 139, "reasoning": 0}},
}
JEV = {"input_tokens": 464, "output_tokens": 17, "cost": 0, "opencode": {"billing_source": "go", "allowance": 0.0001}}
ASK = [Question("risk", "predicate", "Is it risky?")]


def write(folder, name, *events, tail=""):
    folder.mkdir(exist_ok=True)
    path = folder / f"{name}.jsonl"
    path.write_text("".join(json.dumps({"t": 0.0, **e}) + "\n" for e in events) + tail, encoding="utf-8")
    return path


def session(live=False, provider="opencode-go:m"):
    return {"type": "session", "live": live, "provider": provider, "decider": "jev:jev-1.14"}


def turn(n, t, task="open calc"):
    return {"type": "turn", "turn": n, "t": t, "context": f"Task: {task}\nTasks:\n#1 [active] {task}"}


def turn_done(n, **usage):
    row = {"type": "turn_done", "turn": n, "commands": 2, "ttft_ms": 1500.0}
    return row | {"input_tokens": usage.get("input_tokens"), "output_tokens": usage.get("output_tokens"), "usage": usage or None}


def check(ok=True, **usage):
    return {"type": "decider_request", "backend": "typesafe:jev-1.14", "ok": ok, "ms": 500, "usage": usage}


def done(status, turns, t, commands=2):
    return {"type": "run_done", "status": status, "turns": turns, "commands": commands, "t": t}


def test_read_usage_shapes():
    assert read_usage(GO) == {
        "input_tokens": 907,
        "cached_tokens": 768,
        "output_tokens": 8,
        "reasoning_tokens": 0,
        "cost_usd": 0,
        "allowance_usd": 1.677e-05,
        "billing": "go",
    }
    assert read_usage({"input_tokens": 5, "output_tokens": 0}) == {"input_tokens": 5, "output_tokens": 0}
    for junk in (None, [], "x", {"prompt_tokens": "9", "cost": None, "opencode": [], "completion_tokens": True}):
        assert read_usage(junk) == {}
    assert read_usage({"prompt_tokens": float("nan"), "completion_tokens": -1}) == {}


def test_planner_keeps_the_usage_of_its_last_request(offline, server, monkeypatch):  # noqa: F811
    monkeypatch.setenv("OPENCODE_API_KEY", "k")
    monkeypatch.setenv("FREEFALL_OPENCODE_GO_BASE_URL", server.url + "/v1")
    replies = [sse({"choices": [{"delta": {"content": "x"}}]}, {"choices": [], "usage": GO}), sse({"choices": []})]
    server.routes[("POST", "/v1/chat/completions")] = lambda body: replies.pop(0)
    p = get_provider("opencode-go:deepseek-v4.1-flash", Config())
    collect(p)
    assert p.timing.usage == read_usage(GO) and p.timing.input_tokens == 907
    collect(p)
    assert p.timing.usage == {}


@pytest.mark.parametrize("status", [200, 500])
def test_jev_reports_every_request(offline, server, monkeypatch, status):  # noqa: F811
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    config = Config()
    config.base_urls["typesafe"] = server.url + "/v1"
    reply = json.dumps({"answers": {"risk": {"type": "noul", "noul": 0.1}}, "usage": JEV}).encode()
    server.routes[("POST", "/v1/systemone")] = lambda body: (status, "application/json", reply)
    decider, seen = get_decider("jev:jev-1.14", config), []
    decider.on_request = lambda **f: seen.append(f)
    if status == 200:
        asyncio.run(decider.decide(ASK, text="x"))
    else:
        with pytest.raises(Exception, match="500"):
            asyncio.run(decider.decide(ASK, text="x"))
    (row,) = seen
    assert row["backend"] == "typesafe:jev-1.14" and row["questions"] == ["risk"] and row["ms"] > 0
    assert row["ok"] is (status == 200) and row["usage"] == (read_usage(JEV) if status == 200 else {})


def test_structured_decider_reports_its_provider_usage(offline, server, monkeypatch):  # noqa: F811
    monkeypatch.setenv("OPENCODE_API_KEY", "k")
    monkeypatch.setenv("FREEFALL_OPENCODE_GO_BASE_URL", server.url + "/v1")
    text = json.dumps({"answers": [{"name": "risk", "type": "predicate", "probability": 0.2}]})
    server.routes[("POST", "/v1/chat/completions")] = lambda body: sse(
        {"choices": [{"delta": {"content": text}}]}, {"choices": [], "usage": GO}
    )
    decider, seen = get_decider("structured:opencode-go:m", Config()), []
    decider.on_request = lambda **f: seen.append(f)
    asyncio.run(decider.decide(ASK, text="x"))
    assert [(r["ok"], r["usage"]) for r in seen] == [(True, read_usage(GO))]


def test_one_run_adds_up_planner_and_checks(tmp_path):
    path = write(
        tmp_path,
        "20261224-230554-495060",
        session(live=True),
        check(**read_usage(JEV)),
        turn(1, 10.0),
        turn_done(1, **read_usage(GO)),
        turn(2, 12.0),
        turn_done(2, input_tokens=100, output_tokens=10),
        check(ok=False),
        turn(3, 13.0),
        {"type": "provider_error", "error": "x"},
        done("done", 3, 14.5, commands=5),
        tail='{"type": "tim',
    )
    run = read_stats(path)
    assert (run.live, run.status, run.turns, run.commands, run.seconds) == (True, "done", 3, 5, 4.5)
    assert (run.task, run.errors) == ("open calc", 2)
    assert time.strftime("%Y%m%d-%H%M%S", time.localtime(run.started)) == "20261224-230554"
    p, c = run.planner, run.checks
    assert (p.requests, p.measured, p.input_tokens, p.cached_tokens, p.output_tokens) == (3, 2, 1007, 768, 18)
    assert (c.requests, c.measured, c.input_tokens, c.output_tokens) == (2, 1, 464, 17)
    assert run.total.allowance_usd == pytest.approx(0.00011677) and run.total.allowance_requests == 2
    assert {k: v.requests for k, v in run.models.items()} == {"opencode-go:m": 3, "typesafe:jev-1.14": 2}
    assert "planner 1,007 in (768 cached) / 18 out in 3 request(s); checks 464 in / 17 out" in run_line(run)


def test_unknown_counts_are_dashes_not_zeros(tmp_path, capsys):
    write(tmp_path, "20261224-100000-aaaaaa", session(), turn(1, 1.0))
    assert main(["stats", "--runs-dir", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    row = next(line for line in out.splitlines() if "open calc" in line)
    assert row.split()[2:10] == ["plan", "unfinished", "1", "0", "-", "-", "-", "-"]
    assert "1 request(s) stopped or failed" in out


def test_report_totals_days_models_and_filters(tmp_path, capsys):
    now = time.time()
    stamp = lambda ago: time.strftime("%Y%m%d-%H%M%S", time.localtime(now - ago * 86400))  # noqa: E731
    write(tmp_path, stamp(9) + "-aaaaaa", session(), turn(1, 1.0, "old"), turn_done(1, input_tokens=1000, output_tokens=1), done("done", 1, 2.0))
    write(tmp_path, stamp(0) + "-bbbbbb", session(True), turn(1, 1.0, "new"), turn_done(1, **read_usage(GO)), check(**read_usage(JEV)), done("unverified", 1, 3.0))
    write(tmp_path, stamp(0) + "-cccccc", session())  # nobody spoke
    write(tmp_path, stamp(0) + "-dddddd", tail="{broken}\n")
    assert main(["stats", "--runs-dir", str(tmp_path)]) == 0
    got = capsys.readouterr()
    assert "Total: 2,397 tokens (2,371 in, 768 of them cached, 26 out) in 3 requests, 2 turns, 4 commands" in got.out
    assert "Sessions (2)" in got.out and "done 1, unverified 1" in got.out and "reported by 2 of 3" in got.out
    assert "dddddd.jsonl: line 1" in got.err and "cccccc" not in got.out + got.err
    assert main(["stats", "--runs-dir", str(tmp_path), "--days", "2", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert [r["task"] for r in data["runs"]] == ["new"] and data["total"]["input_tokens"] == 1371
    assert main(["stats", "--runs-dir", str(tmp_path), "--last", "1"]) == 0
    out = capsys.readouterr().out
    assert "last 1 of 2" in out and " old" not in out and "2,371 in" in out


def test_no_logs(tmp_path, capsys):
    assert main(["stats", "--runs-dir", str(tmp_path / "none")]) == 1
    assert main(["stats", "--runs-dir", str(tmp_path)]) == 0
    assert "no sessions" in capsys.readouterr().out
    assert load(tmp_path) == ([], [])
