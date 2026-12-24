"""Freefall from a desktop icon on Windows: no terminal at any point.

One double click and it listens: after each spoken task for the next one, until
it is stopped. What the terminal showed goes to
runs/desktop.log, questions and errors open in a window (dialogs.py), and the
pill at the top of the screen (indicator.py) shows the rest. A second double
click while it runs offers to stop it.
"""

from __future__ import annotations

import ctypes
import os
import signal
import sys
import threading
import time
import traceback
from pathlib import Path

from .dialogs import ask

NAME = "Local\\FreefallDesktop"
ALREADY_EXISTS = 183
STOP_S = 8.0

# (English, Russian)
TEXT = {
    "start": ("Let Freefall use the mouse and keyboard?", "Разрешить Freefall управлять мышью и клавиатурой?"),
    "start_more": (
        "It will click and type on this computer to do what you say, and asks first before risky actions. "
        "Esc{} stops the task, a second double click on the icon closes Freefall. Between tasks only "
        "the microphone is on.\n\nIn plan mode it only shows what it would do.",
        "Он будет сам нажимать и печатать, выполняя то, что вы скажете. Перед опасными действиями спросит. "
        "Esc{} останавливает задачу, повторный двойной клик по ярлыку закрывает Freefall. Между задачами "
        "включён только микрофон.\n\nВ режиме плана он только показывает, что сделал бы.",
    ),
    "live": ("Yes, for real", "Да, по-настоящему"),
    "plan": ("Plan only", "Только план"),
    "remember": ("Do not ask again", "Больше не спрашивать"),
    "running": ("Freefall is already running", "Freefall уже работает"),
    "running_more": ("Stop it?", "Остановить его?"),
    "stop": ("Stop", "Остановить"),
    "keep": ("Keep running", "Пусть работает"),
    "forget": ("Ask about the mouse again at the next start", "При следующем запуске снова спросить про мышь"),
    "failed": ("Freefall could not go on", "Freefall не смог продолжить"),
    "close": ("Close", "Закрыть"),
    "log": ("Open the log", "Открыть журнал"),
}


def _mode_file() -> Path:
    return Path(os.environ.get("FREEFALL_DATA_DIR") or Path.home() / ".freefall") / "desktop-mode"


def saved_mode() -> str:
    try:
        mode = _mode_file().read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return mode if mode in ("live", "plan") else ""


def pick_mode(t, stopped=lambda: False) -> str:
    """live, plan, or "" when the window was closed."""
    if mode := saved_mode():
        return mode
    answer, remember = ask(
        t("start"), t("start_more"), [t("live"), t("plan")], default=1, check=t("remember"), closed=stopped
    )
    if answer is None:
        return ""
    mode = ("live", "plan")[answer]
    if remember:
        _mode_file().parent.mkdir(parents=True, exist_ok=True)
        _mode_file().write_text(mode, encoding="utf-8")
    return mode


class OneAtATime:
    """The first start holds the name; a later one can ask it to stop."""

    def __init__(self, name: str = NAME):
        k = self._k = ctypes.WinDLL("kernel32", use_last_error=True)
        for f in (k.CreateMutexW, k.CreateEventW):
            f.restype = ctypes.c_void_p
        k.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        k.CreateEventW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_wchar_p]
        k.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        k.SetEvent.argtypes = k.CloseHandle.argtypes = [ctypes.c_void_p]
        self._event = k.CreateEventW(None, False, False, name + "Stop")
        ctypes.set_last_error(0)
        self._mutex = k.CreateMutexW(None, False, name)
        self.first = ctypes.get_last_error() != ALREADY_EXISTS
        self.stopping = False

    def stop_other(self) -> None:
        self._k.SetEvent(self._event)

    def on_stop(self, stop) -> None:
        def wait() -> None:
            self._k.WaitForSingleObject(self._event, 0xFFFFFFFF)
            self.stopping = True
            stop()

        threading.Thread(target=wait, name="freefall-stop", daemon=True).start()

    def close(self) -> None:
        self._k.CloseHandle(self._mutex)


def _stop_run() -> None:
    signal.raise_signal(signal.SIGINT)  # as Ctrl+C: held keys are released
    time.sleep(STOP_S)
    os._exit(130)


def main(log: Path, load_key=lambda: "", run=None) -> int:
    """`load_key` returns a problem to show, or "" when the key is ready."""
    from .config import load_config

    try:
        cfg = load_config()
        ru, once = (cfg.stt_language or "").lower().startswith("ru"), cfg.stop_presses == 1
    except Exception:
        ru, once = True, False  # the run itself reports what is wrong with the settings

    def t(key: str) -> str:
        text = TEXT[key][ru]
        return text.format("" if once else (" twice", " дважды")[ru]) if key == "start_more" else text

    one = OneAtATime()
    if not one.first:
        saved = saved_mode()
        answer, forget = ask(
            t("running"), t("running_more"), [t("stop"), t("keep")], default=1, check=t("forget") if saved else ""
        )
        if forget:
            _mode_file().unlink(missing_ok=True)
        if answer == 0:
            one.stop_other()
        return 0
    one.on_stop(_stop_run)
    log.parent.mkdir(parents=True, exist_ok=True)
    sys.stdout = sys.stderr = open(log, "w", encoding="utf-8", errors="replace", buffering=1)
    code, problem = 0, ""
    try:
        problem = load_key()
        if not problem:
            mode = pick_mode(t, lambda: one.stopping)
            if not mode:
                return 0
            argv = ["run", "--voice", "--keep-listening", "--indicator", "--ask-in-window"]
            if mode == "live":
                argv += ["--live", "--yes-live"]  # asked above
            if run is None:
                from .cli import main as run
            code = run(argv) or 0
    except KeyboardInterrupt:
        code = 130
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2 if exc.code else 0
        problem = exc.code if isinstance(exc.code, str) else ""
    except Exception as exc:
        traceback.print_exc()
        code, problem = 1, f"{type(exc).__name__}: {exc}"
    finally:
        one.close()  # the next double click starts a new run
    if one.stopping or code == 130:
        return code
    # 1 without a problem is a run that ended badly: the pill says how.
    if problem or code not in (0, 1):
        print(problem)
        text = problem or "\n".join([s for s in log.read_text(encoding="utf-8").splitlines() if s.strip()][-3:])
        if ask(t("failed"), text[:900], [t("close"), t("log")])[0] == 1:
            os.startfile(log)
        return code or 2
    return code
