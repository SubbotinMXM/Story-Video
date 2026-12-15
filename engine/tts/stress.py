"""Ударения в именах и фамилиях для диктора: знак ударения (U+0301) после ударной гласной.

10.12.2026: диктор VoiceGen (Cartesia sonic-3.6) читает имена знаменитостей наугад («ХАбенский»). Проверено
владельцем на слух: знак ударения над гласной («Хабе́нский», «графе́») диктор читает верно. Ударения берём из
русской Википедии: первая строка статьи о человеке идёт с ударениями («Константи́н Ю́рьевич Хабе́нский»).

Знак ставится только в текст, который уходит диктору: сценарий, субтитры и описание остаются чистыми
(субтитры строятся из сценария — см. slides/subtitles.py).
"""

from __future__ import annotations

import json
import os
import re
import threading
from collections import Counter
from collections.abc import Callable
from pathlib import Path

from engine.core.config import DATA_DIR
from engine.core.logutil import log

ACUTE = "́"
VOWELS = "аеёиоуыэюяАЕЁИОУЫЭЮЯ"
CACHE_FILE = DATA_DIR / "cache" / "stress_names.json"
WIKI_API = "https://ru.wikipedia.org/w/api.php"
MAX_LOOKUPS = 15  # сочетаний «Имя Фамилия» на один текст
TIMEOUT = 12.0

_WORD = r"[А-ЯЁ][а-яё]+(?:-[А-ЯЁ][а-яё]+)?"
_NAME_RE = re.compile(rf"(?<![\w-])({_WORD}(?:\s+{_WORD}){{1,2}})(?![\w-])")
_TOKEN_RE = re.compile(r"[А-ЯЁа-яё́-]+")
_lock = threading.Lock()

# омографы в однозначных сочетаниях (только с предлогом — тогда смысл один): «в графе» — строка документа,
# не граф-титул; 10.12.2026 диктор прочёл «в грАфе»
_FIXED = (
    (re.compile(r"(?<![\w-])((?:[Вв]|[Ии]з)\s+)граф(е|у)(?![\w-])"), lambda m: f"{m.group(1)}граф{m.group(2)}{ACUTE}"),
    (re.compile(r"(?<![\w-])([Ии]з\s+)графы(?![\w-])"), lambda m: f"{m.group(1)}графы{ACUTE}"),
)

# обычные слова, в которых диктор ошибается в ударении (не омографы — у них одно правильное ударение, но синтезатор
# его не знает): основа со знаком ударения + окончания (ударение в этих словах не переходит на окончание).
# 15.12.2026: «варежку» диктор прочёл с ударением не на «а». Сюда же — слова с «трудным» ударением из
# орфоэпического словаря. Список пополняется: каждое слово, на котором диктор ошибся, — сюда.
_NOUN = r"(?:а|и|е|у|ой|ою|ам|ами|ах)?"
_MASC = r"(?:а|е|у|ом|ы|ов|ам|ами|ах)?"
_ADJ = r"(?:ый|ий|ая|ое|ые|ого|ой|ому|ую|ом|ых|ым|ыми)"
HARD_WORDS = (
    ("ва́реж", r"к" + _NOUN + r"|ек"),  # варежка, варежку, варежек
    ("кварта́л", _MASC),
    ("катало́г", _MASC),
    ("догово́р", _MASC),
    ("некроло́г", _MASC),
    ("цеме́нт", _MASC),
    ("до́суг", _MASC),
    ("ба́нт", _MASC),
    ("то́рт", r"(?:а|е|у|ом|ы|ов|ам|ами|ах)"),
    ("кра́н", r"(?:а|е|у|ом|ы|ов|ам|ами|ах)"),
    ("щеко́лд", _NOUN),
    ("ту́фл", r"(?:я|и|е|ю|ей|ям|ями|ях)"),
    ("ту́фел", r"ь"),
    ("ку́хонн", _ADJ),
    ("ходата́йств", r"(?:о|а|е|у|ом|ам|ами|ах)?"),
    ("обеспе́чени", r"(?:е|я|ю|ем|и)"),
    ("ме́стност", r"(?:ь|и|ью|ей|ям|ями|ях)"),
    ("о́трочеств", r"(?:о|а|е|у|ом)"),
    ("щаве́л", r"ь"),
    ("жалюзи́", r""),
    ("ало́э", r""),
    ("краси́вее", r""),
    ("мастерски́", r""),
    ("звони́", r"(?:т|шь|м|те)"),
    ("звоня́т", r""),
    ("включи́", r"(?:т|шь|м|те)"),
    ("включа́т", r""),
)


def _hard_re() -> re.Pattern:
    alts = "|".join(f"(?P<w{k}>{re.escape(stem.replace(ACUTE, ''))}(?:{end}))" for k, (stem, end) in enumerate(HARD_WORDS))
    return re.compile(rf"(?<![\w{ACUTE}-])(?:{alts})(?![\w{ACUTE}-])", re.IGNORECASE)


HARD_RE = _hard_re()


def mark_hard(text: str) -> str:
    """Слова из HARD_WORDS — со знаком ударения (регистр букв сохраняется)."""

    def put(m: re.Match) -> str:
        word = m.group(0)
        k = int(next(name for name, val in m.groupdict().items() if val is not None)[1:])
        at = HARD_WORDS[k][0].index(ACUTE)
        return word[:at] + ACUTE + word[at:]

    return HARD_RE.sub(put, text)


# (запрос) → первая строка статьи с ударениями; "" — не нашли
Lookup = Callable[[str], str]


def _vowels(word: str) -> int:
    return sum(ch in VOWELS for ch in word)


def _plain(word: str) -> str:
    return word.replace(ACUTE, "")


def _accented(lead: str) -> list[tuple[str, int]]:
    """Слова первой строки статьи с ударением: (слово без знака, номер ударной буквы)."""
    out = []
    for tok in _TOKEN_RE.findall(lead):
        if ACUTE not in tok:
            continue
        i = tok.index(ACUTE)
        out.append((_plain(tok), i - 1))
    return out


def _shared(a: str, b: str) -> int:
    """Длина основы, которую обязаны разделять форма в тексте и словарная форма (падежи меняют конец)."""
    return max(3, min(len(a), len(b)) - 2)


def _same_word(form: str, base: str, stress: int) -> bool:
    """form — та же основа, что base, и ударная буква в ней на том же месте (Константи́н → Константи́ну)."""
    k = _shared(form, base)
    f, b = form.lower(), base.lower()
    return stress <= k and stress < len(f) and f[:k] == b[:k] and f[stress] == b[stress]


def rules_for(phrase: str, lead: str) -> list[tuple[str, int]]:
    """Ударения для слов phrase, подтверждённые статьёй: каждое слово сверяется отдельно (поиск «Веры Меньшовой»
    даёт статью о Юлии Меньшовой — фамилию берём, имя нет)."""
    out = []
    accented = _accented(lead)
    for form in phrase.split():
        for base, stress in accented:
            if _vowels(base) > 1 and "ё" not in base.lower() and _same_word(form, base, stress):
                out.append((base, stress))
                break
    return out


def wiki_lead(phrase: str) -> str:
    """Первая строка статьи русской Википедии по запросу, с ударениями (поиск и текст — одним запросом).
    Сервис отказал — исключение (в кэш не пишем, спросим в следующий раз)."""
    import time

    import httpx

    params = {"action": "query", "generator": "search", "gsrsearch": phrase, "gsrlimit": 1, "prop": "extracts",
              "exintro": 1, "explaintext": 1, "exsentences": 1, "redirects": 1, "format": "json"}
    headers = {"User-Agent": "story-video/1.0 (name stress lookup)"}
    try:
        with httpx.Client(timeout=TIMEOUT, headers=headers) as c:
            for attempt in range(4):
                r = c.get(WIKI_API, params=params)
                if r.status_code == 429 or not r.headers.get("content-type", "").startswith("application/json"):
                    # частота ограничена: ждём, сколько просит сервис (не больше 15 с)
                    time.sleep(min(15.0, float(r.headers.get("Retry-After") or 0) or 2.0 * (attempt + 1)))
                    continue
                pages = (r.json().get("query") or {}).get("pages") or {}
                return str(next(iter(pages.values()), {}).get("extract") or "")[:400]
        raise RuntimeError(f"HTTP {r.status_code}")
    except Exception as exc:  # ударения — улучшение, а не условие: без сети озвучка идёт как раньше
        log(f"Ударения: Википедия не ответила ({str(exc)[:100]})")
        raise


def _load(path: Path) -> dict[str, str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(path: Path, data: dict[str, str]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def names(text: str, limit: int = MAX_LOOKUPS) -> list[str]:
    """Сочетания из 2–3 слов с заглавной буквы («Игоря Николаева»), частые — первыми."""
    found = Counter(m.group(1) for m in _NAME_RE.finditer(text))
    return [p for p, _n in found.most_common(limit)]


def mark(text: str, *, lookup: Lookup | None = None, cache_file: Path | None = None) -> str:
    """Текст для диктора: в именах и фамилиях из Википедии — знак ударения. Не русский текст — как есть."""
    if not text or len(re.findall(r"[А-Яа-яЁё]", text[:3000])) < 50:
        return text
    for pattern, repl in _FIXED:
        text = pattern.sub(repl, text)
    text = mark_hard(text)
    if lookup is None and os.environ.get("STORY_VIDEO_STRESS_OFF"):  # тесты: без похода в Википедию
        return text
    lookup = lookup or wiki_lead
    path = cache_file or CACHE_FILE
    with _lock:
        cache = _load(path)
    rules: dict[str, int] = {}
    asked = False
    for phrase in names(text):
        if phrase not in cache:
            try:
                cache[phrase] = lookup(phrase)
            except Exception:
                continue  # нет сети — в кэш не пишем, попробуем в следующий раз
            asked = True
        for base, stress in rules_for(phrase, cache[phrase]):
            rules.setdefault(base, stress)
    if asked:
        with _lock:
            merged = _load(path)
            merged.update(cache)
            _save(path, merged)
    if not rules:
        return text

    def put(m: re.Match) -> str:
        word = m.group(0)
        if ACUTE in word or not word[:1].isupper() or _vowels(word) < 2:
            return word
        for base, stress in rules.items():
            if _same_word(word, base, stress):
                return word[:stress + 1] + ACUTE + word[stress + 1:]
        return word

    out = re.sub(r"(?<![\w-])[А-ЯЁ][а-яё]+(?![\w-])", put, text)
    marked = sorted({_plain(w) for w in re.findall(r"\w*" + ACUTE + r"\w*", out)})
    if marked:
        log("Ударения для диктора: " + ", ".join(sorted({b[:s + 1] + ACUTE + b[s + 1:] for b, s in rules.items()})))
    return out
