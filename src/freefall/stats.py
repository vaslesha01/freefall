"""`freefall stats`: tokens, turns and results over the session logs in runs/.

Reads the JSONL logs telemetry.py writes and nothing else: no network, no
key. A number the server did not report is shown as "-", never as 0.
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from statistics import median
from typing import Any

from .telemetry import RunRecordError, iter_run

SUMMED = ("input_tokens", "cached_tokens", "output_tokens", "reasoning_tokens", "cost_usd", "allowance_usd")
STAMP = re.compile(r"(\d{8}-\d{6})-[0-9a-f]{6}$")


@dataclass
class Usage:
    """Sums over requests; a field stays None until a request reports it."""

    requests: int = 0
    measured: int = 0  # requests that came with token counts
    input_tokens: int | None = None
    cached_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None
    cost_usd: float | None = None
    allowance_usd: float | None = None
    allowance_requests: int = 0  # requests that reported allowance_usd

    def add(self, usage: dict[str, Any]) -> None:
        self.requests += 1
        self.measured += usage.get("input_tokens") is not None
        self.allowance_requests += usage.get("allowance_usd") is not None
        self._sum(usage)

    def merge(self, other: Usage) -> None:
        self.requests += other.requests
        self.measured += other.measured
        self.allowance_requests += other.allowance_requests
        self._sum(asdict(other))

    def _sum(self, row: dict[str, Any]) -> None:
        for k in SUMMED:
            if row.get(k) is not None:
                setattr(self, k, (getattr(self, k) or 0) + row[k])


@dataclass
class Run:
    session: str
    started: float  # epoch seconds
    live: bool | None = None  # None: an app session, which has no `session` event
    provider: str = ""
    task: str = ""
    status: str = "unfinished"
    turns: int = 0
    commands: int = 0
    seconds: float | None = None  # first model request to the end of the run
    errors: int = 0
    ttft_ms: list[float] = field(default_factory=list)
    planner: Usage = field(default_factory=Usage)
    checks: Usage = field(default_factory=Usage)
    models: dict[str, Usage] = field(default_factory=dict)

    @property
    def total(self) -> Usage:
        u = Usage()
        u.merge(self.planner)
        u.merge(self.checks)
        return u


def _started(path: Path) -> float:
    if m := STAMP.match(path.stem):
        try:
            return time.mktime(time.strptime(m.group(1), "%Y%m%d-%H%M%S"))
        except (ValueError, OverflowError):
            pass
    return path.stat().st_mtime


def read_stats(path: Path) -> Run | None:
    """One log's numbers; None when no request was made in it. A last line cut
    by a crash is skipped; any other damage raises RunRecordError."""
    run = Run(path.stem, _started(path))
    first = None
    asked = 0
    last_turn = done_turns = done_commands = 0
    finished = False
    events = iter_run(path)
    while True:
        try:
            ev = next(events, None)
        except RunRecordError as exc:
            if not exc.unterminated:
                raise
            break
        if ev is None:
            break
        kind = ev["type"]
        if kind == "session":
            run.live, run.provider = ev.get("live"), str(ev.get("provider") or "")
        elif kind == "turn":
            asked += 1
            last_turn = max(last_turn, ev.get("turn") or 0)
            first = ev.get("t") if first is None else first
            if not run.task and (m := re.match(r"Task: (.*)", str(ev.get("context") or ""))):
                run.task = m.group(1).strip()
        elif kind == "turn_done":
            # Logs from before `usage` was recorded have the two counts only.
            usage = ev.get("usage") or {k: ev.get(k) for k in ("input_tokens", "output_tokens")}
            run.planner.add(usage)
            run.models.setdefault(run.provider or "planner", Usage()).add(usage)
            run.commands += ev.get("commands") or 0
            if ev.get("ttft_ms") is not None:
                run.ttft_ms.append(ev["ttft_ms"])
        elif kind == "decider_request":
            usage = ev.get("usage") or {}
            run.checks.add(usage)
            run.models.setdefault(str(ev.get("backend") or "decider"), Usage()).add(usage)
            run.errors += not ev.get("ok", True)
        elif kind == "provider_error":
            run.errors += 1
        elif kind == "run_done":
            finished = True
            run.status = str(ev.get("status") or "")
            done_turns += ev.get("turns") or 0
            done_commands += ev.get("commands") or 0
            if first is not None and ev.get("t") is not None:
                run.seconds = round(ev["t"] - first, 3)
    # A request that was stopped or failed has a `turn` and no `turn_done`.
    lost = max(0, asked - run.planner.requests)
    run.planner.requests += lost
    if lost:
        run.models.setdefault(run.provider or "planner", Usage()).requests += lost
    run.turns = done_turns if finished else last_turn
    run.commands = done_commands if finished else run.commands
    return run if run.planner.requests or run.checks.requests else None


def load(runs_dir: str | Path, since: float = 0.0) -> tuple[list[Run], list[str]]:
    """Every run started at or after `since`, oldest first, and one line per
    log that could not be read."""
    runs, bad = [], []
    for path in Path(runs_dir).glob("*.jsonl"):
        try:
            if path.is_file() and (run := read_stats(path)) and run.started >= since:
                runs.append(run)
        except (RunRecordError, OSError, TypeError, ValueError, AttributeError) as exc:
            bad.append(f"{path.name}: {exc}")
    return sorted(runs, key=lambda r: (r.started, r.session)), sorted(bad)


def total(usages: Iterable[Usage]) -> Usage:
    out = Usage()
    for u in usages:
        out.merge(u)
    return out


def _n(value: int | float | None) -> str:
    return "-" if value is None else f"{value:,.0f}"


def _usd(value: float | None) -> str:
    return "-" if value is None else f"${value:.4f}"


def _table(head: list[str], rows: list[list[str]], left: set[int]) -> list[str]:
    widths = [max(len(r[i]) for r in [head, *rows]) for i in range(len(head))]
    lines = []
    for row in [head, ["-" * w for w in widths], *rows]:
        cells = (c.ljust(w) if i in left else c.rjust(w) for i, (c, w) in enumerate(zip(row, widths, strict=True)))
        lines.append("  ".join(cells).rstrip())
    return lines


def _tokens(u: Usage) -> list[str]:
    return [_n(u.input_tokens), _n(u.cached_tokens), _n(u.output_tokens), _usd(u.allowance_usd)]


def run_line(run: Run) -> str:
    """The one-line summary printed at the end of `freefall run`."""

    def part(name: str, u: Usage) -> str:
        cached = f" ({_n(u.cached_tokens)} cached)" if u.cached_tokens else ""
        return f"{name} {_n(u.input_tokens)} in{cached} / {_n(u.output_tokens)} out in {u.requests} request(s)"

    parts = [part("planner", run.planner)]
    if run.checks.requests:
        parts.append(part("checks", run.checks))
    if run.total.allowance_usd is not None:
        parts.append(f"Go allowance {_usd(run.total.allowance_usd)}")
    return "tokens: " + "; ".join(parts)


def report(runs: list[Run], last: int) -> list[str]:
    counts = ["input", "cached", "output", "Go $"]
    shown = runs[-last:] if last > 0 else runs
    rows = [
        [
            time.strftime("%Y-%m-%d %H:%M", time.localtime(r.started)),
            {True: "live", False: "plan"}.get(r.live, "app"),
            r.status,
            str(r.turns),
            str(r.commands),
            str(r.checks.requests) if r.checks.requests else "-",
            *_tokens(r.total),
            "-" if r.seconds is None else f"{r.seconds:.1f}",
            r.task if len(r.task) <= 40 else r.task[:39] + "\u2026",
        ]
        for r in shown
    ]
    out = [f"Sessions (last {len(shown)} of {len(runs)})" if len(shown) < len(runs) else f"Sessions ({len(runs)})"]
    out += _table(["started", "mode", "result", "turns", "cmds", "checks", *counts, "sec", "task"], rows, {0, 1, 2, 11})

    days: dict[str, list[Run]] = {}
    models: dict[str, list[Usage]] = {}
    for r in runs:
        days.setdefault(time.strftime("%Y-%m-%d", time.localtime(r.started)), []).append(r)
        for name, u in r.models.items():
            models.setdefault(name, []).append(u)
    out += ["", "By day"]
    rows = [[d, str(len(rs)), str(sum(r.turns for r in rs)), *_tokens(total(r.total for r in rs))] for d, rs in days.items()]
    out += _table(["day", "sessions", "turns", *counts], rows, {0})
    out += ["", "By model"]
    rows = [[name, str(total(us).requests), *_tokens(total(us))] for name, us in sorted(models.items())]
    out += _table(["model", "requests", *counts], rows, {0})

    t = total(r.total for r in runs)
    results: dict[str, int] = {}
    for r in runs:
        results[r.status] = results.get(r.status, 0) + 1
    ttft = [ms for r in runs for ms in r.ttft_ms]
    out += [
        "",
        f"Total: {_n((t.input_tokens or 0) + (t.output_tokens or 0))} tokens "
        f"({_n(t.input_tokens)} in, {_n(t.cached_tokens)} of them cached, {_n(t.output_tokens)} out) "
        f"in {t.requests} requests, {sum(r.turns for r in runs)} turns, {sum(r.commands for r in runs)} commands",
        "Results: " + ", ".join(f"{k} {n}" for k, n in sorted(results.items(), key=lambda kv: (-kv[1], kv[0])))
        + f"; errors {sum(r.errors for r in runs)}",
    ]
    if ttft:
        out.append(f"First word from the planner: median {median(ttft) / 1000:.2f} s")
    if t.cost_usd:
        out.append(f"Charged by the provider: {_usd(t.cost_usd)}")
    if t.allowance_usd is not None:
        out.append(
            f"OpenCode Go allowance used: {_usd(t.allowance_usd)} "
            f"(reported by {t.allowance_requests} of {t.requests} requests)"
        )
    if t.measured < t.requests:
        out.append(f"{t.requests - t.measured} request(s) stopped or failed before the server sent token counts")
    return out


def as_json(runs: list[Run]) -> dict[str, Any]:
    rows = [asdict(r) | {"started": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(r.started))} for r in runs]
    return {"runs": rows, "total": asdict(total(r.total for r in runs))}
