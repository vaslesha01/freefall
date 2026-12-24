"""What the on-screen indicator says and how it looks. No window, no OS calls.

`Model` turns the messages from indicator.py into one `View`; `Painter` draws
a View as an RGBA image. indicator_win.py puts that image on the screen.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

GREY, BLUE, GREEN, VIOLET, ORANGE, YELLOW, RED = (
    (139, 144, 156),
    (64, 156, 255),
    (48, 209, 120),
    (160, 122, 255),
    (255, 149, 48),
    (255, 204, 64),
    (255, 84, 84),
)
WAIT_S = 60  # safety/gate.py terminal_confirm gives up after this long
IGNORED_S = 4.0
HINT_S = 8.0
SAID_S = 5.0
RESULT_S, QUESTION_S = 6.0, 30.0  # a result, or a question it asked, while it listens on
ACTED_S = 1.0  # an action stays up this long: a click takes milliseconds

# state: (icon, colour, animated, English, Russian)
STATES = {
    "starting": ("dots", GREY, True, "Starting", "Запускается"),
    "listening": ("mic", BLUE, False, "Listening", "Слушаю"),
    "speech": ("mic", GREEN, True, "I hear you", "Слышу вас"),
    "transcribing": ("dots", GREEN, True, "Recognizing speech", "Распознаю речь"),
    "ignored": ("mic", GREY, False, "Heard, but not a command", "Услышал, но это не команда"),
    "stt_error": ("cross", RED, False, "Could not recognize that", "Не удалось распознать"),
    "silent": ("mute", RED, False, "No sound from the microphone", "Нет звука с микрофона"),
    "thinking": ("dots", VIOLET, True, "Thinking", "Думает"),
    "acting": ("cursor", ORANGE, False, "Acting", "Действует"),
    "planning": ("cursor", BLUE, False, "Plan, nothing is clicked", "План, ничего не нажимает"),
    "say": ("speech", VIOLET, False, "Says", "Говорит"),
    "checking": ("dots", VIOLET, True, "Checking the result", "Проверяет результат"),
    "paused": ("pause", YELLOW, False, "Paused while you use the computer", "Пауза, пока вы за компьютером"),
    "waiting": ("ask", YELLOW, True, "Waiting for your answer", "Ждёт вашего ответа"),
}
FINAL = {
    "done": ("check", GREEN, "Done", "Готово"),
    "asked": ("ask", YELLOW, "Has a question, start it again to answer", "Есть вопрос, для ответа запустите снова"),
    "planned": ("check", BLUE, "Plan finished, nothing was clicked", "План готов, ничего не нажато"),
    "unverified": ("ask", YELLOW, "Finished, but not sure it worked", "Закончил, но не уверен в результате"),
    "stopped": ("stop", GREY, "Stopped", "Остановлен"),
    "stuck": ("cross", RED, "Got stuck", "Застрял"),
    "max_turns": ("cross", RED, "Ran out of turns", "Не успел, закончились ходы"),
    "timeout": ("cross", RED, "Ran out of time", "Не успел, вышло время"),
    "error": ("cross", RED, "Error", "Ошибка"),
    "nothing": ("stop", GREY, "Heard no command", "Не услышал команды"),
}
WORDS = {
    "hint": ("Say what to do", "Скажите, что сделать"),
    "hearing": ("I hear you, keep going", "Слышу вас, говорите"),
    "muted": ("Check that it is on and selected in Windows", "Проверьте, что он включён и выбран в Windows"),
    "details": ("Details are in the terminal", "Подробности в терминале"),
    "terminal": ("Answer y or n in the terminal", "Ответьте y или n в терминале"),
    "window_details": ("Details are in the window", "Подробности в окошке"),
    "window": ("Answer in the window below", "Ответьте в окошке ниже"),
    "sec": ("s", "с"),
    "live": ("LIVE", "LIVE"),
    "plan": ("PLAN", "ПЛАН"),
    "esc1": ("Esc: stop", "Esc: стоп"),
    "esc2": ("Esc twice: stop", "Esc дважды: стоп"),
    "off": ("OFF", "ВЫКЛЮЧЕН"),
    "question": ("Has a question, answer it aloud", "Есть вопрос, ответьте голосом"),
}


@dataclass(frozen=True)
class View:
    icon: str
    color: tuple[int, int, int]
    title: str
    detail: str = ""
    badge: str = ""
    badge_color: tuple[int, int, int] = GREY
    mic: str = "off"  # off | on | hot | silent
    animated: bool = False


class Model:
    """The indicator's state. `now` is any clock in seconds."""

    def __init__(self) -> None:
        self.ru = False
        self.live = False
        self.esc = 2  # presses of Esc that stop it
        self.window = False  # questions open in a window, not the terminal
        self.mic = "off"  # off | on | silent
        self.voice = "idle"  # idle | speech | transcribing
        self.partial = ""
        self.level = 0.0
        self.task: str | None = None  # None until a request was accepted
        self.state = "starting"
        self.detail = ""
        self.since = 0.0
        self.listening_since: float | None = None
        self.flash: tuple[str, str, float] | None = None  # state, text, until
        self.said = ("", 0.0)
        self.acted = ("", 0.0)
        self.final: tuple[str, str] | None = None
        self.result = ("", "", 0.0)  # of the last task, while it listens for the next: status, text, until
        self.off = False

    def word(self, key: str) -> str:
        return WORDS[key][self.ru]

    def apply(self, msg: dict, now: float) -> None:
        kind, text = msg.get("k"), str(msg.get("text") or "")
        if kind == "init":
            self.ru, self.live, self.window = bool(msg.get("ru")), bool(msg.get("live")), bool(msg.get("window"))
            self.esc = 1 if msg.get("esc") == 1 else 2
        elif kind == "mic":
            self.mic = msg["mic"]
            if self.mic == "on" and self.listening_since is None:
                self.listening_since = now
        elif kind == "level":
            self.level = max(0.0, min(1.0, float(msg["v"])))
        elif kind == "voice":
            if msg["s"] == "partial":
                self.partial = text
            elif msg["s"] in ("ignored", "stt_error"):
                self.flash = (msg["s"], text, now + IGNORED_S)
            else:
                self.voice, self.partial = msg["s"], ""
                if self.voice == "speech":
                    self.flash = None
        elif kind == "task":
            self.task, self.flash = text, None
            if self.state == "starting":
                self.state, self.detail, self.since = "thinking", "", now
        elif kind == "state":
            self.state, self.detail, self.since = msg["s"], text, now
            if self.state == "say":
                self.said = (text, now + SAID_S)
            elif self.state == "acting":
                self.acted = (text, now + ACTED_S)
        elif kind == "result":
            name = msg["s"] if msg["s"] in FINAL else "error"
            self.result = (name, text, now + (QUESTION_S if name == "asked" else RESULT_S))
            self.task, self.state, self.detail, self.flash = None, "starting", "", None
            self.said = self.acted = ("", 0.0)
        elif kind == "final":
            self.final = (msg["s"] if msg["s"] in FINAL else "error", text)

    def view(self, now: float) -> View:
        badge, badge_color = (self.word("live"), RED) if self.live else (self.word("plan"), BLUE)
        if self.live and self.task is not None:
            badge = self.word(f"esc{self.esc}")  # while it works, how to stop it matters most
        if self.final or self.off:
            name, text = self.final or ("stopped", "")
            icon, color, en, ru = FINAL[name]
            text = text or (self.word("window_details" if self.window else "details") if name == "error" else "")
            return View(icon, color, ru if self.ru else en, text, self.word("off"), GREY)
        hot = self.voice == "speech"
        mic = "hot" if hot else self.mic
        state, detail = self.state, self.detail
        if self.task is None and state == "starting" and self.mic != "off":
            if self.voice != "idle":
                state, detail = self.voice, self.partial
            elif now < self.result[2]:
                icon, color, en, ru = FINAL[self.result[0]]
                title = self.word("question") if self.result[0] == "asked" else ru if self.ru else en
                return View(icon, color, title, self.result[1], badge, badge_color, mic)
            elif self.flash and now < self.flash[2]:
                state, detail = self.flash[:2]
            elif self.mic == "silent":
                state, detail = "silent", self.word("muted")
            else:
                fresh = self.listening_since is not None and now - self.listening_since < HINT_S
                state, detail = "listening", self.word("hint") if fresh else ""
        elif state == "waiting":
            how = self.word("window" if self.window else "terminal")
            detail = f"{detail}\n{how}" if detail else how
        elif hot:
            detail = self.partial or self.word("hearing")
        elif state in ("thinking", "checking") and now < self.acted[1]:
            state, detail = "acting", self.acted[0]
        elif state in ("thinking", "checking") and not detail:
            # What it just said stays readable while it goes on.
            detail = self.said[0] if now < self.said[1] else self.task or ""
        if state == "acting" and not self.live:
            state = "planning"
        icon, color, animated, en, ru = STATES[state]
        title = ru if self.ru else en
        if state == "waiting":
            left = max(0, math.ceil(WAIT_S - (now - self.since)))
            title += f", {left} {self.word('sec')}"
        return View(icon, color, title, detail, badge, badge_color, mic, animated or hot)


# --------------------------------------------------------------------- drawing
FONT_DIR = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
TITLE, TEXT, ICONS = ("seguisb.ttf", "segoeuib.ttf"), ("segoeui.ttf",), ("SegoeIcons.ttf", "segmdl2.ttf")
GLYPHS = {
    "mic": "\ue720",
    "mute": "\uec54",
    "check": "\ue73e",
    "cross": "\ue711",
    "stop": "\ue71a",
    "ask": "\ue897",
    "pause": "\ue769",
    "speech": "\ue8bd",
    "cursor": "\ue7c9",
}
MAX_TEXT, MAX_LINES = 430, 3
MARGIN = 14  # room for the shadow around the pill


@lru_cache(maxsize=64)
def font(names: tuple[str, ...], size: int):
    for name in names:
        try:
            return ImageFont.truetype(str(FONT_DIR / name), size)
        except OSError:
            continue
    return ImageFont.load_default(size)


def wrap(text: str, f, width: float, lines: int = MAX_LINES) -> list[str]:
    """At most `lines` lines no wider than `width`; the rest becomes an ellipsis."""
    out: list[str] = []
    for part in text.splitlines():
        row = ""
        for word in part.split():
            while f.getlength(word) > width:  # a URL or a path: cut it
                cut = next(i for i in range(len(word), 0, -1) if i == 1 or f.getlength(word[:i]) <= width)
                if row:
                    out.append(row)
                    row = ""
                out.append(word[:cut])
                word = word[cut:]
            if row and f.getlength(f"{row} {word}") > width:
                out.append(row)
                row = word
            else:
                row = f"{row} {word}".strip()
        if row:
            out.append(row)
    if len(out) > lines:
        last = out[lines - 1]
        while last and f.getlength(last + "…") > width:
            last = last[:-1]
        out = [*out[: lines - 1], last.rstrip() + "…"]
    return out


@lru_cache(maxsize=32)
def _pill(w: int, h: int, r: int, m: int) -> Image.Image:
    """Background with its shadow and hairline border, drawn at 4x."""
    k = 4
    big = Image.new("L", (w * k, h * k), 0)
    ImageDraw.Draw(big).rounded_rectangle((0, 0, w * k - 1, h * k - 1), r * k, fill=255)
    mask = big.resize((w, h), Image.LANCZOS)
    inner = Image.new("L", (w * k, h * k), 0)
    ImageDraw.Draw(inner).rounded_rectangle((k, k, (w - 1) * k - 1, (h - 1) * k - 1), (r - 1) * k, fill=255)
    edge = ImageChops.subtract(mask, inner.resize((w, h), Image.LANCZOS))
    out = Image.new("RGBA", (w + 2 * m, h + 2 * m), (0, 0, 0, 0))
    shade = Image.new("L", out.size, 0)
    shade.paste(mask.point(lambda v: v * 110 // 255), (m, m + m // 5))
    out.putalpha(shade.filter(ImageFilter.GaussianBlur(m / 3)))
    body = Image.new("RGBA", (w, h), (19, 21, 27, 0))
    body.putalpha(mask.point(lambda v: v * 240 // 255))
    out.paste(body, (m, m), mask)
    line = Image.new("RGBA", (w, h), (255, 255, 255, 0))
    line.putalpha(edge.point(lambda v: v * 46 // 255))
    out.alpha_composite(line, (m, m))
    return out


@lru_cache(maxsize=64)
def _disc(d: int, color: tuple[int, int, int], alpha: int) -> Image.Image:
    big = Image.new("L", (d * 4, d * 4), 0)
    ImageDraw.Draw(big).ellipse((0, 0, d * 4 - 1, d * 4 - 1), fill=alpha)
    out = Image.new("RGBA", (d, d), (*color, 0))
    out.putalpha(big.resize((d, d), Image.LANCZOS))
    return out


def paint(view: View, scale: float = 1.0, t: float = 0.0, level: float = 0.0) -> Image.Image:
    """The pill with its shadow. `t` drives the animation, `level` the mic bars."""

    def px(v: float) -> int:
        return max(1, round(v * scale))

    title_f, text_f, badge_f = font(TITLE, px(14)), font(TEXT, px(13)), font(TITLE, px(10))
    lines = wrap(view.detail, text_f, px(MAX_TEXT))
    title_w, badge_w = title_f.getlength(view.title), badge_f.getlength(view.badge) + px(10)
    text_w = math.ceil(max([title_w + px(8) + badge_w, *(text_f.getlength(x) for x in lines)]))
    h = px(36) if not lines else px(34 + 18 * len(lines))
    icon_d, mic_w = px(24), px(44) if view.mic != "off" else 0
    w = px(10) + icon_d + px(10) + text_w + (px(14) + mic_w if mic_w else 0) + px(16)
    m = px(MARGIN)
    img = _pill(w, h, min(h // 2, px(18)), m).copy()
    d = ImageDraw.Draw(img)

    # The state: a coloured disc with its icon, breathing while something is going on.
    cx, cy = m + px(10) + icon_d // 2, m + (h // 2 if not lines else px(18))
    pulse = 0.5 + 0.5 * math.sin(t * 5) if view.animated else 0.0
    if view.animated:
        halo = icon_d + 2 * round(px(4) * pulse)
        img.alpha_composite(_disc(halo, view.color, 70), (cx - halo // 2, cy - halo // 2))
    img.alpha_composite(_disc(icon_d, view.color, 255), (cx - icon_d // 2, cy - icon_d // 2))
    ink = (16, 18, 24, 255)
    if view.icon == "dots":
        for i in range(3):
            up = 0.5 + 0.5 * math.sin(t * 7 - i * 0.9)
            dot = _disc(px(4), ink[:3], round(110 + 145 * up))
            img.alpha_composite(dot, (cx + (i - 1) * px(6) - px(4) // 2, cy - px(4) // 2 - round(px(2) * up)))
    else:
        d.text((cx, cy), GLYPHS[view.icon], font=font(ICONS, px(14)), fill=ink, anchor="mm")

    x = m + px(10) + icon_d + px(10)
    d.text((x, cy), view.title, font=title_f, fill=(255, 255, 255, 255), anchor="lm")
    bx, bh = x + round(title_w) + px(8), px(15)
    d.rounded_rectangle((bx, cy - bh // 2, bx + round(badge_w), cy - bh // 2 + bh), px(4), outline=(*view.badge_color, 255))
    d.text((bx + badge_w / 2, cy), view.badge, font=badge_f, fill=(*view.badge_color, 255), anchor="mm")
    for i, line in enumerate(lines):
        d.text((x, m + px(38 + 18 * i)), line, font=text_f, fill=(205, 209, 218, 255), anchor="lm")

    if mic_w:
        color = {"hot": GREEN, "silent": RED}.get(view.mic, (170, 175, 186))
        left = m + w - px(16) - mic_w
        glyph = GLYPHS["mute" if view.mic == "silent" else "mic"]
        d.text((left, cy), glyph, font=font(ICONS, px(15)), fill=(*color, 255), anchor="lm")
        for i, gain in enumerate((0.6, 1.0, 0.8, 0.5)):
            tall = px(3) + round(px(15) * min(1.0, level * gain * (1.15 if i % 2 else 1.0)))
            bar = left + px(21) + i * px(6)
            d.rounded_rectangle((bar, cy - tall // 2, bar + px(3), cy - tall // 2 + tall), px(1.5), fill=(*color, 255))
    return img
