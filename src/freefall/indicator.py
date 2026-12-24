"""On-screen indicator for `freefall run` on Windows: the brain's side.

The pill lives in its own process (indicator_win.py), so drawing can never
slow the agent down and a crash there cannot stop a run. Messages go through a
queue and a thread: nothing here waits for the other side. When this process
ends in any way, the pipe closes and the pill leaves the screen.

Typed text is never sent to it, only its length.
"""

from __future__ import annotations

import json
import math
import os
import queue
import subprocess
import sys
import threading
import time
from typing import Any

from .audio.vad import rms_dbfs
from .commands import Command, command_element, element_name

ENV = "FREEFALL_INDICATOR"
LEVEL_EVERY_S = 0.06
SILENT_AFTER_S = 5.0  # digital silence since the mic opened: muted, or the wrong device
QUIET_DB, LOUD_DB = -58.0, -18.0
# The lines worth showing. The rest (say, done, notes, drawings) act on nothing.
_TEXT = {
    "click": ("Click", "Клик"),
    "double": ("Double click", "Двойной клик"),
    "move": ("Moves the mouse", "Двигает мышь"),
    "drag": ("Drags", "Перетаскивает"),
    "scroll": ("Scrolls", "Прокручивает"),
    "copy": ("Copies", "Копирует"),
    "hold": ("Holds", "Удерживает"),
    "release": ("Releases", "Отпускает"),
    "press": ("Presses", "Нажимает"),
    "open": ("Opens", "Открывает"),
    "wait": ("Waits", "Ждёт"),
    "type": ("Types text", "Печатает текст"),
    "el_press": ("Click", "Клик"),
    "el_focus": ("Selects the field", "Выбирает поле"),
    "el_type": ("Types text", "Печатает текст"),
}


def describe(cmd: Command, ru: bool) -> str:
    """A command in plain words. Typed text shows as its length only."""
    if cmd.verb not in _TEXT:
        return cmd.verb
    base, args = _TEXT[cmd.verb][ru], cmd.args
    name = element_name(command_element(cmd) or {})[:60]
    if cmd.verb in ("type", "el_type"):
        size = len(str(args.get("text") or ""))
        return f"{base} ({size} {'симв.' if ru else 'chars'})" + (f": {name}" if name else "")
    if cmd.verb == "press":
        return f"{base} {'+'.join(str(k).capitalize() for k in args.get('keys') or ())}"
    if cmd.verb in ("hold", "release"):
        return f"{base} {args.get('key', '')}".strip()
    if cmd.verb == "open":
        return f"{base} {args.get('text', '')}".strip()
    if cmd.verb == "wait":
        seconds = f"{(args.get('ms') or 0) / 1000:.1f}"
        return f"{base} {seconds.replace('.', ',')} с" if ru else f"{base} {seconds} s"
    return f"{base}: {name}" if name else base


class Indicator:
    """Off: every call does nothing."""

    enabled = False

    def place(self, x: float, y: float) -> None: ...
    def status(self, kind: str, what: Command | str = "") -> None: ...
    def voice(self, kind: str, text: str = "") -> None: ...
    def audio(self, pcm: bytes) -> None: ...
    def task(self, text: str) -> None: ...
    def rest(self, status: str, text: str = "") -> None: ...
    def finish(self, status: str, text: str = "") -> None: ...
    def close(self) -> None: ...

    def confirming(self, confirm):
        return confirm


def plain(text: str, ru: bool) -> str:
    """Why a task ended, for a person: the log keeps the exact words."""
    if text.startswith("Esc pressed"):
        return ""  # the title says it was stopped, and they pressed it
    if text == "the user took over":
        return "Вы взяли управление на себя" if ru else "You took over"
    if text.endswith(" denied") and text.count(" ") == 1:
        return "Действие не разрешено" if ru else "The action was not allowed"
    return text


class WindowsIndicator(Indicator):
    enabled = True

    def __init__(
        self, *, live: bool, ru: bool, window: bool = False, esc: int = 2, command: list[str] | None = None
    ):
        self.live, self.ru = live, ru
        self._finished = False
        self._mic = ""
        self._opened = self._level_at = 0.0
        self._heard = False
        self._queue: queue.Queue[dict | None] = queue.Queue(maxsize=500)
        self._proc = subprocess.Popen(
            command or [sys.executable, "-m", "freefall.indicator_win"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            # Its own hidden console: Ctrl+C here must not end it before it shows "stopped".
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self._writer = threading.Thread(target=self._write, name="indicator", daemon=True)
        self._writer.start()
        self._send(k="init", live=live, ru=ru, window=window, esc=esc)

    def _send(self, **msg: Any) -> None:
        try:
            self._queue.put_nowait(msg)
        except queue.Full:
            pass  # the pill hangs: the run goes on without it

    def _write(self) -> None:
        pipe = self._proc.stdin
        try:
            while (msg := self._queue.get()) is not None:
                pipe.write(json.dumps(msg).encode() + b"\n")
                pipe.flush()
            pipe.close()
        except (OSError, ValueError):
            if not self._finished:
                # No pill must not read as "Freefall is off".
                print("the on-screen indicator closed; Freefall is still running", file=sys.stderr)

    def place(self, x: float, y: float) -> None:
        self._send(k="place", x=int(x), y=int(y))

    def status(self, kind: str, what: Command | str = "") -> None:
        if isinstance(what, Command):
            if kind == "acting" and what.verb not in _TEXT:
                return
            what = describe(what, self.ru)
        self._send(k="state", s=kind, text=what)

    def voice(self, kind: str, text: str = "") -> None:
        self._send(k="voice", s=kind, text=text)

    def task(self, text: str) -> None:
        self._send(k="task", text=text)

    def audio(self, pcm: bytes) -> None:
        """One microphone chunk: its loudness, and whether any sound comes in at all."""
        now, db = time.monotonic(), rms_dbfs(pcm)
        self._opened = self._opened or now
        self._heard = self._heard or db > -100.0
        mic = "silent" if not self._heard and now - self._opened > SILENT_AFTER_S else "on"
        if mic != self._mic:
            self._mic = mic
            self._send(k="mic", mic=mic)
        if now - self._level_at >= LEVEL_EVERY_S:
            self._level_at = now
            level = (db - QUIET_DB) / (LOUD_DB - QUIET_DB)
            self._send(k="level", v=round(min(1.0, max(0.0, level if math.isfinite(level) else 0.0)), 2))

    def confirming(self, confirm):
        async def ask(cmd, verdict):
            self.status("waiting", cmd)
            try:
                return await confirm(cmd, verdict)
            finally:
                self.status("thinking")

        return ask

    def _status(self, status: str) -> str:
        # In plan mode nothing ran, so nothing could be checked.
        return "planned" if not self.live and status in ("done", "unverified", "max_turns") else status

    def rest(self, status: str, text: str = "") -> None:
        """A task ended and the next one may be said."""
        self._send(k="result", s=self._status(status), text=plain(text, self.ru))

    def finish(self, status: str, text: str = "") -> None:
        if self._finished:
            return
        self._send(k="final", s=self._status(status), text=plain(text, self.ru))
        self._finished = True

    def close(self) -> None:
        """Without finish() first, the pill says "stopped". It leaves by itself."""
        self.finish("stopped")
        try:
            self._queue.put(None, timeout=0.5)
        except queue.Full:
            return
        self._writer.join(timeout=1.0)


def make_indicator(
    wanted: bool | None, *, live: bool, language: str | None, window: bool = False, esc: int = 2
) -> Indicator:
    """`wanted` is the command-line flag; None follows FREEFALL_INDICATOR=1.
    `window`: questions and errors open in a window, not in the terminal."""
    if wanted is None:
        wanted = os.environ.get(ENV, "").strip().lower() in {"1", "true", "yes", "on"}
    if not wanted or sys.platform != "win32":
        return Indicator()
    try:
        return WindowsIndicator(live=live, ru=(language or "").lower().startswith("ru"), window=window, esc=esc)
    except OSError as exc:
        print(f"no on-screen indicator: {exc}", file=sys.stderr)
        return Indicator()
