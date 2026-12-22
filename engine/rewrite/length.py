"""Длина рерайта: каждому ролику — своя, случайная, внутри заданного разброса и непохожая на соседние.

Почему одной случайной цели мало (22.12.2026: 46:12 и 46:13 на одном канале):
- цель выбиралась без памяти о прошлых роликах — две близкие цели подряд никто не замечал;
- нейросеть пишет не ровно столько, сколько просили, а итог ни с чем не сверялся;
- длину звука задают СИМВОЛЫ, а не слова (диктор ~15 знаков в секунду): 6674 и 6500 слов дали одинаковые 46 минут.
Теперь цель держится в стороне от последних роликов, а готовый текст сверяется с ними по символам и с заданным
разбросом; похож или вышел за разброс — середина текста чуть сжимается или раскрывается подробнее.
"""

from __future__ import annotations

import json
import random
import re
import threading
import time
from collections.abc import Callable
from pathlib import Path

from engine.core.jsonish import json_dict
from engine.core.logutil import log
from engine.rewrite.prompts import word_range

FILE = "lengths.json"
RECENT = 12  # с последними роликами сверяемся (любые каналы: зритель и владелец видят их рядом)
KEEP = 200
# на столько должна отличаться длина. Копия ролика для второго канала идёт со скоростью 99% — запас больше 1%
GAP = 0.035
MIN_GAP = 0.012  # узкий разброс, всем по 3,5% не разойтись — расходимся насколько можно
WINDOW = 0.03  # сколько просим у нейросети: цель ±3%
PASSES = 6
PASSAGE_WORDS = 500  # правим куском: столько слов из середины
SHIFT = 0.3  # за раз меняем кусок не больше чем на 30% — иначе это уже другой текст
_lock = threading.Lock()


def _numbers(words: str) -> int:
    return len(re.findall(r"\d+", (words or "").replace(" ", "")))


def _load(folder: Path) -> list[dict]:
    try:
        raw = json.loads((folder / FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [x for x in raw if isinstance(x, dict) and x.get("key")] if isinstance(raw, list) else []


def _save(folder: Path, items: list[dict]) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / (FILE + ".tmp")
    tmp.write_text(json.dumps(items[-KEEP:], ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(folder / FILE)


def gap_for(lo: float, hi: float, taken: list[float]) -> float:
    """Насколько (доля) развести ролики: 3,5%, а в узком разбросе — сколько помещается."""
    inside = sum(1 for t in taken if lo <= t <= hi)
    return max(MIN_GAP, min(GAP, (hi - lo) / hi / (2 * (inside + 1))))


def _free(value: float, taken: list[float], gap: float) -> bool:
    return all(abs(value - t) >= gap * max(value, t) for t in taken)


def choose(lo: int, hi: int, taken: list[float], rng: random.Random | None = None) -> int:
    """Случайное число слов из [lo, hi], не похожее на недавние. Места совсем нет — самое далёкое от них."""
    rng = rng or random.SystemRandom()
    gap = gap_for(lo, hi, taken)
    free = [w for w in range(lo, hi + 1) if _free(w, taken, gap)]
    if free:
        return rng.choice(free)
    far = max(min(abs(w - t) for t in taken) for w in range(lo, hi + 1))
    return rng.choice([w for w in range(lo, hi + 1) if min(abs(w - t) for t in taken) >= far * 0.8])


def pick(folder: Path, key: str, asked: str) -> str:
    """Цель этого ролика — узкое окно «6400–6800» внутри разброса. Повтор незаконченной задачи (сбой, перезапуск) берёт
    ту же цель — готовые части сценария не пропадают; новый рерайт — всегда новое случайное число. Одно число — как есть."""
    if _numbers(asked) < 2:
        return asked
    lo, hi = word_range(asked)
    if hi <= lo:
        return asked
    with _lock:
        items = _load(folder)
        mine = next((x for x in reversed(items) if x["key"] == key and x.get("asked") == asked and not x.get("chars")), None)
        if mine is None:
            taken = [float(x.get("words") or x["target"]) for x in items[-RECENT:]]
            mine = {"key": key, "asked": asked, "target": choose(lo, hi, taken), "at": round(time.time())}
            _save(folder, [*items, mine])
    target = int(mine["target"])
    half = max(1, round(min(target * WINDOW, (hi - lo) / 6)))
    return f"{max(lo, target - half)}–{min(hi, target + half)}"


def _goal(chars: int, lo: float, hi: float, taken: list[float]) -> float | None:
    """До скольких символов довести текст: ближайшее свободное место внутри разброса. Уже всё хорошо — сами chars."""
    gap = gap_for(lo, hi, taken)
    if lo <= chars <= hi and _free(chars, taken, gap):
        return chars
    step = gap * 1.25
    options = [lo * 1.015, hi * 0.985, *(t * (1 - step) for t in taken), *(t * (1 + step) for t in taken)]
    options = [x for x in options if lo <= x <= hi and _free(x, taken, gap)]
    return min(options, key=lambda x: abs(x - chars)) if options else None


_SYSTEM = """Ты — редактор текста для озвучки. Тебе дают отрывок из СЕРЕДИНЫ готового рассказа.
Перепиши отрывок так, чтобы в нём стало около {want} слов (сейчас {now}).
{how}
Сохрани язык, стиль, имена, цифры, порядок событий и все важные факты; первая и последняя фразы должны так же
стыковаться с соседним текстом. Знаки ударения оставь как есть. Ответь только JSON: {{"text": "переписанный отрывок"}}."""
_SHORTER = "Убери повторы, вводные слова и второстепенные описания. Ничего нового не добавляй."
_LONGER = ("Раскрой подробнее то, что в отрывке УЖЕ сказано: чувства, обстановку, причины и следствия. "
           "Новых фактов, имён, дат, цитат и событий не придумывай.")


def _passage(story: str, n: int) -> tuple[int, int]:
    """Границы куска ~PASSAGE_WORDS слов по предложениям. Начало (хук) и финал не трогаем; каждый проход — другое место."""
    ends = [m.end() for m in re.finditer(r"[.!?…]+[»\")]*\s+", story)]
    if len(ends) < 6:
        return 0, 0
    where = (0.45, 0.6, 0.3, 0.7, 0.52, 0.38)[n % 6]
    a = min(ends, key=lambda e: abs(e - len(story) * where))
    size = len(story) / max(1, len(story.split())) * PASSAGE_WORDS
    b = min((e for e in ends if e > a), key=lambda e: abs(e - a - size), default=a)
    return a, min(b, int(len(story) * 0.92)) if b <= len(story) * 0.92 else max((e for e in ends if a < e <= len(story) * 0.92), default=a)


def finish(folder: Path, key: str, asked: str, story: str, edit: Callable[[str, str], str | None]) -> str:
    """Готовый текст: внутри заданного разброса и не одной длины с последними роликами. edit(system, user) — нейросеть.
    Итог записывается, чтобы следующие ролики разошлись уже с ним."""
    words = len(story.split())
    lo_w, hi_w = word_range(asked)
    usable = bool(_numbers(asked)) and words >= lo_w * 0.6  # совсем короткий текст — это сбой рерайта, а не длина
    for n in range(PASSES + 1):
        words, chars = len(story.split()), len(story)
        with _lock:
            items = _load(folder)
            taken = [float(x["chars"]) for x in [i for i in items if i.get("chars")][-RECENT:]]
            per = chars / max(1, words)
            goal = _goal(chars, lo_w * per, hi_w * per, taken) if usable else chars
            if goal == chars or goal is None or n == PASSES:
                if goal is None or (goal != chars and usable):
                    log(f"Длина: {words} слов — развести с последними роликами или уложить в {asked} не вышло, оставляю")
                mine = next((x for x in reversed(items) if x["key"] == key and not x.get("chars")), None)
                if mine is None:
                    mine = {"key": key, "asked": asked, "target": words}
                    items.append(mine)
                items = [*(x for x in items if x is not mine), {**mine, "words": words, "chars": chars, "at": round(time.time())}]
                _save(folder, items)
                return story
        a, b = _passage(story, n)
        now = len(story[a:b].split())
        if now < 120:
            usable = False
            continue
        delta = max(-now * SHIFT, min(now * SHIFT, (goal - chars) / per))
        want = round(now + delta)
        log(f"Длина: {words} слов ({chars} знаков) — похоже на недавний ролик или вне разброса {asked}, "
            f"довожу до ~{round(goal / per)} слов")
        raw = edit(_SYSTEM.format(want=want, now=now, how=_SHORTER if delta < 0 else _LONGER), story[a:b].strip())
        try:
            new = str(json_dict(raw or "").get("text") or "").strip()
        except (ValueError, TypeError, AttributeError):
            new = ""
        got = len(new.split())
        # правка в нужную сторону и не сломала кусок (не пересказ и не раздувание)
        if got and (got < now if delta < 0 else got > now) and now * 0.5 <= got <= now * 1.6 and new[-1] in ".!?…»\")":
            story = story[:a] + new + (story[a:b][len(story[a:b].rstrip()):] or " ") + story[b:]
    return story
