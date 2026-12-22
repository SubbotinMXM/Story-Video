"""Длина рерайта: каждому ролику — своя, случайная, внутри заданного разброса и непохожая на соседние.

Почему одной случайной цели мало (22.12.2026: 46:12 и 46:13 на одном канале):
- цель выбиралась без памяти о прошлых роликах — просто случайные числа спокойно ложатся рядом;
- нейросеть пишет не ровно столько, сколько просили, а итог ни с чем не сверялся;
- длину звука задают СИМВОЛЫ, а не слова (диктор ~15 знаков в секунду): 6674 и 6500 слов дали одинаковые 46 минут.
Теперь число псевдослучайное: далеко от предыдущего ролика (JUMP) и заметно в стороне от недавних (GAP), а готовый
текст сверяется с ними по символам и с заданным разбросом; похож или вышел за разброс — середина текста чуть сжимается или раскрывается подробнее.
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
RECENT = 8  # со столькими последними роликами расходимся (сколько помещается в разброс — ближайшие важнее)
KEEP = 200
MINUTE = 145  # слов в минуте озвучки
GAP = 3.5 * MINUTE  # разница с недавними роликами — не меньше 3,5 минут
JUMP = 0.3  # с предыдущим роликом — ещё заметнее: 30% всего разброса (5000–10000 → от 1500 слов, это 10 минут)
WINDOW = 0.03  # сколько просим у нейросети: цель ±3%
PASSES = 8
PASSAGE_WORDS = 700  # правим куском: столько слов из середины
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


def _gap(lo: float, hi: float, minute: float = MINUTE) -> float:
    """Нужная разница; узкому разбросу 3,5 минуты велики — шестая часть:
    тогда место в стороне от трёх последних роликов есть всегда."""
    return min(GAP * minute / MINUTE, (hi - lo) / 6.1)


def _history(items: list[dict], group: str, field: str) -> list[float]:
    """Недавние ролики по важности: сначала того же канала, потом остальные; внутри — от последнего к старым."""
    fresh = [x for x in reversed(items) if x.get(field) or (field == "words" and x.get("target"))]
    same = [x for x in fresh if group and x.get("group") == group][:RECENT]
    rest = [x for x in fresh if x not in same][:RECENT]
    return [float(x.get(field) or x["target"]) for x in [*same, *rest]]


def choose(lo: int, hi: int, taken: list[float], rng: random.Random | None = None) -> int:
    """Случайное число слов из [lo, hi], заметно далёкое от недавних. taken — по важности: первым предыдущий ролик.
    Всем сразу места нет — отпускаем самые старые, предыдущий держим до конца."""
    rng = rng or random.SystemRandom()
    gap, jump = _gap(lo, hi), (hi - lo) * JUMP
    # уступаем по очереди: старые ролики → размер скачка от предыдущего; от трёх последних в стороне — всегда
    tries = [(keep, jump) for keep in range(len(taken), 2, -1)] + [(3, jump * k) for k in (0.85, 0.7, 0.5, 0)] + [(1, 0)]
    for keep, first in tries if taken else []:
        free = [w for w in range(lo, hi + 1)
                if abs(w - taken[0]) >= max(gap, first) and all(abs(w - t) >= gap for t in taken[1:keep])]
        if free:
            return rng.choice(free)
    return rng.choice(range(lo, hi + 1))


def pick(folder: Path, key: str, asked: str, group: str = "") -> str:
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
            mine = {"key": key, "asked": asked, "group": group, "target": choose(lo, hi, _history(items, group, "words")),
                    "at": round(time.time())}
            _save(folder, [*items, mine])
    target = int(mine["target"])
    half = max(1, round(min(target * WINDOW, (hi - lo) / 6)))
    return f"{max(lo, target - half)}–{min(hi, target + half)}"


def _goal(chars: int, lo: float, hi: float, taken: list[float], per: float) -> tuple[float | None, int]:
    """До скольких символов довести текст и от скольких роликов это место в стороне: ближайшее место внутри разброса, далёкое от недавних роликов. Уже хорошо —
    сами chars. Далеко двигать пришлось бы — отпускаем самые старые ролики: переписывать полтекста ради длины нельзя."""
    gap = _gap(lo, hi, MINUTE * per)
    reach = PASSES * PASSAGE_WORDS * SHIFT * per * 0.8
    for keep in range(len(taken), -1, -1):
        near = taken[:keep]

        def fits(x: float) -> bool:
            return lo <= x <= hi and all(abs(x - t) >= gap for t in near)

        if fits(chars):
            return chars, keep
        pad = 30 * per  # с запасом: нейросеть попадёт не точно
        options = [lo + pad, hi - pad, *(t - gap - pad for t in near), *(t + gap + pad for t in near)]
        options = [x for x in options if fits(x) and abs(x - chars) <= reach]
        if options:
            return min(options, key=lambda x: abs(x - chars)), keep
    if lo <= chars <= hi:
        return None, 0
    return (lo + pad if chars < lo else hi - pad), 0  # далеко за разбросом — хотя бы к его краю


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
    where = (0.45, 0.6, 0.3, 0.7, 0.52, 0.38, 0.23, 0.78)[n % 8]
    a = min(ends, key=lambda e: abs(e - len(story) * where))
    size = len(story) / max(1, len(story.split())) * PASSAGE_WORDS
    b = min((e for e in ends if e > a), key=lambda e: abs(e - a - size), default=a)
    return a, min(b, int(len(story) * 0.92)) if b <= len(story) * 0.92 else max((e for e in ends if a < e <= len(story) * 0.92), default=a)


def finish(folder: Path, key: str, asked: str, story: str, edit: Callable[[str, str], str | None],
           group: str = "") -> str:
    """Готовый текст: внутри заданного разброса и не одной длины с последними роликами. edit(system, user) — нейросеть.
    Итог записывается, чтобы следующие ролики разошлись уже с ним."""
    words = len(story.split())
    lo_w, hi_w = word_range(asked)
    usable = bool(_numbers(asked)) and words >= lo_w * 0.6  # совсем короткий текст — это сбой рерайта, а не длина
    goal: float | None = None  # выбирается один раз: пересчёт на каждом шаге уводил уже подогнанный текст к новой цели
    keep, seen, tried = 0, None, []
    for n in range(PASSES + 1):
        words, chars = len(story.split()), len(story)
        with _lock:
            items = _load(folder)
            per = chars / max(1, words)
            lo, hi, taken = lo_w * per, hi_w * per, _history(items, group, "chars")
            gap = _gap(lo, hi, MINUTE * per)
            if usable and (goal is None or taken != seen):  # второе — пока правили, закончился соседний ролик
                goal, keep = _goal(chars, lo, hi, taken, per)
                seen = taken
            near = min((abs(chars - t) for t in taken[:keep]), default=gap)
            done = not usable or goal is None or (lo <= chars <= hi and near >= gap * 0.97)
            # на случай, если правок не хватит: лучший из вариантов — в разбросе и дальше всех от ближайших роликов
            tried.append((lo <= chars <= hi, min((abs(chars - t) for t in taken[:3]), default=gap), -n, story))
            if done or n == PASSES:
                if not done:
                    story = max(tried)[3]
                    words, chars = len(story.split()), len(story)
                if usable and (goal is None or not done):
                    log(f"Длина: {words} слов — развести с последними роликами или уложить в {asked} не вышло, оставляю")
                mine = next((x for x in reversed(items) if x["key"] == key and not x.get("chars")), None)
                if mine is None:
                    mine = {"key": key, "asked": asked, "group": group, "target": words}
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
