"""Windows UI Automation through ctypes: the buttons, fields, tabs and switches
of a window as the app itself describes them, and pressing one without the
pointer. No dependency: IUIAutomation is called by its vtable.

Every object is made in the multithreaded apartment (`init_thread`), so any
thread that called it may use it. The mapping to roles is the Rust client's
(clients/windows/src/uia.rs), so the safety gate reads both alike. The text of
a password field is never read, nor anything under one.
"""

from __future__ import annotations

import ctypes
import uuid
from ctypes import POINTER, byref, c_double, c_int, c_long, c_uint, c_void_p
from ctypes import wintypes as w
from dataclasses import dataclass, field

MAX_NODES, MAX_DEPTH = 2500, 40
MAX_VALUES = 40  # text fields whose text is read, each a call into the app

ROLES = {
    50000: "button",
    50002: "checkbox",
    50003: "combobox",
    50004: "field",
    50005: "link",
    50006: "image",
    50007: "row",
    50011: "menuitem",
    50013: "radio",
    50015: "slider",
    50016: "slider",
    50019: "tab",
    50020: "text",
    50024: "row",
    50029: "cell",
    50030: "document",
    50031: "button",
    50032: "window",
}
MENU, WINDOW = 50009, 50032

RECT, PID, TYPE, NAME, FOCUSED, ENABLED = 30001, 30002, 30003, 30005, 30008, 30010
AUTOMATION_ID, CLASS, HELP, PASSWORD, OFFSCREEN = 30011, 30012, 30013, 30019, 30022
VALUE, RANGE_VALUE, EXPANDED, MODAL, SELECTED, TOGGLED, IS_DIALOG = 30045, 30047, 30070, 30077, 30079, 30086, 30174
CACHED = (RECT, TYPE, NAME, FOCUSED, ENABLED, AUTOMATION_ID, CLASS, HELP, PASSWORD, OFFSCREEN)
CACHED_IF_KNOWN = (RANGE_VALUE, EXPANDED, MODAL, SELECTED, TOGGLED, IS_DIALOG)  # an older Windows refuses some

# Pattern id, its interface and the vtable slot of its one action.
INVOKE = (10000, "fb377fbe-8ea6-46d5-9c73-6499642d3059", 3)
TOGGLE = (10015, "94cf8058-9b8d-4ab9-8bfd-4cd0a33c8c70", 3)
SELECT = (10010, "a8efa66a-0fda-421a-9194-38021f3578ea", 3)
EXPAND = (10005, "619be086-1f4e-4ee4-bafa-210128738730", 3)
PRESSES = (INVOKE, TOGGLE, SELECT, EXPAND)

_ole = ctypes.WinDLL("ole32")
_aut = ctypes.WinDLL("oleaut32")
_aut.VariantClear.argtypes = [c_void_p]
_aut.SysStringLen.argtypes = [c_void_p]
_aut.SafeArrayAccessData.argtypes = [c_void_p, POINTER(c_void_p)]
_aut.SafeArrayUnaccessData.argtypes = [c_void_p]


class GUID(ctypes.Structure):
    _fields_ = [("b", ctypes.c_ubyte * 16)]

    @classmethod
    def of(cls, text: str) -> "GUID":
        return cls.from_buffer_copy(uuid.UUID(text).bytes_le)


class VARIANT(ctypes.Structure):
    _fields_ = [("vt", ctypes.c_ushort), ("r", ctypes.c_ushort * 3), ("v", ctypes.c_ulonglong), ("v2", c_void_p)]


class UiaError(OSError):
    pass


class Com:
    """One COM pointer this object owns."""

    _calls: dict = {}
    __slots__ = ("p",)

    def __init__(self, p: int):
        self.p = p

    def call(self, slot: int, types: tuple, *args) -> None:
        address = ctypes.cast(c_void_p.from_address(self.p).value, POINTER(c_void_p))[slot]
        fn = self._calls.get((address, types))
        if fn is None:
            fn = self._calls[(address, types)] = ctypes.WINFUNCTYPE(c_long, c_void_p, *types)(address)
        hr = fn(self.p, *args)
        if hr < 0:
            raise UiaError(hr, f"UI Automation call failed (0x{hr & 0xFFFFFFFF:08x})")

    def get(self, slot: int, types: tuple = (), *args) -> "Com | None":
        """A call whose last argument returns another object."""
        out = c_void_p()
        self.call(slot, (*types, POINTER(c_void_p)), *args, byref(out))
        return Com(out.value) if out.value else None

    def __del__(self):
        try:
            if self.p:
                p, self.p = self.p, 0
                address = ctypes.cast(c_void_p.from_address(p).value, POINTER(c_void_p))[2]
                ctypes.WINFUNCTYPE(ctypes.c_ulong, c_void_p)(address)(p)
        except Exception:
            pass  # the interpreter is closing


def _python(v: VARIANT):
    """A VARIANT's value; None for a kind no property here uses."""
    if v.vt == 8:  # BSTR
        return ctypes.wstring_at(v.v, _aut.SysStringLen(v.v)) if v.v else ""
    if v.vt == 11:  # BOOL
        return bool(v.v & 0xFFFF)
    if v.vt == 3:  # I4
        return ctypes.c_int32(v.v & 0xFFFFFFFF).value
    if v.vt == 5:  # R8
        return c_double.from_buffer_copy(ctypes.c_ulonglong(v.v)).value
    if v.vt == 0x2005 and v.v:  # an array of R8: the rectangle
        data = c_void_p()
        if _aut.SafeArrayAccessData(v.v, byref(data)) < 0:
            return None
        try:
            return tuple((c_double * 4).from_address(data.value))
        finally:
            _aut.SafeArrayUnaccessData(v.v)
    return None


def _property(e: Com, slot: int, id: int):
    v = VARIANT()
    try:
        e.call(slot, (c_int, POINTER(VARIANT)), id, byref(v))
        return _python(v)
    except UiaError:
        return None
    finally:
        _aut.VariantClear(byref(v))


def cached(e: Com, id: int):
    return _property(e, 12, id)


def current(e: Com, id: int):
    return _property(e, 10, id)


@dataclass
class Node:
    """One element. `rect` is left, top, width, height in screen pixels."""

    live: Com
    role: str
    type: int
    name: str = ""
    help: str = ""
    id: str = ""
    value: str = ""
    enabled: bool = True
    password: bool = False
    focused: bool = False
    offscreen: bool = False
    dialog: bool = False
    rect: tuple = (0.0, 0.0, 0.0, 0.0)
    children: list["Node"] = field(default_factory=list)


def init_thread() -> None:
    _ole.CoInitializeEx(None, 0)  # multithreaded


class Uia:
    """The client. Made and used on threads that called `init_thread`."""

    def __init__(self) -> None:
        p = c_void_p()
        clsid, iid = GUID.of("e22ad333-b25f-460c-83d0-0581107395c9"), GUID.of("34723aff-0c9d-49d0-9896-7ab52df8cd8a")
        hr = _ole.CoCreateInstance(byref(clsid), None, 1, byref(iid), byref(p))
        if hr < 0 or not p.value:
            raise UiaError(hr, "UI Automation is not available")
        self.root = Com(p.value)
        # An app that hangs must not hold a read for the default 20 s.
        self.root.call(61, (w.DWORD,), 1000)
        self.root.call(63, (w.DWORD,), 2000)
        self.cache = self.root.get(20)
        for id in CACHED:
            self.cache.call(3, (c_int,), id)
        for id in CACHED_IF_KNOWN:
            try:
                self.cache.call(3, (c_int,), id)
            except UiaError:
                pass
        self.cache.call(7, (c_int,), 7)  # the element, its children and everything below
        self.cache.call(9, (c_void_p,), self.root.get(18).p)  # controls only, not layout

    def window(self, hwnd: int) -> Node | None:
        """Everything in a window, or None when it is gone or does not answer."""
        try:
            top = self.root.get(10, (w.HWND, c_void_p), hwnd, self.cache.p)
        except UiaError:
            return None
        if top is None:
            return None
        self._left, self._values = MAX_NODES, MAX_VALUES
        return self._read(top, 0)

    def _read(self, e: Com, depth: int) -> Node:
        self._left -= 1
        type = cached(e, TYPE) or 0
        n = Node(e, ROLES.get(type, "group"), type, rect=cached(e, RECT) or (0.0, 0.0, 0.0, 0.0))
        n.password = cached(e, PASSWORD) is not False  # unknown: as if secret
        n.enabled, n.focused = cached(e, ENABLED) is not False, cached(e, FOCUSED) is True
        n.offscreen = cached(e, OFFSCREEN) is True
        if n.password:
            return n  # its place only, and nothing under it
        n.name, n.help, n.id = (str(cached(e, p) or "") for p in (NAME, HELP, AUTOMATION_ID))
        n.dialog = (
            cached(e, IS_DIALOG) is True
            or cached(e, MODAL) is True
            or (type == WINDOW and cached(e, CLASS) == "#32770")
        )
        n.value = self._state(n)
        if depth < MAX_DEPTH and self._left > 0:
            kids = None
            try:
                kids = e.get(19)
            except UiaError:
                pass
            if kids is not None:
                count = c_int()
                kids.call(3, (POINTER(c_int),), byref(count))
                for i in range(count.value):
                    if self._left <= 0:
                        break
                    kid = kids.get(4, (c_int,), i)
                    if kid is not None:
                        n.children.append(self._read(kid, depth + 1))
        return n

    def _state(self, n: Node) -> str:
        """What a control is set to: a field's text, a switch on or off, the
        chosen tab."""
        if n.role in ("field", "combobox") and not n.offscreen and self._values > 0:
            self._values -= 1
            return str(current(n.live, VALUE) or "")[:200]
        if n.role in ("button", "checkbox", "menuitem", "row"):
            on = cached(n.live, TOGGLED)
            if on in (0, 1) or on == 2 and n.role == "checkbox":  # 2: also a control with no switch
                return ("off", "on", "mixed")[on]
        if n.role in ("tab", "radio", "row", "cell", "button") and cached(n.live, SELECTED) is True:
            return "selected"
        if n.role in ("button", "menuitem", "row") and cached(n.live, EXPANDED) == 1:
            return "open"
        if n.role == "slider":
            v = cached(n.live, RANGE_VALUE)
            return f"{v:g}" if isinstance(v, float) else ""
        return ""

    @staticmethod
    def press(e: Com) -> bool:
        """The control's own action. False: it has none, so it needs a click."""
        for id, iid, slot in PRESSES:
            pattern = None
            try:
                pattern = e.get(14, (c_int, POINTER(GUID)), id, byref(GUID.of(iid)))
            except UiaError:
                pass
            if pattern is not None:
                pattern.call(slot, ())
                return True
        return False

    @staticmethod
    def focus(e: Com) -> None:
        e.call(3, ())


_ole.CoCreateInstance.argtypes = [c_void_p, c_void_p, c_uint, c_void_p, c_void_p]
_ole.CoCreateInstance.restype = c_long
_ole.CoInitializeEx.argtypes = [c_void_p, w.DWORD]
