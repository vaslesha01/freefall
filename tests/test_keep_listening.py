"""`freefall run --voice --keep-listening`: one session, many spoken tasks."""

import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from freefall import audio, cli
from freefall.audio import sources
from freefall.brain import RunResult
from freefall.capture.capturer import Capturer
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.config import Config
from freefall.decide import Answer
from freefall.indicator_view import QUESTION_S, RESULT_S, Model

from test_voice_local import _fake_capture

SPEECH = b"\x00\x20" * 480  # 30 ms at 16 kHz
SILENCE = bytes(960)


class Talk:
    """A microphone a test speaks into, and what runs on the other side."""

    def __init__(self, monkeypatch, tmp_path, run, sure=None):
        _fake_capture(monkeypatch)
        self.texts, self.brains, self.said, self.sure = [], [], asyncio.Queue(), sure or {}
        self.log, self.tasks, self.quit = [], [], False

        async def mic(out, **kw):
            while not self.quit:
                try:
                    said = self.said.get_nowait()
                except asyncio.QueueEmpty:
                    yield SILENCE, 16_000
                    await asyncio.sleep(0.002)
                    continue
                self.texts.append(said)
                for chunk in [SPEECH] * 12 + [SILENCE] * 40:
                    yield chunk, 16_000
                    await asyncio.sleep(0)
            raise RuntimeError("the test hung up")

        async def transcribe(pcm, rate):
            return self.texts[-1]

        async def decide(questions, *, text="", images=()):
            return [Answer(q.name, "predicate", probability=self.sure.get(text, 0.95)) for q in questions]

        async def brain_run(brain, task):
            brain.task = task
            self.brains.append(brain)
            self.tasks.append(task)
            return await run(brain, task)

        monkeypatch.setattr(sources, "steady_mic", mic)
        monkeypatch.setattr(audio, "make_stt", lambda *a: SimpleNamespace(name="fake", transcribe=transcribe))
        monkeypatch.setattr("freefall.decide.get_decider", lambda *a: SimpleNamespace(name="fake", decide=decide))
        monkeypatch.setattr("freefall.brain.Brain.run", brain_run)
        self.cfg = Config(
            provider="fake:demo",
            decider="fake",
            stt="fake:x",
            partial_every_s=60,
            data_dir=str(tmp_path),
            runs_dir=str(tmp_path / "runs"),
        )
        self.args = cli.build_parser().parse_args(["run", "--voice", "--keep-listening", "--no-tap"])
        self.args.indicator = SimpleNamespace(
            enabled=False,
            place=lambda *a: None,
            confirming=lambda confirm: confirm,
            task=lambda text: self.log.append(("task", text)),
            rest=lambda status, text="": self.log.append(("rest", status, text)),
            finish=lambda status, text="": self.log.append(("finish", status)),
        )

    async def until(self, ready):
        for _ in range(1000):
            if ready():
                return
            await asyncio.sleep(0.01)
        raise AssertionError(f"nothing happened: {self.log}")

    def go(self, talk):
        async def both():
            session = asyncio.create_task(cli._run_async(self.args, self.cfg))
            try:
                await asyncio.wait_for(talk(self), 20)
                self.quit = True
                return await asyncio.wait_for(session, 10)
            finally:
                session.cancel()
                await asyncio.gather(session, return_exceptions=True)

        return asyncio.run(both())


async def done(brain, task):
    return RunResult("done", summary=f"did {task}")


def test_it_listens_on_after_each_task(monkeypatch, tmp_path):
    async def talk(t):
        for i, text in enumerate(["open the calculator", "multiply it by three", "close it"], 1):
            t.said.put_nowait(text)
            await t.until(lambda: len([e for e in t.log if e[0] == "rest"]) == i)

    t = Talk(monkeypatch, tmp_path, done)
    assert t.go(talk) == 2  # the microphone went away: said, not silently deaf
    assert t.tasks == ["open the calculator", "multiply it by three", "close it"]
    assert len({id(b) for b in t.brains}) == 3
    # "it" is known, and what was said before stays out of the logs.
    hint = t.brains[1].hints[-1]
    assert "open the calculator" in hint and "did open the calculator" in hint and hint in t.brains[1].private_hints
    logs = [[json.loads(line) for line in p.open(encoding="utf-8")] for p in (tmp_path / "runs").glob("*.jsonl")]
    assert len(logs) == 4 and all(log[0]["type"] == "session" for log in logs)


@pytest.mark.parametrize("ending", ["error", "crash", "stopped"])
def test_a_task_that_ends_badly_does_not_end_the_session(monkeypatch, tmp_path, ending):
    async def run(brain, task):
        if len(t.brains) > 1:
            assert not brain.killswitch.stopped
            return await done(brain, task)
        if ending == "crash":
            raise OSError("network is down")
        if ending == "stopped":
            brain.killswitch.trigger("Esc pressed")
        return RunResult(ending, error="x")

    async def talk(t):
        t.said.put_nowait("first thing")
        await t.until(lambda: any(e[0] == "rest" for e in t.log))
        t.said.put_nowait("second thing")
        await t.until(lambda: len(t.log) == 4)

    t = Talk(monkeypatch, tmp_path, run)
    t.go(talk)
    assert t.tasks == ["first thing", "second thing"] and t.log[3][:2] == ("rest", "done")
    if ending == "crash":
        assert "network is down" in t.log[1][2]
    # Over is over: the next request must not find it in its list.
    assert "first thing" not in t.brains[1].tasks.summary()


def test_overheard_talk_starts_nothing_but_an_answer_counts(monkeypatch, tmp_path):
    async def run(brain, task):
        return RunResult("asked", summary="Save it?") if task == "close the editor" else await done(brain, task)

    async def talk(t):
        t.said.put_nowait("where are my keys")
        await t.until(lambda: t.texts)
        await asyncio.sleep(0.3)
        assert not t.brains
        t.said.put_nowait("close the editor")
        await t.until(lambda: len(t.log) == 2)
        t.said.put_nowait("yes")
        await t.until(lambda: len(t.log) == 4)
        t.said.put_nowait("yes again")  # nobody asked this time
        await t.until(lambda: t.said.empty())
        await asyncio.sleep(0.3)

    t = Talk(monkeypatch, tmp_path, run, {"where are my keys": 0.65, "yes": 0.13, "yes again": 0.13})
    t.go(talk)
    assert t.tasks == ["close the editor", "yes"] and "Save it?" in t.brains[1].hints[-1]


@pytest.mark.parametrize("told, tasks", [(False, ["one", "and now two"]), (True, ["one"])])
def test_what_is_said_as_a_task_ends_is_not_lost(monkeypatch, tmp_path, told, tasks):
    async def run(brain, task):
        if task == "one":
            brain.heard = len(brain.transcript)
            t.said.put_nowait("and now two")
            await t.until(lambda: "and now two" in brain.transcript)
            if told:  # the model had it in a turn of this task
                brain.heard = len(brain.transcript)
        return await done(brain, task)

    async def talk(t):
        t.said.put_nowait("one")
        await t.until(lambda: len(t.log) == 2 * len(tasks))
        await asyncio.sleep(0.2)

    t = Talk(monkeypatch, tmp_path, run)
    t.go(talk)
    assert t.tasks == tasks
    if not told:
        assert "User asked: 'one'" in t.brains[1].hints[-1]


def test_a_task_begun_early_is_not_done_twice():
    async def go():
        brain = SimpleNamespace(add_utterance=lambda text: None)
        one = cli._Listener(brain, True)
        one.intent("open the calculator")  # from a partial, and the task is already over
        nxt = one.next(brain, asked=False)
        one.final("Open the calculator.")
        assert not nxt.done()
        one.final("close it")
        assert nxt.result() == "close it"
        one.ended = "gone"
        with pytest.raises(RuntimeError, match="gone"):
            one.next(brain, asked=False)

    asyncio.run(go())


def test_nothing_is_watched_between_tasks(monkeypatch, tmp_path):
    from freefall.act import interrupt

    state = {"screen": 0, "monitors": 0}

    class Monitor(interrupt.UserInputMonitor):
        def start(self):
            state["monitors"] += 1
            return self

        def stop(self):
            state["monitors"] -= 1

    async def run(brain, task):
        state["screen"] += (await brain.ring.wait_first(2.0)) is not None
        assert state["monitors"] == 1
        return await done(brain, task)

    async def talk(t):
        for i in (1, 2):
            await asyncio.sleep(0.2)
            assert state["monitors"] == 0 and all(b.ring.newest() is None for b in t.brains)
            t.said.put_nowait(f"task {i}")
            await t.until(lambda: len(t.log) == 2 * i)

    monkeypatch.setattr(interrupt, "UserInputMonitor", Monitor)
    t = Talk(monkeypatch, tmp_path, run)
    t.args = cli.build_parser().parse_args(["run", "--voice", "--keep-listening"], t.args)
    t.args.no_tap = False
    t.go(talk)
    assert state == {"screen": 2, "monitors": 0}


def test_a_paused_capture_forgets_and_starts_again_after_a_failure():
    from PIL import Image

    class Backend:
        name, broken, grabs = "fake", False, 0

        def grab(self, display, max_edge):
            self.grabs += 1
            if self.broken:
                raise OSError("locked")
            return Image.new("RGB", (64, 36))

    backend, ring, lost = Backend(), FrameRing(), []
    c = Capturer(backend, None, SessionClock(), ring, fps=100, on_capture_lost=lambda: lost.append(1))

    def wait(ready):
        end = time.monotonic() + 3
        while not ready() and time.monotonic() < end:
            time.sleep(0.01)
        assert ready()

    c.pause()
    c.start()
    time.sleep(0.1)
    assert not backend.grabs and ring.newest() is None
    c.resume()
    wait(ring.newest)
    c.pause()
    time.sleep(0.05)
    seen = backend.grabs
    time.sleep(0.1)
    assert backend.grabs == seen and ring.newest() is None
    c.resume()
    wait(ring.newest)  # the same picture as before the pause still counts as new
    backend.broken = True
    wait(lambda: lost)
    backend.broken = False
    c.pause()
    time.sleep(0.05)
    c.resume()
    wait(ring.newest)
    c.stop()


def test_a_microphone_that_goes_away_is_opened_again():
    plan, out, again = [["a", "b"], OSError("gone"), ["c"], None], [], []

    async def mic(stall_s):
        part = plan.pop(0)
        if part is None:
            raise RuntimeError("never came back")
        if isinstance(part, Exception):
            raise part
        for chunk in part:
            yield chunk
        raise RuntimeError("unplugged")

    async def go():
        got = []
        with pytest.raises(RuntimeError, match="never came back"):
            async for chunk in sources.steady_mic(out.append, tries=2, pause_s=0, mic=mic, again=lambda: again.append(1)):
                got.append(chunk)
                if chunk == "c":
                    plan[:] = [None] * 3
        return got

    assert asyncio.run(go()) == ["a", "b", "c"]
    assert len(again) == 4 and "the microphone is back" in out and "unplugged" in out[0]

    async def never():
        plan[:] = [None]
        async for _ in sources.steady_mic(out.append, pause_s=0, mic=mic, again=lambda: None):
            pass

    with pytest.raises(RuntimeError):  # no microphone at all: said at once
        asyncio.run(never())


def test_the_pill_shows_the_result_and_then_listens():
    m = Model()
    for msg in ({"k": "init", "live": True, "ru": True, "esc": 1}, {"k": "mic", "mic": "on"}, {"k": "task", "text": "x"}):
        m.apply(msg, 0.0)
    assert m.view(1.0).badge == "Esc: стоп"
    m.apply({"k": "result", "s": "done", "text": "Открыт"}, 10.0)
    v = m.view(10.0)
    assert (v.title, v.detail, v.badge) == ("Готово", "Открыт", "LIVE")
    assert m.view(10.0 + RESULT_S).title == "Слушаю"
    m.apply({"k": "result", "s": "asked", "text": "Сохранить?"}, 30.0)
    assert m.view(30.0 + QUESTION_S - 1).title == "Есть вопрос, ответьте голосом"
    m.apply({"k": "voice", "s": "speech"}, 31.0)
    assert m.view(31.0).title == "Слышу вас"
    m.apply({"k": "voice", "s": "idle"}, 32.0)
    m.apply({"k": "task", "text": "y"}, 32.0)
    assert m.view(32.0).title == "Думает"


def test_the_pill_says_how_it_ended_in_plain_words(monkeypatch, tmp_path):
    from freefall.indicator import plain

    assert plain("Esc pressed", True) == "" and plain("5963", True) == "5963"
    assert plain("press denied", True) == "Действие не разрешено"
    assert plain("access was denied", True) == "access was denied"

    async def run(brain, task):
        return RunResult("done", summary="verified complete by step_done (p=0.99) without another planner turn")

    async def talk(t):
        t.said.put_nowait("open the calculator")
        await t.until(lambda: any(e[0] == "rest" for e in t.log))

    t = Talk(monkeypatch, tmp_path, run)
    t.go(talk)
    assert ("rest", "done", "open the calculator") in t.log


def test_the_icon_asks_for_it(monkeypatch):
    import inspect

    desktop = pytest.importorskip("freefall.desktop")
    assert '"--keep-listening"' in inspect.getsource(desktop.main)
