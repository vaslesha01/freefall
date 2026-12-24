"""Starting from the desktop icon: questions in a window, stop, errors."""

from __future__ import annotations

import asyncio
import ctypes
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from freefall import cli
from freefall.act import interrupt
from freefall.commands import Command, parse_line
from freefall.indicator_view import Model
from freefall.safety import Verdict

if sys.platform != "win32":
    pytest.skip("Windows only", allow_module_level=True)

from freefall import desktop, dialogs
from freefall.dialogs import WindowPrompt

CLICK = Command("click", {"x": 1, "y": 2}, "click 1 2")
TYPE = parse_line('type "' + "x" * 2000 + '"')
RISKY = Verdict("confirm", "risk 0.72 >= 0.40", 0.72)


# ----------------------------------------------------------------- confirmations
def prompt(answer, monkeypatch, fronts=(7, 7), ru=True):
    asked, left = [], list(fronts)

    def ask(title, text, buttons, **kw):
        asked.append((title, text, buttons, kw))
        return answer, False

    monkeypatch.setattr(dialogs, "_front", lambda: left.pop(0) if left else fronts[-1])
    return WindowPrompt(ru, ask=ask), asked


@pytest.mark.parametrize("answer, ok", [(0, True), (1, False), (None, False)])
def test_only_the_yes_button_is_a_yes(monkeypatch, answer, ok):
    p, asked = prompt(answer, monkeypatch)
    p.task = "удали файл"
    assert asyncio.run(p.confirm(CLICK, RISKY)) is ok
    title, text, buttons, kw = asked[0]
    assert buttons == ["Да, выполнить", "Нет"] and kw["default"] == 1 and kw["timeout_s"] == 60
    assert text == "Ваша задача: удали файл\n\nКлик: click 1 2\n\nПричина: может быть опасно, риск 0.72 из 1"


def test_long_text_says_how_much_is_not_shown(monkeypatch):
    p, asked = prompt(1, monkeypatch, ru=False)
    asyncio.run(p.confirm(TYPE, RISKY))
    assert "more characters)" in asked[0][1] and len(asked[0][1]) < 1200


def test_keys_are_refused_when_another_window_came_forward(monkeypatch):
    p, _ = prompt(0, monkeypatch, fronts=(7, 8))
    assert asyncio.run(p.confirm(TYPE, RISKY)) is False
    p, _ = prompt(0, monkeypatch, fronts=(7, 8))
    assert asyncio.run(p.confirm(CLICK, RISKY)) is True


def test_after_a_yes_it_waits_for_the_hand_to_leave_the_mouse(monkeypatch):
    p, _ = prompt(0, monkeypatch)
    moved = time.monotonic()
    p.idle_for = lambda: time.monotonic() - moved
    asyncio.run(p.confirm(CLICK, RISKY))
    assert dialogs.SETTLE_S <= time.monotonic() - moved < 2


def test_a_cancelled_run_closes_the_window():
    closed = threading.Event()

    def ask(*a, closed=None, **kw):
        while not closed():
            time.sleep(0.01)
        done.set()
        return None, False

    done = threading.Event()

    async def go():
        task = asyncio.ensure_future(WindowPrompt(True, ask=ask).confirm(CLICK, RISKY))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    assert done.wait(2) and not closed.is_set()


def test_the_way_to_the_button_is_no_takeover():
    seen = []

    async def go():
        brain = SimpleNamespace(takeovers=0, interrupt=lambda reason, key, at: seen.append(reason))
        p = WindowPrompt(True)
        hook = cli.watch_user_input(brain, SimpleNamespace(), asyncio.get_running_loop(), p)
        hook("mouse_move")
        p._busy = True  # the question is open
        for kind in ("mouse_move", "scroll", "key_down"):
            hook(kind)
        p._busy = False
        hook("mouse_down")
        await asyncio.sleep(0.01)

    asyncio.run(go())
    # Keys are judged by the brain, as at the terminal.
    assert seen == ["user mouse_move", "user scroll", "user key_down", "user mouse_down"]


def test_the_pill_points_to_the_window():
    m = Model()
    m.apply({"k": "init", "live": True, "ru": True, "window": True}, 0.0)
    m.apply({"k": "state", "s": "waiting", "text": "Клик"}, 0.0)
    assert m.view(0.0).detail == "Клик\nОтветьте в окошке ниже"
    m.apply({"k": "final", "s": "error", "text": ""}, 1.0)
    assert m.view(1.0).detail == "Подробности в окошке"


# -------------------------------------------------------------------- the icon
@pytest.fixture
def icon(monkeypatch, tmp_path):
    """desktop.main with the window, the name and the run replaced."""
    box = SimpleNamespace(answers=[], asked=[], argv=[], first=True, stopped_other=False, code=0, one=None)

    class One:
        stopping = False

        def __init__(self):
            self.first = box.first
            box.one = self

        def on_stop(self, stop): ...
        def close(self): ...
        def stop_other(self):
            box.stopped_other = True

    def ask(title, text, buttons, **kw):
        box.asked.append((title, text, kw))
        return box.answers.pop(0)

    def run(argv):
        box.argv.append(argv)
        print("one\n\ntwo\nthree\nwhat went wrong")
        if isinstance(box.code, BaseException):
            raise box.code
        return box.code

    monkeypatch.setenv("FREEFALL_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(desktop, "OneAtATime", One)
    monkeypatch.setattr(desktop, "ask", ask)
    monkeypatch.setattr("freefall.config.load_config", lambda: SimpleNamespace(stt_language="ru", stop_presses=2))
    monkeypatch.setattr(desktop.os, "startfile", lambda p: box.asked.append(("opened", p, {})))
    out, err = sys.stdout, sys.stderr
    box.start = lambda key="": desktop.main(tmp_path / "runs" / "desktop.log", lambda: key, run)
    yield box
    sys.stdout, sys.stderr = out, err


def test_live_only_after_the_yes_button_and_remembered_on_request(icon):
    icon.answers = [(1, False), (0, True)]
    assert icon.start() == 0 and "--live" not in icon.argv[0]
    assert icon.start() == 0 and icon.argv[1][-2:] == ["--live", "--yes-live"]
    assert icon.start() == 0 and icon.argv[2] == icon.argv[1] and len(icon.asked) == 2
    assert all({"--voice", "--indicator", "--ask-in-window"} <= set(a) for a in icon.argv)


def test_closing_the_first_window_starts_nothing(icon):
    icon.answers = [(None, True)]
    assert icon.start() == 0 and icon.argv == [] and desktop.saved_mode() == ""


@pytest.mark.parametrize("answer, stopped", [(0, True), (1, False), (None, False)])
def test_a_second_double_click_offers_to_stop(icon, answer, stopped):
    icon.first, icon.answers = False, [(answer, False)]
    assert icon.start() == 0 and icon.argv == [] and icon.stopped_other is stopped


def test_the_second_start_can_forget_the_saved_choice(icon):
    icon.answers = [(1, True)]
    icon.start()
    assert desktop.saved_mode() == "plan"
    icon.first, icon.answers = False, [(1, True)]
    icon.start()
    assert desktop.saved_mode() == ""


@pytest.mark.parametrize(
    "code, shown",
    [
        (2, "two\nthree\nwhat went wrong"),
        (SystemExit("No key for speech"), "No key for speech"),
        (ValueError("broken"), "ValueError: broken"),
        (1, None),  # the pill already says how it ended
        (130, None),
        (KeyboardInterrupt(), None),
    ],
)
def test_what_went_wrong_is_shown_without_a_terminal(icon, code, shown):
    icon.answers, icon.code = [(1, False), (0, False)], code
    icon.start()
    assert [text for _, text, _ in icon.asked[1:]] == ([shown] if shown else [])


def test_a_missing_key_is_shown_and_the_log_opens(icon):
    icon.answers = [(1, False)]
    assert icon.start("no key") == 2 and icon.argv == []
    assert icon.asked[0][1] == "no key" and icon.asked[1][0] == "opened"


def test_only_one_runs_and_the_other_can_stop_it():
    name, hit = f"Local\\FreefallTest{time.monotonic_ns()}", threading.Event()
    one, two = desktop.OneAtATime(name), desktop.OneAtATime(name)
    assert one.first and not two.first
    one.on_stop(hit.set)
    two.stop_other()
    assert hit.wait(2) and one.stopping
    one.close(), two.close()
    assert desktop.OneAtATime(name).first


def test_the_dialog_layout_matches_windows():
    # commctrl.h packs these structures to one byte.
    assert (ctypes.sizeof(dialogs._CONFIG), ctypes.sizeof(dialogs._BUTTON)) == (160, 12)


# ------------------------------------------------------------ Esc while listening
def test_esc_twice_ends_a_run_that_still_listens(monkeypatch, tmp_path):
    ended = []

    class Monitor(interrupt.UserInputMonitor):
        def start(self):
            threading.Timer(0.3, lambda: [self.handle("key_down", interrupt.ESC_KEYCODE, False) for _ in "12"]).start()
            return self

        def stop(self): ...

    class Capturer:
        def __init__(self, *a, **kw): ...
        def start(self): ...
        def stop(self): ...

    async def listen(*a):
        try:
            await asyncio.sleep(20)
        finally:
            ended.append("microphone closed")

    monkeypatch.setattr(interrupt, "UserInputMonitor", Monitor)
    monkeypatch.setattr("freefall.capture.capturer.Capturer", Capturer)
    monkeypatch.setattr("freefall.audio.local_speech.problem", lambda spec: "")
    monkeypatch.setattr(cli, "_voice_start", listen)
    monkeypatch.setenv("FREEFALL_DATA_DIR", str(tmp_path))
    t = time.monotonic()
    argv = ["run", "--voice", "--provider", "fake:demo", "--decider", "local", "--runs-dir", str(tmp_path / "runs")]
    assert cli.main(argv) == 130
    assert ended == ["microphone closed"] and time.monotonic() - t < 10
