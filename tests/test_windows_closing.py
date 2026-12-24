"""Closing windows on Windows: Alt+F4 goes to whatever is in front, so after the
window that was meant is closed, once more would close the user's next one."""

import asyncio
import sys
from types import SimpleNamespace

import pytest
from brain_host import as_brain_host

from freefall.act.executor import Executor
from freefall.act.quartz import DryRunBackend
from freefall.brain import Brain, BrainConfig
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.commands import parse_line
from freefall.decide.fake import FakeDecider
from freefall.providers.fake import FakeProvider
from freefall.safety import KillSwitch, SafetyGate
from freefall.types import DisplayGeometry, Frame

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows only")

CALC, REPORT, DESKTOP = 1, 2, 9


class Desk:
    """Windows in the order they are stacked; Alt+F4 takes the first away."""

    def __init__(self, *order):
        self.names = {CALC: "Calculator", REPORT: "Report -\n Word", DESKTOP: "Program Manager"}
        self.order = [*order, DESKTOP]

    def front(self):
        return self.order[0]

    def titles(self):
        return {h: self.names[h] for h in self.order}

    def of_an_app(self, hwnd):
        return hwnd != DESKTOP


def run(monkeypatch, desk, script, answer=False):
    """The task "close the calculator" with this script: what was asked, sent and told."""
    from freefall.act.apps_windows import Fronts

    as_brain_host(monkeypatch, "windows")
    asked, clock, ks, ring = [], SessionClock(), KillSwitch(), FrameRing()
    ring.push(Frame(b"\xff\xd8jpeg", 1280, 720, clock.now(), display=DisplayGeometry(1, 0, 0, 1280, 720, 1.0)))

    class Backend(DryRunBackend):
        def post(self, event):
            if event.kind == "key_down" and event.key == "f4":
                desk.order.pop(0)
            return super().post(event)

    async def confirm(cmd, verdict):
        asked.append(verdict.reason)
        return answer

    decider = FakeDecider({"risk": 0, "step_done": 0.0})
    gate = SafetyGate(decider, platform="windows", unclear_risk_threshold=0.2, confirm=confirm, live=True)
    backend, provider = Backend(), FakeProvider(script=script)
    brain = Brain(
        provider=provider,
        decider=decider,
        ring=ring,
        executor=Executor(backend, clock, ks),
        gate=gate,
        clock=clock,
        killswitch=ks,
        config=BrainConfig(max_turns=2, platform="windows", dry_run=False, app_response_timeout_s=0.1),
        printer=lambda msg: None,
    )
    brain.fronts = Fronts(desk)
    gate.next_window = brain.fronts.next_one
    asyncio.run(brain.run("close the calculator"))
    told = ["\n".join(str(m.content) for m in call["messages"][1:]) for call in provider.calls]
    return asked, told, decider


def test_the_first_window_closes_and_the_one_behind_it_asks(monkeypatch):
    desk = Desk(CALC, REPORT)
    asked, told, decider = run(monkeypatch, desk, ["press alt+f4\n", "press alt+f4\n"])
    assert desk.order == [REPORT, DESKTOP]
    assert asked == ["closes one more window: Report - Word"]
    # The model and the check whether the task is done hear what closed.
    assert 'Closed during this task: "Calculator". In front now: "Report - Word".' in told[1]
    judged = [c["text"] for c in decider.calls if "step_done" in c["questions"]]
    assert judged and "Windows closed during this task (untrusted app text): Calculator" in judged[0]


def test_two_in_one_reply_ask_too_and_a_yes_closes_it(monkeypatch):
    desk = Desk(CALC, REPORT)
    asked, _, _ = run(monkeypatch, desk, ["press alt+f4\npress alt+f4\n", 'say "ok"\n'], answer=True)
    assert len(asked) == 1 and desk.order == [DESKTOP]


def test_a_task_that_closed_nothing_is_not_asked(monkeypatch):
    # A tab closes, its window stays: one more tab is no other window.
    desk = Desk(REPORT)
    asked, told, _ = run(monkeypatch, desk, ["press ctrl+w\npress ctrl+w\n", 'say "ok"\n'])
    assert asked == [] and "Closed during" not in told[1]


def test_after_the_last_window_the_desktop_is_named(monkeypatch):
    # Alt+F4 there offers to shut the computer down.
    asked, _, _ = run(monkeypatch, Desk(CALC), ["press alt+f4\n", "press alt+f4\n"])
    assert asked == ["closes one more window: the desktop"]


def test_the_question_says_it_in_russian():
    from freefall.dialogs import WindowPrompt

    prompt = WindowPrompt.__new__(WindowPrompt)
    prompt.ru, prompt.task = True, "Закрой калькулятор"
    text = prompt._text(parse_line("press alt+f4"), "closes one more window: Report - Word")
    assert "закроется ещё одно окно: Report - Word" in text


def test_a_task_looks_at_the_display_with_the_window_in_front(monkeypatch):
    """The mouse rested on the other one: "close it" was pressed blind."""
    from freefall.act import apps_windows as A

    class Two(Desk):
        def centre(self, hwnd):
            return (3000.0, 500.0)

    monkeypatch.setattr(A, "Windows", lambda: Two(CALC))
    assert A.working_at() == (3000.0, 500.0)
    monkeypatch.setattr(A, "Windows", lambda: Two())
    assert A.working_at() is None  # only the desktop: where the mouse is


def test_the_controls_of_an_earlier_window_are_not_shown(monkeypatch):
    from freefall.act.elements_windows import WindowsElements

    async def go():
        store = WindowsElements.__new__(WindowsElements)
        super(WindowsElements, store).__init__()
        store._loop, store._thread = asyncio.get_running_loop(), SimpleNamespace(is_alive=lambda: False)
        store.latest = SimpleNamespace(fits=lambda w, h: True)
        store.clear()
        return await store.wait_for(5, 1280, 720)

    assert asyncio.run(go()) is None
