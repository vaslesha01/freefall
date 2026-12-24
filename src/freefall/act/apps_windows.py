"""`open "Name"` for `freefall run` on Windows.

Apps come from the Start menu's own list and start through the shell, with no
key pressed: typing into Start depends on what has focus and on the language
Windows is in ("калькулятор" finds a web search on an English one). An app
that is open already comes to the front instead of opening twice. Only that
list and http(s) links open, never a path or a command.
"""

from __future__ import annotations

import ctypes
import difflib
import json
import os
import re
import subprocess
import threading
import time
from ctypes import wintypes as w
from typing import Callable

LIST_S = 10
WINDOW_S = 10.0  # how long an app may take to show its window
CLOSE_S = 0.6  # how long a window that was told to close may take
REMOVERS = re.compile(r"(?i)\b(uninstall|remove|удал\w*|деинсталл\w*)\b")
LINK = re.compile(r"(?i)^https?://\S+$")


def start_menu_apps() -> dict[str, str]:
    """Every name in the Start menu's app list and its id."""
    shell = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), r"System32\WindowsPowerShell\v1.0\powershell.exe")
    script = "[Console]::OutputEncoding=[Text.Encoding]::UTF8; ConvertTo-Json -Compress @(Get-StartApps)"
    out = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=LIST_S,
        creationflags=0x08000000,  # CREATE_NO_WINDOW
        check=True,
    ).stdout
    return {a["Name"]: a["AppID"] for a in json.loads(out.decode("utf-8-sig")) if a.get("Name") and a.get("AppID")}


def windows_language() -> str:
    """The language Windows shows its menus and app names in, in English."""
    k, name = ctypes.WinDLL("kernel32"), ctypes.create_unicode_buffer(80)
    k.GetLocaleInfoW(k.GetUserDefaultUILanguage(), 0x1001, name, 80)  # LOCALE_SENGLISHLANGUAGENAME
    return name.value or "English"


def _words(name: str) -> list[str]:
    return re.findall(r"\w+", name.casefold())


def find(name: str, apps: dict[str, str]) -> str | None:
    """The app `name` means: that name, else the shortest one with all its
    words ("Chrome": Google Chrome) or their beginnings ("calc"), else a
    misspelling of one."""
    want = _words(name)
    if not want:
        return None
    usable = [a for a in apps if REMOVERS.search(name) or not REMOVERS.search(a)]
    for a in usable:
        if _words(a) == want:
            return a
    with_all = [a for a in usable if set(want) <= set(_words(a))]
    if with_all:
        return min(with_all, key=len)
    begins = [a for a in usable if len(want[0]) > 2 and all(any(w.startswith(x) for w in _words(a)) for x in want)]
    if begins:
        return min(begins, key=len)
    near = difflib.get_close_matches(" ".join(want), {" ".join(_words(a)): a for a in usable}, 1, 0.85)
    return next((a for a in usable if near and " ".join(_words(a)) == near[0]), None)


def is_window_of(title: str, name: str) -> bool:
    """A window title as apps write it: "Calculator", "notes.txt - Notepad",
    "Telegram (3)". Not a page about the app in a browser."""
    title, name = title.casefold().strip(), name.casefold().strip()
    if title == name or re.fullmatch(re.escape(name) + r" \(\d+\)", title):
        return True
    return re.search(r"[-–—|] " + re.escape(name) + r"$", title) is not None


# The desktop, the taskbar, Start, search and notifications.
SHELL = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd", "Windows.UI.Core.CoreWindow"}


class Windows:
    """The windows on the desktop, and bringing one to the front."""

    def __init__(self) -> None:
        self._u, self._dwm = ctypes.WinDLL("user32"), ctypes.WinDLL("dwmapi")
        self._each = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
        self._u.GetForegroundWindow.restype = w.HWND
        for name in ("IsWindowVisible", "IsIconic", "SetForegroundWindow", "BringWindowToTop"):
            getattr(self._u, name).argtypes = [w.HWND]
        self._u.GetClassNameW.argtypes = [w.HWND, w.LPWSTR, ctypes.c_int]
        self._u.GetWindow.argtypes, self._u.GetWindow.restype = [w.HWND, w.UINT], w.HWND
        self._u.EnumWindows.argtypes = [self._each, w.LPARAM]
        self._u.GetWindowTextW.argtypes = [w.HWND, w.LPWSTR, ctypes.c_int]
        self._u.GetWindowRect.argtypes = [w.HWND, ctypes.POINTER(w.RECT)]
        self._u.ShowWindow.argtypes = [w.HWND, ctypes.c_int]
        self._u.GetWindowThreadProcessId.argtypes = [w.HWND, ctypes.POINTER(w.DWORD)]
        self._u.AttachThreadInput.argtypes = [w.DWORD, w.DWORD, w.BOOL]
        self._dwm.DwmGetWindowAttribute.argtypes = [w.HWND, w.DWORD, ctypes.c_void_p, w.DWORD]

    def front(self) -> int:
        return self._u.GetForegroundWindow() or 0

    def titles(self) -> dict[int, str]:
        """The windows a person sees, topmost first, by handle."""
        out: dict[int, str] = {}

        def each(hwnd, _):
            text, cloaked, r = ctypes.create_unicode_buffer(300), w.DWORD(), w.RECT()
            if not self._u.IsWindowVisible(hwnd) or not self._u.GetWindowTextW(hwnd, text, 300):
                return True
            self._dwm.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloaked), 4)  # DWMWA_CLOAKED
            self._u.GetWindowRect(hwnd, ctypes.byref(r))
            if not cloaked.value and (self._u.IsIconic(hwnd) or r.right - r.left > 60 and r.bottom - r.top > 40):
                out[hwnd] = text.value
            return True

        self._u.EnumWindows(self._each(each), 0)
        return out

    def of_an_app(self, hwnd: int) -> bool:
        """An app's own window: not a dialog, the desktop, the taskbar or Start."""
        name = ctypes.create_unicode_buffer(80)
        self._u.GetClassNameW(hwnd, name, 80)
        return bool(name.value) and name.value not in SHELL and not self._u.GetWindow(hwnd, 4)  # GW_OWNER

    def centre(self, hwnd: int) -> tuple[float, float]:
        r = w.RECT()
        self._u.GetWindowRect(hwnd, ctypes.byref(r))
        return (r.left + r.right) / 2, (r.top + r.bottom) / 2

    def to_front(self, hwnd: int) -> bool:
        """Windows lets a program in the background raise a window only with
        the leave of the one in front: joining its input queue has it."""
        if self._u.IsIconic(hwnd):
            self._u.ShowWindow(hwnd, 9)  # SW_RESTORE
        me = ctypes.WinDLL("kernel32").GetCurrentThreadId()
        for _ in range(4):
            if self.front() == hwnd:
                return True
            other = self._u.GetWindowThreadProcessId(self.front(), None)
            joined = other and other != me and self._u.AttachThreadInput(me, other, True)
            try:
                self._u.BringWindowToTop(hwnd)
                self._u.SetForegroundWindow(hwnd)
            finally:
                if joined:
                    self._u.AttachThreadInput(me, other, False)
            time.sleep(0.05)
        return self.front() == hwnd


class Fronts:
    """The windows a task had in front. A close shortcut goes to whatever is in
    front: once the window that was meant is gone, that is the next one."""

    def __init__(self, windows: Windows) -> None:
        self.windows = windows
        self._had: dict[int, str] = {}

    def note(self) -> int:
        """Remember the window in front now."""
        hwnd = self.windows.front()
        if hwnd and self.windows.of_an_app(hwnd):
            self._had[hwnd] = self._name(self.windows.titles().get(hwnd) or self._had.get(hwnd, ""))
        return hwnd

    def settle(self, hwnd: int) -> None:
        """Wait until a close shortcut took this window away, or it asks something."""
        end = time.monotonic() + CLOSE_S
        while time.monotonic() < end and self.windows.front() == hwnd:
            time.sleep(0.03)

    def closed(self) -> list[str]:
        """Names of those that are gone."""
        now = self.windows.titles() if self._had else {}
        return [name for hwnd, name in self._had.items() if hwnd not in now]

    def next_one(self) -> str:
        """The window a close shortcut would hit now, if one is gone already."""
        return self.in_front() if self.closed() else ""

    def in_front(self) -> str:
        hwnd = self.windows.front()
        return self._name(self.windows.titles().get(hwnd, "") if self.windows.of_an_app(hwnd) else "the desktop")

    @staticmethod
    def _name(title: str) -> str:
        return " ".join(title.split())[:80] or "a window without a name"


def working_at() -> tuple[float, float] | None:
    """The centre of the app window in front, None when there is none."""
    windows = Windows()
    hwnd = windows.front()
    return windows.centre(hwnd) if hwnd in windows.titles() and windows.of_an_app(hwnd) else None


class Apps:
    def __init__(
        self,
        load: Callable[[], dict[str, str]] = start_menu_apps,
        start: Callable[[str], None] | None = None,
        language: str | None = None,
        windows: Windows | None = None,
    ):
        self._load, self._start = load, start or os.startfile
        self.language = language or windows_language()
        self.windows = windows or Windows()
        self.stopped: Callable[[], bool] = lambda: False
        self.on_window: Callable[[tuple[float, float]], None] = lambda centre: None
        self._apps: dict[str, str] = {}
        self._error = ""
        self._reader = threading.Thread(target=self._read, name="freefall-apps", daemon=True)
        self._reader.start()  # takes about a second: before the first request

    def _read(self) -> None:
        try:
            self._apps = self._load()
        except Exception as exc:
            self._error = f"cannot read the list of apps ({type(exc).__name__})"

    def problem(self, text: str) -> str | None:
        """Why `open "text"` cannot run, for the model, or None."""
        text = text.strip()
        if LINK.match(text):
            return None
        if "://" in text or re.match(r"(?i)^([a-z]:[\\/]|\\\\|mailto:)", text):
            return "open takes an app's name or an http(s) link here"
        self._reader.join(LIST_S)
        if self._error or not self._apps:
            return f"{self._error or 'the list of apps is empty'}. Press win and type the name instead"
        if find(text, self._apps):
            return None
        return f'no app is called "{text}". Windows is in {self.language} here: write the name it has there'

    def open(self, text: str) -> tuple[str, str]:
        """Open it and wait until its window is in front. Returns (app | url,
        what was opened)."""
        text = text.strip()
        if why := self.problem(text):
            raise ValueError(why)
        before, front = self.windows.titles(), self.windows.front()
        if LINK.match(text):
            kind, name = "url", text
            self._start(text)
        else:
            kind, name = "app", find(text, self._apps)
            open_now = next((h for h, title in before.items() if is_window_of(title, name)), None)
            if open_now is not None:
                self._show(open_now)
                return kind, name
            self._start("shell:AppsFolder\\" + self._apps[name])
        end = time.monotonic() + WINDOW_S
        while time.monotonic() < end and not self.stopped():
            time.sleep(0.1)
            now = self.windows.front()
            new = next((h for h in self.windows.titles() if h not in before), None)
            if new is not None:
                self._show(new)
                break
            if now != front and now in before:
                self._show(now)  # it was running and came forward by itself
                break
        return kind, name

    def _show(self, hwnd: int) -> None:
        if not self.stopped():
            self.windows.to_front(hwnd)
            self.on_window(self.windows.centre(hwnd))
