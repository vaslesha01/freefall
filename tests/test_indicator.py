"""The on-screen indicator: what it says when, what it draws, and its pipe."""

from __future__ import annotations

import asyncio
import json
import sys
import time

import pytest

from freefall import cli, indicator
from freefall.audio.voice import VoicePipeline
from freefall.commands import Command
from freefall.indicator import Indicator, WindowsIndicator, describe, make_indicator
from freefall.indicator_view import FINAL, STATES, WORDS, Model, View, font, paint, wrap

LOUD = (b"\x00\x30" * 480, 16000)
QUIET = (b"\x01\x00" * 480, 16000)


def model(*messages, live=True, ru=False):
    m = Model()
    m.apply({"k": "init", "live": live, "ru": ru}, 0.0)
    for at, msg in messages:
        m.apply(msg, at)
    return m


def state(s, text=""):
    return {"k": "state", "s": s, "text": text}


def voice(s, text=""):
    return {"k": "voice", "s": s, "text": text}


MIC, TASK = {"k": "mic", "mic": "on"}, {"k": "task", "text": "open calc"}


def test_listening_and_hearing_look_different():
    m = model((0.0, MIC))
    assert (m.view(1.0).title, m.view(1.0).detail, m.view(1.0).mic) == ("Listening", "Say what to do", "on")
    assert m.view(20.0).detail == ""
    m.apply(voice("speech"), 21.0)
    m.apply(voice("partial", "open the"), 22.0)
    v = m.view(22.0)
    assert (v.title, v.detail, v.mic, v.animated) == ("I hear you", "open the", "hot", True)
    m.apply(voice("transcribing"), 23.0)
    assert m.view(23.0).title == "Recognizing speech"
    m.apply(voice("ignored", "talking to someone else"), 24.0)
    m.apply(voice("idle"), 24.0)
    assert m.view(25.0).title == "Heard, but not a command" and m.view(25.0).detail == "talking to someone else"
    assert m.view(29.0).title == "Listening"


def test_a_dead_microphone_is_not_listening():
    m = model((0.0, MIC), (6.0, {"k": "mic", "mic": "silent"}))
    assert m.view(6.0).title == "No sound from the microphone" and m.view(6.0).mic == "silent"


def test_working_states_and_the_answer_countdown():
    m = model((0.0, MIC), (1.0, TASK), (1.0, state("thinking")))
    assert (m.view(1.0).title, m.view(1.0).detail, m.view(1.0).badge) == ("Thinking", "open calc", "Esc twice: stop")
    m.apply(state("acting", "Click: Save"), 2.0)
    assert (m.view(2.0).title, m.view(2.0).detail) == ("Acting", "Click: Save")
    m.apply(state("thinking"), 2.1)
    assert m.view(2.5).title == "Acting" and m.view(3.5).title == "Thinking"  # long enough to read
    m.apply(state("acting", "Click: Save"), 2.4)
    m.apply(voice("speech"), 2.5)
    assert m.view(2.5).title == "Acting" and m.view(2.5).mic == "hot"  # speech does not hide what it does
    m.apply(voice("idle"), 3.0)
    m.apply(state("waiting", "Click: Delete"), 10.0)
    v = m.view(30.0)
    assert v.title == "Waiting for your answer, 40 s" and v.detail == "Click: Delete\nAnswer y or n in the terminal"
    m.apply(state("say", "Which file?"), 31.0)
    m.apply(state("thinking"), 31.1)
    assert m.view(32.0).detail == "Which file?" and m.view(40.0).detail == "open calc"


def test_plan_mode_never_claims_to_act():
    m = model((0.0, TASK), (0.0, state("acting", "Click")), live=False)
    assert (m.view(0.0).title, m.view(0.0).badge, m.view(0.0).mic) == ("Plan, nothing is clicked", "PLAN", "off")


def test_the_end_says_off_and_a_lost_pipe_reads_as_stopped():
    m = model((0.0, TASK), (1.0, {"k": "final", "s": "done", "text": "opened"}))
    assert (m.view(2.0).title, m.view(2.0).detail, m.view(2.0).badge) == ("Done", "opened", "OFF")
    assert model((0.0, {"k": "final", "s": "new status", "text": ""})).view(1.0).title == "Error"
    m = model((0.0, MIC), (0.0, voice("speech")))
    m.off = True
    assert (m.view(1.0).title, m.view(1.0).badge) == ("Stopped", "OFF")


def test_every_text_exists_in_both_languages_and_draws():
    assert all(all(row[-2:]) for row in [*STATES.values(), *FINAL.values()]) and all(all(v) for v in WORDS.values())
    for icon, color, animated, en, ru in STATES.values():
        for mic in ("off", "on", "hot", "silent"):
            img = paint(View(icon, color, ru, "строка " * 60, "LIVE", color, mic, animated), 1.5, 0.3, 1.0)
            assert img.mode == "RGBA" and img.getpixel((0, 0))[3] == 0 and img.width < 1000
    small, tall = paint(View("mic", (1, 2, 3), "a")), paint(View("mic", (1, 2, 3), "a", "b\nc"))
    assert tall.height > small.height


def test_wrap_keeps_to_the_width_and_line_limit():
    f = font(("segoeui.ttf",), 13)
    rows = wrap("one two " + "x" * 400 + " tail " * 40, f, 200)
    assert len(rows) == 3 and rows[-1].endswith("…") and all(f.getlength(r) <= 200 for r in rows)
    assert wrap("", f, 200) == []


def test_typed_text_is_never_described():
    cmd = Command("type", {"text": "hunter2 secret"}, 'type "hunter2 secret"')
    assert describe(cmd, False) == "Types text (14 chars)" and "симв." in describe(cmd, True)
    save = Command("el_press", {"id": 3, "element": {"role": "AXButton", "title": "Save"}}, "press #3")
    assert describe(save, False) == "Click: Save"
    assert describe(Command("press", {"keys": ["ctrl", "s"]}, "press ctrl+s"), True) == "Нажимает Ctrl+S"
    assert describe(Command("wait", {"ms": 800}, "wait 800"), True) == "Ждёт 0,8 с"


class STT:
    name = "fake"

    def __init__(self, *texts):
        self.texts = list(texts)

    async def transcribe(self, pcm, rate):
        text = self.texts.pop(0)
        if isinstance(text, Exception):
            raise text
        return text


def test_the_voice_pipeline_reports_what_it_hears():
    async def chunks():
        for _ in range(3):
            for c in [QUIET] * 5 + [LOUD] * 10 + [QUIET] * 25:
                yield c

    seen, heard = [], []
    pipe = VoicePipeline(STT("open calc", RuntimeError("x"), ""), None, partial_every_s=99)
    pipe.on_state, pipe.on_audio = lambda k, t: seen.append((k, t)), heard.append
    asyncio.run(pipe.run(chunks()))
    turn = [("speech", ""), ("transcribing", "")]
    assert seen == [*turn, ("idle", ""), *turn, ("stt_error", "RuntimeError"), ("idle", ""), *turn, ("idle", "")]
    assert len(heard) == 120


# The other end of the pipe, writing what it gets to a file.
ECHO = "import sys; open(sys.argv[1], 'wb').write(sys.stdin.buffer.read())"


def sent(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_messages_reach_the_window_process(tmp_path):
    out = tmp_path / "out"
    ind = WindowsIndicator(live=False, ru=True, command=[sys.executable, "-c", ECHO, str(out)])
    ind.status("acting", Command("say", {"text": "x"}, 'say "x"'))
    ind.status("acting", Command("box", {}, "box 1 2 3 4"))
    ind.status("acting", Command("type", {"text": "secret"}, 'type "secret"'))
    ind.audio(LOUD[0])

    async def yes(cmd, verdict):
        return True

    assert asyncio.run(ind.confirming(yes)(Command("click", {"x": 1, "y": 2}, "click 1 2"), None)) is True
    ind.finish("unverified", "pressed Save")
    ind.finish("error")
    ind.close()
    ind._proc.wait(10)
    rows = sent(out)
    assert [r["k"] for r in rows] == ["init", "state", "mic", "level", "state", "state", "final"]
    assert "secret" not in out.read_text() and rows[3]["v"] > 0.5
    assert [r["s"] for r in rows if r["k"] == "state"] == ["acting", "waiting", "thinking"]
    assert rows[-1] == {"k": "final", "s": "planned", "text": "pressed Save"}


def test_a_dead_window_never_holds_up_the_run(capsys):
    ind = WindowsIndicator(live=True, ru=False, command=[sys.executable, "-c", ""])
    ind._proc.wait(10)
    t = time.monotonic()
    while ind._writer.is_alive() and time.monotonic() - t < 5:
        ind.status("thinking")
        time.sleep(0.01)
    t = time.monotonic()
    for _ in range(3000):
        ind.audio(LOUD[0][:60])
        ind.status("thinking")
    ind.close()
    assert time.monotonic() - t < 3
    assert "Freefall is still running" in capsys.readouterr().err


def test_silence_from_the_start_is_reported_and_one_sound_clears_it(monkeypatch, tmp_path):
    out, now = tmp_path / "out", [100.0]
    ind = WindowsIndicator(live=True, ru=False, command=[sys.executable, "-c", ECHO, str(out)])
    monkeypatch.setattr(indicator.time, "monotonic", lambda: now[0])
    for pcm, at in ((b"\0" * 960, 100.0), (b"\0" * 960, 106.0), (LOUD[0], 107.0), (b"\0" * 960, 120.0)):
        now[0] = at
        ind.audio(pcm)
    ind.close()
    ind._proc.wait(10)
    assert [r["mic"] for r in sent(out) if r["k"] == "mic"] == ["on", "silent", "on"]


def test_off_unless_asked(monkeypatch):
    monkeypatch.delenv("FREEFALL_INDICATOR", raising=False)
    assert not make_indicator(None, live=False, language="ru").enabled
    monkeypatch.setenv("FREEFALL_INDICATOR", "1")
    assert not make_indicator(False, live=False, language="ru").enabled
    monkeypatch.setattr(indicator.sys, "platform", "darwin")
    assert not make_indicator(True, live=False, language="ru").enabled


@pytest.mark.parametrize(
    "outcome, code, ends",
    [(0, 0, []), (2, 2, [("error", "")]), (KeyboardInterrupt(), 130, [("stopped", "")]), (ValueError("x"), None, [("error", "")])],
)
def test_the_run_command_always_closes_it(monkeypatch, outcome, code, ends):
    calls = []

    class Spy(Indicator):
        def finish(self, status, text=""):
            calls.append((status, text))

        def close(self):
            calls.append("closed")

    async def run(args, cfg):
        assert isinstance(args.indicator, Spy)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(indicator, "make_indicator", lambda wanted, **kw: Spy())
    monkeypatch.setattr(cli, "_run_async", run)
    argv = ["run", "--provider", "fake:demo", "--text", "x"]
    if code is None:
        with pytest.raises(ValueError):
            cli.main(argv)
    else:
        assert cli.main(argv) == code
    assert calls == [*ends, "closed"]
