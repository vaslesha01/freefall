"""The element table for `freefall run` on Windows (elements.py): what the
window in front and its open menus offer, read from Windows after every frame.

The model then sees each button, tab and field by name with what it is set to,
so it can find its way in an app it has never seen, and presses it by number.
Only the window that has the keyboard is read, and of that only what lies on
the captured display: nothing the screenshot does not show.
"""

from __future__ import annotations

import asyncio
import ctypes
import threading
import time
from collections import OrderedDict
from concurrent.futures import Future
from concurrent.futures import TimeoutError as Late
from ctypes import wintypes as w
from typing import Callable

from ..elements import MAX_ELEMENTS, ElementStore, ElementTable, _clean_text, parse_table
from .mapping import Mapping
from .uia import FOCUSED, MENU, NAME, TYPE, Com, Node, Uia, UiaError, current, init_thread

CONTROLS = {
    "button", "field", "link", "tab", "menuitem", "cell", "row", "checkbox",
    "radio", "combobox", "slider", "document",
}  # fmt: skip
CONTENT = {"text", "image"}
MAX_TEXTS = 40  # labels listed after the controls
KEPT_TABLES = 12  # a turn presses from the table it was planned on, while newer ones arrive
REFRESH_S = 0.7  # focus can move with no visible change
PRESS_S = 3.0  # a press that opens a dialog may answer only when it closes
STALE = "stale_target"
_POPUPS = ("#32768", "Xaml_WindowedPopupClass", "Popup", "DropDown", "ComboLBox")

_user32, _kernel32 = ctypes.WinDLL("user32"), ctypes.WinDLL("kernel32")
_kernel32.OpenProcess.argtypes, _kernel32.OpenProcess.restype = [w.DWORD, w.BOOL, w.DWORD], w.HANDLE
_kernel32.QueryFullProcessImageNameW.argtypes = [w.HANDLE, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD)]
_kernel32.CloseHandle.argtypes = [w.HANDLE]
_ENUM = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
_user32.GetForegroundWindow.restype = w.HWND
_user32.EnumWindows.argtypes = [_ENUM, w.LPARAM]
_user32.IsWindowVisible.argtypes = [w.HWND]
_user32.GetClassNameW.argtypes = [w.HWND, w.LPWSTR, ctypes.c_int]
_user32.GetWindowThreadProcessId.argtypes = [w.HWND, ctypes.POINTER(w.DWORD)]


def window_class(hwnd: int) -> str:
    name = ctypes.create_unicode_buffer(80)
    _user32.GetClassNameW(hwnd, name, 80)
    return name.value


# As in clients/core/src/privacy.rs: nothing of a password manager is listed.
_VAULTS = ("1password", "bitwarden", "keepass", "dashlane", "lastpass", "protonpass", "credentialuibroker")


def is_vault(hwnd: int) -> bool:
    """The window belongs to a password manager, or Windows will not say."""
    pid, size, path = w.DWORD(), w.DWORD(1024), ctypes.create_unicode_buffer(1024)
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    process = _kernel32.OpenProcess(0x1000, False, pid.value)  # query limited information
    if not process:
        return True
    try:
        if not _kernel32.QueryFullProcessImageNameW(process, 0, path, ctypes.byref(size)):
            return True
    finally:
        _kernel32.CloseHandle(process)
    exe = "".join(c for c in path.value.rsplit("\\", 1)[-1].casefold() if c.isalnum())
    return exe.startswith(_VAULTS)


def front_windows() -> list[tuple[int, bool]]:
    """The window with the keyboard and, before it, the menus and lists its
    app has open above it: (window, is a menu)."""
    front = _user32.GetForegroundWindow()
    if not front or is_vault(front):
        return []
    thread, above = _user32.GetWindowThreadProcessId(front, None), []

    def each(hwnd, _):  # from the topmost window down
        if hwnd == front:
            return False
        if _user32.IsWindowVisible(hwnd) and _user32.GetWindowThreadProcessId(hwnd, None) == thread:
            if any(p in window_class(hwnd) for p in _POPUPS):
                above.append((hwnd, True))
        return True

    _user32.EnumWindows(_ENUM(each), 0)
    return [*above[:4], (front, False)]


def _dialog_text(n: Node) -> str:
    parts, stack = [n.name], list(reversed(n.children))
    for _ in range(80):
        if not stack:
            break
        kid = stack.pop()
        if kid.role == "text" and kid.name and kid.name not in parts:
            parts.append(kid.name)
        stack.extend(reversed(kid.children))
    return " ".join(p for p in parts if p)[:200]


def build(windows: list[tuple[Node, bool]], to_frame: Callable[[tuple], tuple]) -> tuple[list[dict], list[Com], dict]:
    """The elements of a table, their live objects, and the focused one:
    open menus and dialogs first, then the controls, those switched off, and
    the labels, each in reading order."""
    found: list[tuple[tuple, dict, Com]] = []
    focus: dict = {}

    def walk(n: Node, layer: str, dialog: str, named: str) -> None:
        nonlocal focus
        x, y, width, height = to_frame(n.rect)
        shown = not n.offscreen and width > 1 and height > 1
        if n.password:
            el = {"role": "password", "x": x, "y": y, "w": width, "h": height}
        else:
            layer = layer or ("menu" if n.type == MENU else "")
            if n.dialog and named:  # `named`: not the app's own main window
                layer, dialog = "dialog", _dialog_text(n) or dialog
            el = {"role": n.role, "title": n.name, "label": n.help if n.help != n.name else "", "id": n.id}
            el |= {"value": n.value, "x": x, "y": y, "w": width, "h": height}
            if not n.name and named:
                el["ancestor"] = named
            if dialog:
                el["dialog"] = dialog
            if layer:
                el["layer"] = layer
        if not n.enabled:
            el["enabled"] = False
        if n.focused:
            focus = el
        text = n.role in CONTENT
        # A label a button already carries, or an empty one, says nothing new.
        useful = bool(n.name.strip()) and n.name.strip() not in named if text else n.role in CONTROLS or n.password
        if shown and useful:
            order = 3 if text else 2 if not n.enabled else 0 if layer else 1
            found.append(((order, y, x), el, n.live))
        inner = n.name if n.name and (n.role in CONTROLS or not named) else named
        for kid in n.children:
            walk(kid, layer, dialog, inner or " ")

    for node, menu in windows:
        walk(node, "menu" if menu else "", "", "")
    found.sort(key=lambda f: f[0])
    texts, out, live = 0, [], []
    for (order, *_), el, com in found:
        texts += order == 3
        if order == 3 and texts > MAX_TEXTS:
            continue
        out.append({"n": len(out) + 1, **{k: v for k, v in el.items() if v != ""}})
        live.append(com)
    return out, live, focus


class WindowsElements(ElementStore):
    """Reads after each frame on its own thread; `act` presses and focuses."""

    def __init__(self, ring, loop) -> None:
        super().__init__()
        self._ring, self._loop = ring, loop
        # Session time of the last line that may have moved the keyboard focus
        # (time.monotonic), set by the brain: an older table does not count.
        self.moved_t: Callable[[], float] = lambda: 0.0
        self.focused: dict | None = None
        self.error = ""
        self._live: OrderedDict[str, dict[int, Com]] = OrderedDict()  # the last tables' objects
        self._count = 0
        self._wake, self._stop = threading.Event(), threading.Event()
        self._thread = threading.Thread(target=self._run, name="freefall-elements", daemon=True)
        self._thread.start()

    def on_frame(self, frame=None) -> None:
        self._wake.set()

    def close(self) -> None:
        self._stop.set()
        self._wake.set()

    def _run(self) -> None:
        init_thread()
        try:
            self._uia = Uia()
        except OSError as exc:
            self.error = str(exc)
            return
        while not self._stop.is_set():
            self._wake.wait(REFRESH_S)
            self._wake.clear()
            frame = self._ring.newest()
            if frame is None or self._stop.is_set():
                continue
            try:
                self._read(frame)
            except Exception as exc:  # a window that closed under the read: the next one
                self.error = f"{type(exc).__name__}: {exc}"

    def _read(self, frame) -> None:
        t, m = time.monotonic(), Mapping.for_frame(frame)
        kx, ky = m.shot_w / m.width_pt, m.shot_h / m.height_pt

        def to_frame(r: tuple) -> tuple:
            if not all(abs(v) < 1e6 for v in r):  # NaN and infinity too
                return 0, 0, 0, 0
            return (
                round((r[0] - m.origin_x) * kx),
                round((r[1] - m.origin_y) * ky),
                round(r[2] * kx),
                round(r[3] * ky),
            )

        windows = [(node, menu) for hwnd, menu in front_windows() if (node := self._uia.window(hwnd))]
        els, live, focus = build(windows, to_frame)
        self._count += 1
        # Its centre on another display: parse_table drops it, as off the frame.
        data = {"table": f"w{self._count}", "frame_seq": frame.seq, "frame": [frame.width, frame.height]}
        els = [e for e in els if 0 <= e["x"] + e["w"] // 2 < frame.width and 0 <= e["y"] + e["h"] // 2 < frame.height]
        table = parse_table(data | {"elements": els[:MAX_ELEMENTS], "truncated": len(els) > MAX_ELEMENTS})
        table.t = t
        objects = {e["n"]: live[e["n"] - 1] for e in els[:MAX_ELEMENTS]}
        if not self._stop.is_set():
            self._loop.call_soon_threadsafe(self._take, table, objects, focus)

    def _take(self, table: ElementTable, objects: dict[int, Com], focus: dict) -> None:
        last = self.latest
        self.focused = focus or None
        if last is not None and last.elements == table.elements and last.fits(table.width, table.height):
            last.frame_seq, last.t = max(last.frame_seq, table.frame_seq), table.t
            self._live[last.table] = objects
            self.received += 1
            self._changed.set()
            return
        self._live[table.table] = objects
        while len(self._live) > KEPT_TABLES:
            self._live.popitem(last=False)
        self.put(table)

    async def wait_for(self, seq: int, width: int, height: int, timeout: float = 0.3) -> ElementTable | None:
        """As the client's store, but the table must also be read after the
        last line that may have moved the focus."""
        if self._thread.is_alive():
            end = self._loop.time() + max(timeout, 0.6 if self.latest is not None else 1.5)
            while (t := self.latest) is None or t.frame_seq < seq or t.t < self.moved_t():
                left = end - self._loop.time()
                if left <= 0:
                    break
                self._wake.set()
                self._changed.clear()
                try:
                    async with asyncio.timeout(left):
                        await self._changed.wait()
                except TimeoutError:
                    break
        return self.for_frame(width, height)

    def focus_now(self) -> dict | None:
        """The element with the keyboard, unless something moved it since."""
        t = self.latest
        return self.focused if t is not None and t.t >= self.moved_t() else None

    def act(self, table: str, n: int, el: dict, press: bool) -> bool:
        """Press or focus element `n` of `table`. False: it needs a click.
        Raises ValueError (stale_target) when it is not what the model saw."""
        live = self._live.get(table, {}).get(n)
        if live is None:
            raise ValueError(f"{STALE}: the window changed")
        done: Future = Future()

        def run() -> None:
            init_thread()
            try:
                done.set_result(self._act(live, el, press))
            except Exception as exc:
                done.set_exception(exc)

        # A thread of its own that ends with the process: a press that opened
        # a dialog may be answered only when somebody closes it.
        threading.Thread(target=run, name="freefall-press", daemon=True).start()
        try:
            return done.result(PRESS_S)
        except Late:
            return True  # it opened a dialog and waits for it
        except UiaError as exc:
            raise ValueError(f"{STALE}: {exc.strerror}") from None

    @staticmethod
    def _act(live: Com, el: dict, press: bool) -> bool:
        if current(live, TYPE) is None:
            raise ValueError(f"{STALE}: it is gone")
        if el["role"] != "password" and _clean_text(current(live, NAME)) != el.get("title"):
            raise ValueError(f"{STALE}: it has another name now")  # a list reuses its rows
        if press and Uia.press(live):
            return True
        try:
            Uia.focus(live)
        except UiaError:
            return False
        if press:
            return current(live, TYPE) in (50003, 50004)  # a press on a field only focuses it
        for _ in range(10):
            if current(live, FOCUSED):
                return True
            time.sleep(0.02)
        return False
