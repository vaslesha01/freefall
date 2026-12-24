"""Questions in a small Windows window, for runs without a terminal.

`WindowPrompt.confirm` stands in for safety/gate.py terminal_confirm: "No" is
the default, closing the window, 60 seconds without an answer and Esc twice
all mean no, and a click in the first half second is not taken for a yes. The
window is left out of screen captures, so the model never sees it.
"""

from __future__ import annotations

import asyncio
import ctypes
import re
import sys
import time
from ctypes import wintypes as w
from typing import Callable

from .commands import Command, describe_command

CONFIRM_S = 60.0
READ_S = 0.5  # a click this soon was meant for what the window covered
SETTLE_S, SETTLE_MAX_S = 0.5, 4.0
MAX_TEXT = 900
KEY_VERBS = {"type", "press", "hold", "release", "el_type"}

_CANCEL, _FIRST = 2, 100  # IDCANCEL, our first button id
_CREATED, _CLICKED, _TIMER = 0, 2, 4
_CLICK_BUTTON = 0x0400 + 102  # TDM_CLICK_BUTTON
# ALLOW_DIALOG_CANCELLATION | CALLBACK_TIMER | SIZE_TO_CONTENT
_FLAGS = 0x0008 | 0x0800 | 0x01000000
_TOPMOST, _NOSIZE, _NOMOVE, _NOACTIVATE = -1, 0x1, 0x2, 0x10
_EXCLUDE_FROM_CAPTURE = 0x11
_GA_ROOT = 2
_GWL_EXSTYLE, _WS_EX_NOACTIVATE = -20, 0x08000000
_DWMWA_CLOAKED = 14
TOP_GAP = 100  # below the pill, at 100% scaling

_CALLBACK = ctypes.CFUNCTYPE(ctypes.c_long, w.HWND, w.UINT, w.WPARAM, w.LPARAM, ctypes.c_void_p)


class _BUTTON(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("id", ctypes.c_int), ("text", w.LPCWSTR)]


class _CONFIG(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("size", w.UINT),
        ("parent", w.HWND),
        ("instance", w.HINSTANCE),
        ("flags", w.UINT),
        ("common_buttons", w.UINT),
        ("title", w.LPCWSTR),
        ("icon", ctypes.c_void_p),
        ("instruction", w.LPCWSTR),
        ("content", w.LPCWSTR),
        ("n_buttons", w.UINT),
        ("buttons", ctypes.POINTER(_BUTTON)),
        ("default", ctypes.c_int),
        ("n_radio", w.UINT),
        ("radio", ctypes.c_void_p),
        ("default_radio", ctypes.c_int),
        ("check", w.LPCWSTR),
        ("expanded", w.LPCWSTR),
        ("expanded_label", w.LPCWSTR),
        ("collapsed_label", w.LPCWSTR),
        ("footer_icon", ctypes.c_void_p),
        ("footer", w.LPCWSTR),
        ("callback", _CALLBACK),
        ("data", ctypes.c_void_p),
        ("width", w.UINT),
    ]


def _user32():
    u, i = ctypes.WinDLL("user32"), ctypes.c_int
    for f, res, args in (
        (u.GetForegroundWindow, w.HWND, []),
        (u.SetForegroundWindow, w.BOOL, [w.HWND]),
        (u.SetWindowDisplayAffinity, w.BOOL, [w.HWND, w.DWORD]),
        (u.SetWindowPos, w.BOOL, [w.HWND, w.HWND, i, i, i, i, w.UINT]),
        (u.GetWindowRect, w.BOOL, [w.HWND, ctypes.c_void_p]),
        (u.PostMessageW, w.BOOL, [w.HWND, w.UINT, w.WPARAM, w.LPARAM]),
        (u.WindowFromPoint, w.HWND, [w.POINT]),
        (u.GetAncestor, w.HWND, [w.HWND, w.UINT]),
        (u.GetCursorPos, w.BOOL, [ctypes.c_void_p]),
        (u.GetDpiForWindow, w.UINT, [w.HWND]),
        (u.IsWindowVisible, w.BOOL, [w.HWND]),
        (u.GetWindowLongPtrW, ctypes.c_ssize_t, [w.HWND, i]),
        (u.SetWindowLongPtrW, ctypes.c_ssize_t, [w.HWND, i, ctypes.c_ssize_t]),
    ):
        f.restype, f.argtypes = res, args
    return u


def ask(
    title: str,
    text: str,
    buttons: list[str],
    *,
    default: int = 0,
    check: str = "",
    timeout_s: float | None = None,
    at: tuple[int, int] | None = None,
    activate: bool = True,
    closed: Callable[[], bool] = lambda: False,
    on_open: Callable[[int], None] = lambda hwnd: None,
) -> tuple[int | None, bool]:
    """Show the question and wait. Returns the button's index, or None when it
    was closed, timed out or `closed()` turned true, and the check box. `at` is
    the middle of the top edge of the screen to open it on. `activate=False`:
    a click on it leaves the focus where it is, so a menu that was open stays."""
    from ._win32 import ensure_dpi_aware

    ensure_dpi_aware()
    u = _user32()
    before = u.GetForegroundWindow()
    opened = time.monotonic()

    def on_event(hwnd, event, wparam, lparam, data):
        if event == _CREATED:
            on_open(hwnd)
            if not activate:
                style = u.GetWindowLongPtrW(hwnd, _GWL_EXSTYLE)
                u.SetWindowLongPtrW(hwnd, _GWL_EXSTYLE, style | _WS_EX_NOACTIVATE)
            u.SetWindowDisplayAffinity(hwnd, _EXCLUDE_FROM_CAPTURE)
            x = y = 0
            flags = _NOSIZE | _NOACTIVATE
            if at is None:
                flags |= _NOMOVE
            else:
                r = w.RECT()
                u.GetWindowRect(hwnd, ctypes.byref(r))
                x, y = at[0] - (r.right - r.left) // 2, at[1] + TOP_GAP * u.GetDpiForWindow(hwnd) // 96
            u.SetWindowPos(hwnd, w.HWND(_TOPMOST), x, y, 0, 0, flags)
        elif event == _TIMER:
            if closed() or (timeout_s is not None and time.monotonic() - opened > timeout_s):
                u.PostMessageW(hwnd, _CLICK_BUTTON, _CANCEL, 0)
        elif event == _CLICKED:
            if wparam != _CANCEL and wparam != _FIRST + default and time.monotonic() - opened < READ_S:
                return 1  # S_FALSE: stays open
            if before and u.GetForegroundWindow() == hwnd:
                u.SetForegroundWindow(before)  # typing goes on where it was
        return 0

    rows = (_BUTTON * len(buttons))(*[_BUTTON(_FIRST + n, label) for n, label in enumerate(buttons)])
    config = _CONFIG(
        size=ctypes.sizeof(_CONFIG),
        flags=_FLAGS,
        title="Freefall",
        instruction=title,
        content=text,
        n_buttons=len(buttons),
        buttons=rows,
        default=_FIRST + default,
        check=check or None,
        callback=_CALLBACK(on_event),
    )
    pressed, checked = ctypes.c_int(), w.BOOL()
    show = ctypes.WinDLL("comctl32").TaskDialogIndirect
    show.restype = ctypes.c_long
    failed = show(ctypes.byref(config), ctypes.byref(pressed), None, ctypes.byref(checked))
    if failed:
        raise ctypes.WinError(failed)
    index = pressed.value - _FIRST
    return (index if 0 <= index < len(buttons) else None), bool(checked.value)


class WindowPrompt:
    """The confirmations of one run, asked in a window."""

    def __init__(self, ru: bool, ask=ask):
        self.ru, self._ask = ru, ask
        self.at: tuple[int, int] | None = None
        self.task = ""
        # Set by the run: Esc twice, and seconds since the user's last input.
        self.stopped: Callable[[], bool] = lambda: False
        self.idle_for: Callable[[], float] = lambda: float("inf")
        self._hwnd = 0
        self._busy = False

    def place(self, x: float, top: float) -> None:
        self.at = int(x), int(top)

    def is_answer(self, kind: str) -> bool:
        """Is this mouse event part of the answer, not the user taking over?
        Called as it happens, on the input monitor's thread. The way to the
        button and a click on this window are; a click anywhere else is not."""
        if not self._busy:
            return False
        if kind == "mouse_move":
            return True
        if not self._hwnd or kind != "mouse_down":
            return False
        u, p = _user32(), w.POINT()
        u.GetCursorPos(ctypes.byref(p))
        return u.GetAncestor(u.WindowFromPoint(p), _GA_ROOT) == self._hwnd

    def _text(self, cmd: Command, reason: str) -> str:
        from .indicator import describe
        from .safety.gate import CLOSE_REASON, NEXT_WINDOW_REASON

        exact = describe_command(cmd)
        if len(exact) > MAX_TEXT:
            more = len(exact) - MAX_TEXT
            exact = exact[:MAX_TEXT] + (f"… (ещё {more} симв.)" if self.ru else f"… ({more} more characters)")
        if self.ru and (risk := re.fullmatch(r"risk ([\d.]+) >= ([\d.]+)", reason)):
            reason = f"может быть опасно, риск {risk[1]} из 1"
        elif self.ru and reason.startswith(NEXT_WINDOW_REASON):
            reason = "закроется ещё одно окно" + reason.removeprefix(NEXT_WINDOW_REASON)
        elif self.ru and reason.startswith(CLOSE_REASON):
            reason = "закроет окно, вкладку или программу"
        rows = [f"{describe(cmd, self.ru)}: {exact}", f"{'Причина' if self.ru else 'Why'}: {reason}"]
        if self.task:
            rows.insert(0, f"{'Ваша задача' if self.ru else 'Your task'}: {self.task[:200]}")
        return "\n\n".join(rows)

    async def confirm(self, cmd: Command, verdict) -> bool:
        cancelled = False

        def opened(hwnd: int) -> None:
            self._hwnd = hwnd

        def show() -> bool:
            front = _front()
            answer, _ = self._ask(
                "Разрешить это действие?" if self.ru else "Allow this action?",
                self._text(cmd, verdict.reason),
                ["Да, выполнить", "Нет"] if self.ru else ["Yes, do it", "No"],
                default=1,
                timeout_s=CONFIRM_S,
                at=self.at,
                activate=False,
                closed=lambda: cancelled or self.stopped(),
                on_open=opened,
            )
            self._hwnd = 0
            if answer != 0:
                return False
            # The hand is still on the mouse: moving it now would read as
            # taking over and skip the line that was just allowed.
            until = time.monotonic() + SETTLE_MAX_S
            while self.idle_for() < SETTLE_S and time.monotonic() < until and not (cancelled or self.stopped()):
                time.sleep(0.05)
            # Keys go to the window in front: only to the one it was asked for.
            return cmd.verb not in KEY_VERBS or front is not None and _front() == front

        self._busy = True
        try:
            return await asyncio.to_thread(show)
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            self._busy, self._hwnd = False, 0


def _front() -> int | None:
    """The window keys go to, or None. A menu that closed can stay in front
    unseen (Start does): keys sent then reach nobody, or the wrong app."""
    if sys.platform != "win32":
        return None
    u, cloaked = _user32(), w.DWORD()
    hwnd = u.GetForegroundWindow()
    if not hwnd or not u.IsWindowVisible(hwnd):
        return None
    ctypes.windll.dwmapi.DwmGetWindowAttribute(w.HWND(hwnd), _DWMWA_CLOAKED, ctypes.byref(cloaked), 4)
    return None if cloaked.value else hwnd
