"""`freefall run` on Windows: apps by name, the element table, one Esc, and
which lines still ask. No real window, key or model."""

import asyncio
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from brain_host import as_brain_host

from freefall.act.events import OSEvent
from freefall.act.executor import Executor
from freefall.brain.prompt import system_prompt
from freefall.clock import SessionClock
from freefall.commands import Command, parse_line
from freefall.config import Config, load_config
from freefall.safety import KillSwitch, SafetyGate

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows only")

APPS = {"Calculator": "calc!App", "Google Chrome": "Chrome", "Notepad": "note!App", "Uninstall Foo": "x", "Foo": "foo"}


class FakeWindows:
    def __init__(self, titles=None, front=1):
        self.open, self.now, self.raised = dict(titles or {}), front, []

    def titles(self):
        return dict(self.open)

    def front(self):
        return self.now

    def to_front(self, hwnd):
        self.raised.append(hwnd)
        self.now = hwnd
        return True

    def centre(self, hwnd):
        return (hwnd * 10.0, 5.0)


def make_apps(windows, on_start=lambda what: None):
    from freefall.act.apps_windows import Apps

    started = []

    def start(what):
        started.append(what)
        on_start(what)

    apps = Apps(load=lambda: APPS, start=start, language="English", windows=windows)
    return apps, started


# ------------------------------------------------------------- open "Name"


@pytest.mark.parametrize(
    "said, name",
    [("Calculator", "Calculator"), ("chrome", "Google Chrome"), ("calc", "Calculator"), ("Calculater", "Calculator")],
)
def test_finds_the_app_a_person_means(said, name):
    from freefall.act.apps_windows import find

    assert find(said, APPS) == name
    assert find("foo", APPS) == "Foo"  # never its uninstaller


def test_a_name_in_another_language_tells_the_model_which_one_to_use():
    apps, _ = make_apps(FakeWindows())
    assert "Windows is in English" in apps.problem("калькулятор")
    assert apps.problem("Calculator") is None


@pytest.mark.parametrize("what", ["C:\\Windows\\cmd.exe", "\\\\host\\share", "file:///c:/x", "mailto:a@b.c"])
def test_paths_and_other_links_never_open(what):
    apps, started = make_apps(FakeWindows())
    assert apps.problem(what)
    with pytest.raises(ValueError):
        apps.open(what)
    assert started == []


def test_the_new_window_comes_to_the_front_and_its_display_is_reported():
    windows, seen = FakeWindows({1: "Editor"}), []
    apps, started = make_apps(windows, lambda what: windows.open.update({7: "Calculator"}))
    apps.on_window = seen.append
    assert apps.open("calculator") == ("app", "Calculator")
    assert started == ["shell:AppsFolder\\calc!App"] and windows.raised == [7] and seen == [(70.0, 5.0)]


def test_an_open_app_comes_forward_instead_of_opening_twice():
    windows = FakeWindows({1: "How to use Calculator - Google Chrome", 4: "Calculator"})
    apps, started = make_apps(windows)
    apps.open("Calculator")
    assert started == [] and windows.raised == [4]


def test_a_stopped_run_raises_no_window():
    windows = FakeWindows({4: "Calculator"})
    apps, _ = make_apps(windows)
    apps.stopped = lambda: True
    apps.open("Calculator")
    assert windows.raised == []


# ------------------------------------------------------------ the element table


def node(role, name="", rect=(0, 0, 50, 20), children=(), **k):
    from freefall.act.uia import Node

    return Node(live=object(), role=role, type=k.pop("type", 0), name=name, rect=rect, children=list(children), **k)


def table_of(*windows):
    from freefall.act.elements_windows import build

    return build(list(windows), lambda r: tuple(round(v) for v in r))


def test_the_table_lists_menus_first_and_what_controls_are_set_to():
    main = node(
        "window",
        "App",
        children=[
            node("text", "Mode", (0, 0, 40, 10)),
            node("tab", "Standard", (0, 30, 50, 20), value="selected"),
            node("button", "OK", (0, 60, 50, 20), [node("text", "OK", (5, 62, 20, 10))]),
            node("button", "Greyed", (0, 5, 50, 20), enabled=False),
            node("button", "Far below", (0, 900, 50, 20), offscreen=True),
        ],
    )
    menu = node("group", "", children=[node("menuitem", "Scientific", (0, 200, 50, 20))])
    els, live, _ = table_of((menu, True), (main, False))
    assert [e["title"] for e in els] == ["Scientific", "Standard", "OK", "Greyed", "Mode"]
    assert els[0]["layer"] == "menu" and els[1]["value"] == "selected" and els[3]["enabled"] is False
    assert [e["n"] for e in els] == [1, 2, 3, 4, 5] and len(live) == 5


def test_a_password_field_is_listed_by_its_place_only():
    field = node("field", "hunter2", password=True, focused=True, value="hunter2")
    els, _, focus = table_of((node("window", "Sign in", children=[field]), False))
    assert els == [{"n": 1, "role": "password", "x": 0, "y": 0, "w": 50, "h": 20}]
    assert "hunter2" not in str(focus) and focus["role"] == "password"


def test_nothing_of_a_password_manager_is_listed(monkeypatch):
    from freefall.act import elements_windows as e

    front = e._user32.GetForegroundWindow()
    monkeypatch.setattr(e, "is_vault", lambda hwnd: True)
    assert e.front_windows() == []
    if front:  # none on a locked PC
        monkeypatch.undo()
        monkeypatch.setattr(e, "_VAULTS", ("",))  # every name begins with it
        assert e.is_vault(front)


def test_a_button_in_a_dialog_carries_the_question():
    dialog = node("window", "Delete", children=[node("text", "Delete Report 12?"), node("button", "OK")], dialog=True)
    els, _, _ = table_of((node("window", "App", children=[dialog]), False))
    ok = next(e for e in els if e["title"] == "OK")
    assert ok["dialog"] == "Delete Delete Report 12?" and ok["layer"] == "dialog"
    cmd = Command("el_press", {"el": 1, "element": ok, "table": "t"}, "press #1", 0)
    assert "Delete Report" in SafetyGate.floor(cmd)


class Posts:
    name = "fake"

    def __init__(self):
        self.events: list[OSEvent] = []

    def post(self, e):
        self.events.append(e)


@pytest.mark.parametrize("own_action, kinds", [(True, []), (False, ["mouse_move", "mouse_down", "mouse_up"])])
def test_press_by_number_clicks_only_without_an_own_action(own_action, kinds):
    class Elements:
        def act(self, table, n, el, press):
            assert (table, n, press) == ("w1", 3, True)
            return own_action

    async def main():
        backend = Posts()
        ex = Executor(backend, SessionClock(), KillSwitch(), live=True)
        ex.elements = Elements()
        el = {"role": "button", "title": "Five", "x": 10, "y": 10, "w": 40, "h": 20}
        from freefall.types import Frame

        res = await ex.execute(
            Command("el_press", {"el": 3, "element": el, "table": "w1"}, "press #3", 0), Frame(b"", 100, 100, 0.0)
        )
        assert res.error is None and res.injected
        assert [e.kind for e in backend.events if e.kind != "sleep"] == kinds

    asyncio.run(main())


def test_type_by_number_sends_no_key_when_the_field_changed():
    class Elements:
        def act(self, *a):
            raise ValueError("stale_target: it has another name now")

    async def main():
        backend = Posts()
        ex = Executor(backend, SessionClock(), KillSwitch(), live=True)
        ex.elements = Elements()
        cmd = Command("el_type", {"el": 1, "element": {}, "table": "w1", "text": "hi"}, 'type #1 "hi"', 0)
        res = await ex.execute(cmd, None)
        assert res.error.startswith("stale_target") and backend.events == []

    asyncio.run(main())


def test_reading_and_pressing_a_real_control_of_this_process():
    """A window of our own that nobody sees: the real UI Automation."""
    import ctypes
    from ctypes import wintypes as w

    from freefall.act import uia

    u = ctypes.WinDLL("user32")
    u.CreateWindowExW.restype = w.HWND
    u.CreateWindowExW.argtypes = [w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD, *[ctypes.c_int] * 4, w.HWND, *[w.LPVOID] * 3]
    u.DestroyWindow.argtypes = [w.HWND]
    made, ready = [], threading.Event()

    def window():  # its thread answers the messages UI Automation sends
        # Far off every display, never activated, not on the taskbar.
        style = (0x08000080, "#32770", "Freefall test", 0x90000000, -30000, -30000)
        top = u.CreateWindowExW(*style, 200, 100, None, None, None, None)
        u.CreateWindowExW(0, "BUTTON", "Night mode", 0x50000003, 0, 0, 100, 20, top, None, None, None)
        u.CreateWindowExW(0, "EDIT", "hunter2", 0x50000020, 0, 30, 100, 20, top, None, None, None)
        made.extend([top, ctypes.WinDLL("kernel32").GetCurrentThreadId()])
        ready.set()
        msg = w.MSG()
        while u.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            u.DispatchMessageW(ctypes.byref(msg))
        u.DestroyWindow(top)

    def read():
        uia.init_thread()
        client = uia.Uia()
        found = {n.role: n for n in client.window(made[0]).children}
        assert found["checkbox"].name == "Night mode" and found["checkbox"].value == "off"
        assert found["field"].password and found["field"].name == found["field"].value == ""
        assert client.press(found["checkbox"].live)
        assert {n.role: n for n in client.window(made[0]).children}["checkbox"].value == "on"

    owner = threading.Thread(target=window)
    owner.start()
    ready.wait(5)
    try:
        with ThreadPoolExecutor(1) as pool:
            pool.submit(read).result(20)
    finally:
        u.PostThreadMessageW(made[1], 0x12, 0, 0)  # WM_QUIT
        owner.join(5)


# ------------------------------------------------------------ what still asks


class Decider:
    text_only = False

    def __init__(self, score, name="jev"):
        self.score, self.name = score, name

    async def decide(self, questions, *, text="", images=()):
        from freefall.decide.base import Answer

        return [Answer(name=q.name, kind="score", score=self.score * (q.levels - 1)) for q in questions]


@pytest.fixture
def pc(monkeypatch):
    as_brain_host(monkeypatch, "windows")


def verdict(line, score=0.05, limit=0.2, name="jev", **k):
    gate = SafetyGate(
        Decider(score, name), threshold=0.4, unclear_risk_threshold=limit, live=True, platform="windows"
    )

    async def main():
        cmd = parse_line(line) if isinstance(line, str) else line
        return gate.ordered_verdict(cmd, await gate.assess(cmd, None, "Task: x", **k))

    return asyncio.run(main())


BLIND = "the focused element is unknown"
CHAT = {"role": "field", "title": "Message", "x": 0, "y": 0, "w": 9, "h": 9}


@pytest.mark.parametrize(
    "line, k",
    [
        ("press return", {"blind": BLIND}),
        ("press return", {"targets": [CHAT]}),
        ('type "calc app"', {}),
        ('type "one\\ntwo"', {"targets": [CHAT]}),
        ("press option+f4", {}),
        ("click 5 5", {"blind": "the element table is older than the frame"}),
    ],
)
def test_the_decider_settles_an_unclear_line_only_when_the_user_allows_it(line, k, pc):
    assert verdict(line, **k).action == "allow"
    assert verdict(line, limit=0.0, **k).action == "confirm"  # as upstream
    assert verdict(line, score=0.3, **k).action == "confirm"
    assert verdict(line, name="local", **k).action == "confirm"


@pytest.mark.parametrize("name", ["Delete", "Удалить", "Send", "Pay now"])
def test_dangerous_buttons_ask_however_low_the_score(name, pc):
    el = {"role": "button", "title": name, "x": 0, "y": 0, "w": 9, "h": 9}
    assert verdict(Command("el_press", {"el": 1, "element": el, "table": "t"}, "press #1", 0)).action == "confirm"


def test_shift_delete_asks_and_a_destructive_command_is_refused(pc):
    assert verdict("press shift+forwarddelete").action == "confirm"
    assert verdict('type "rm -rf /"').action == "deny"


# ------------------------------------------------------------------ one Esc


def test_one_esc_stops_when_the_user_chose_so():
    once, twice = KillSwitch(presses=1), KillSwitch()
    assert once.on_escape(time.monotonic()) and once.stopped
    assert not twice.on_escape(time.monotonic()) and not twice.stopped


def test_the_new_settings_are_off_by_default_and_checked(tmp_path):
    assert (Config().stop_presses, Config().unclear_risk_threshold) == (2, 0.0)
    f = tmp_path / "c.toml"
    f.write_text("stop_presses = 3\n")
    with pytest.raises(ValueError):
        load_config(f)


def test_a_cloned_folder_may_not_change_them():
    from freefall import config

    source = config._untrusted({"stop_presses": 2, "unclear_risk_threshold": 0.9})
    assert source == {}


def test_the_prompt_names_the_language_of_windows_and_how_to_explore():
    text = system_prompt(platform="windows", elements=True, windows_opens="English")
    assert "Windows is in English here" in text and "In an app you do not know" in text
    plain = system_prompt(platform="windows")
    assert "In an app you do not know" not in plain and "Press win to open Start" in plain
