"""The indicator's window: `python -m freefall.indicator_win`, fed by indicator.py.

A layered window that
- never takes focus and lets every click through to what is under it;
- is left out of screen captures, so the model never sees it;
- stays above borderless full-screen windows (F11, games), checked twice a
  second, and keeps still while an exclusive full-screen game owns the screen
  (Windows draws no other window over one).
It leaves when the pipe from Freefall closes.
"""

from __future__ import annotations

import ctypes
import json
import queue
import sys
import threading
import time
from ctypes import wintypes as w

from ._win32 import ensure_dpi_aware
from .indicator_view import MARGIN, Model, paint

TITLE_ON, TITLE_OFF = "Freefall indicator", "Freefall indicator (off)"
# WS_EX_LAYERED | TRANSPARENT | TOPMOST | TOOLWINDOW | NOACTIVATE
EX_STYLE = 0x00080000 | 0x00000020 | 0x00000008 | 0x00000080 | 0x08000000
WS_POPUP = 0x80000000
SW_SHOWNOACTIVATE = 4
HWND_TOPMOST = -1
# NOSIZE | NOMOVE | NOACTIVATE | NOOWNERZORDER | NOSENDCHANGING
KEEP_ON_TOP = 0x0001 | 0x0002 | 0x0010 | 0x0200 | 0x0400
GW_HWNDPREV = 3
WM_CLOSE = 0x0010
WDA_EXCLUDEFROMCAPTURE = 0x11
QUNS_RUNNING_D3D_FULL_SCREEN = 3
DWMWA_CLOAKED = 14
TOP_GAP = 8
FRAME_S, IDLE_S, CHECK_S = 0.05, 0.25, 0.5
HOLD_S = {"asked": 12.0, "error": 10.0, "stopped": 3.0}  # how long a result stays; 6 s for the rest


class BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("size", w.DWORD),
        ("width", w.LONG),
        ("height", w.LONG),
        ("planes", w.WORD),
        ("bits", w.WORD),
        ("rest", w.DWORD * 7),
    ]


class MONITORINFO(ctypes.Structure):
    _fields_ = [("size", w.DWORD), ("monitor", w.RECT), ("work", w.RECT), ("flags", w.DWORD)]


def _api():
    u, g = ctypes.WinDLL("user32", use_last_error=True), ctypes.WinDLL("gdi32")
    p, i = ctypes.c_void_p, ctypes.c_int
    for f, res, args in (
        (u.CreateWindowExW, w.HWND, [w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD, i, i, i, i, w.HWND, p, p, p]),
        (u.UpdateLayeredWindow, w.BOOL, [w.HWND, p, p, p, p, p, w.COLORREF, p, w.DWORD]),
        (u.SetWindowPos, w.BOOL, [w.HWND, w.HWND, i, i, i, i, w.UINT]),
        (u.SetWindowDisplayAffinity, w.BOOL, [w.HWND, w.DWORD]),
        (u.SetWindowTextW, w.BOOL, [w.HWND, w.LPCWSTR]),
        (u.ShowWindow, w.BOOL, [w.HWND, i]),
        (u.IsWindow, w.BOOL, [w.HWND]),
        (u.IsWindowVisible, w.BOOL, [w.HWND]),
        (u.GetWindow, w.HWND, [w.HWND, w.UINT]),
        (u.GetWindowRect, w.BOOL, [w.HWND, p]),
        (u.FindWindowW, w.HWND, [w.LPCWSTR, w.LPCWSTR]),
        (u.PostMessageW, w.BOOL, [w.HWND, w.UINT, w.WPARAM, w.LPARAM]),
        (u.PeekMessageW, w.BOOL, [p, w.HWND, w.UINT, w.UINT, w.UINT]),
        (u.MonitorFromPoint, w.HMONITOR, [w.POINT, w.DWORD]),
        (u.GetMonitorInfoW, w.BOOL, [w.HMONITOR, p]),
        (g.CreateCompatibleDC, p, [p]),
        (g.CreateDIBSection, p, [p, p, w.UINT, p, p, w.DWORD]),
        (g.SelectObject, p, [p, p]),
        (g.DeleteObject, w.BOOL, [p]),
    ):
        f.restype, f.argtypes = res, args
    return u, g


class Window:
    def __init__(self, hide_from_capture: bool = True):
        ensure_dpi_aware()
        self.u, self.g = _api()
        # A pill still showing the last run's result makes room for this one.
        while old := self.u.FindWindowW("Static", TITLE_OFF):
            self.u.PostMessageW(old, WM_CLOSE, 0, 0)
            time.sleep(0.05)
            if self.u.FindWindowW("Static", TITLE_OFF) == old:
                break
        self.hwnd = self.u.CreateWindowExW(
            EX_STYLE, "Static", TITLE_ON, WS_POPUP, 0, 0, 1, 1, None, None, None, None
        )
        if not self.hwnd:
            raise ctypes.WinError(ctypes.get_last_error())
        if hide_from_capture and not self.u.SetWindowDisplayAffinity(self.hwnd, WDA_EXCLUDEFROMCAPTURE):
            # Before Windows 10 2004. The model would see the pill and might act on it.
            raise ctypes.WinError(ctypes.get_last_error())
        self.dc = self.g.CreateCompatibleDC(None)
        self.at = w.POINT(0, 0)  # a point on the monitor Freefall looks at
        self.rect = w.RECT()
        self.shown = False
        self._tries: tuple[int, int] = (0, 0)

    def alive(self) -> bool:
        return bool(self.u.IsWindow(self.hwnd))

    def monitor(self) -> tuple[w.RECT, float]:
        """The work area there and its scale, read anew: a game may change both."""
        mon = self.u.MonitorFromPoint(self.at, 2)
        info = MONITORINFO(size=ctypes.sizeof(MONITORINFO))
        self.u.GetMonitorInfoW(mon, ctypes.byref(info))
        x, y = w.UINT(96), w.UINT(96)
        ctypes.windll.shcore.GetDpiForMonitor(w.HMONITOR(mon), 0, ctypes.byref(x), ctypes.byref(y))
        return info.work, (x.value or 96) / 96

    def show(self, img, area: w.RECT, scale: float) -> None:
        width, height = img.size
        data = img.convert("RGBa").tobytes("raw", "BGRa")
        head = BITMAPINFO(size=40, width=width, height=-height, planes=1, bits=32)
        bits = ctypes.c_void_p()
        bmp = self.g.CreateDIBSection(self.dc, ctypes.byref(head), 0, ctypes.byref(bits), None, 0)
        if not bmp:
            return
        ctypes.memmove(bits, data, len(data))
        old = self.g.SelectObject(self.dc, bmp)
        left = (area.left + area.right - width) // 2
        top = area.top + round((TOP_GAP - MARGIN) * scale)
        self.u.UpdateLayeredWindow(
            self.hwnd,
            None,
            ctypes.byref(w.POINT(left, top)),
            ctypes.byref(w.SIZE(width, height)),
            self.dc,
            ctypes.byref(w.POINT(0, 0)),
            0,
            (ctypes.c_ubyte * 4)(0, 0, 255, 1),  # AC_SRC_OVER, opaque, AC_SRC_ALPHA
            2,  # ULW_ALPHA
        )
        self.g.SelectObject(self.dc, old)
        self.g.DeleteObject(bmp)
        self.rect = w.RECT(left, top, left + width, top + height)
        if not self.shown:
            self.shown = True
            self.u.ShowWindow(self.hwnd, SW_SHOWNOACTIVATE)

    def covered_by(self) -> int:
        """The lowest visible window above the pill that overlaps it, or 0."""
        above, r = self.hwnd, w.RECT()
        while above := self.u.GetWindow(above, GW_HWNDPREV):
            if not self.u.IsWindowVisible(above) or not self.u.GetWindowRect(above, ctypes.byref(r)):
                continue
            cloaked = w.DWORD()
            ctypes.windll.dwmapi.DwmGetWindowAttribute(w.HWND(above), DWMWA_CLOAKED, ctypes.byref(cloaked), 4)
            mine = self.rect
            if (
                not cloaked.value
                and r.left < mine.right
                and r.right > mine.left
                and r.top < mine.bottom
                and r.bottom > mine.top
            ):
                return above
        return 0

    def keep_on_top(self) -> None:
        """Back above a window that went over the pill. Moves only the pill:
        nothing is activated, minimized or sent to the other window."""
        over = self.covered_by()
        if not over:
            self._tries = (0, 0)
            return
        # The Start menu and the like live in a band no normal window can reach.
        tries = self._tries[1] + 1 if self._tries[0] == over else 1
        self._tries = (over, tries)
        if tries <= 5:
            self.u.SetWindowPos(self.hwnd, w.HWND(HWND_TOPMOST), 0, 0, 0, 0, KEEP_ON_TOP)

    def pump(self) -> None:
        msg = w.MSG()
        while self.u.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
            self.u.DispatchMessageW(ctypes.byref(msg))


def exclusive_fullscreen() -> bool:
    state = ctypes.c_int()
    ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(state))
    return state.value == QUNS_RUNNING_D3D_FULL_SCREEN


def run(stream, hide_from_capture: bool = True) -> None:
    inbox: queue.Queue[dict | None] = queue.Queue()

    def read() -> None:
        for line in stream:
            try:
                inbox.put(json.loads(line))
            except ValueError:
                continue
        inbox.put(None)

    threading.Thread(target=read, daemon=True).start()
    win, model = Window(hide_from_capture), Model()
    placed = False
    leave_at = float("inf")
    checked = level = 0.0
    area, scale = win.monitor()
    drawn = None
    paused = False
    while win.alive() and time.monotonic() < leave_at:
        wait = FRAME_S if drawn and (drawn[0].animated or level > 0.02) else IDLE_S
        try:
            msg = inbox.get(timeout=wait)
            while True:
                if msg is None:
                    # Freefall ended. Without a result it was closed or crashed.
                    model.off, model.voice = True, "idle"
                    final = model.final[0] if model.final else "stopped"
                    leave_at = time.monotonic() + HOLD_S.get(final, 6.0)
                    win.u.SetWindowTextW(win.hwnd, TITLE_OFF)
                elif msg.get("k") == "place":
                    win.at, placed, checked = w.POINT(msg["x"], msg["y"]), True, 0.0
                else:
                    model.apply(msg, time.monotonic())
                msg = inbox.get_nowait()
        except queue.Empty:
            pass
        win.pump()
        now = time.monotonic()
        if now - checked >= CHECK_S and placed and win.alive():
            checked = now
            area, scale = win.monitor()
            paused = exclusive_fullscreen()
            if not paused and win.shown:
                win.keep_on_top()
        if not placed and leave_at == float("inf"):
            continue
        target = model.level if model.voice != "transcribing" and not model.off else 0.0
        level += (target - level) * (0.6 if target > level else 0.25)
        view = model.view(now)
        frame = (view, round(level, 1), scale, area.left, area.top, area.right, int(now / FRAME_S) if view.animated else 0)
        if frame != drawn and not paused and win.alive():
            drawn = frame
            win.show(paint(view, scale, now, level), area, scale)


if __name__ == "__main__":
    run(sys.stdin.buffer)
