"""Обложки YouTube по образцу: оригинал → промпт → несколько вариантов → лучший → (переводы текста).

Как это работает:
1. Обложка-образец (оригинал конкурента или своя картинка) уходит нейросети с «глазами»: она пишет промпт
   для генератора — та же композиция, ракурс, эмоции, обстановка, приёмы кликбейта, новые лица только у безымянных людей,
   немного другая расстановка и текст с тем же смыслом (на языке ролика), цветокоррекция и фигуры героев — как на образце.
2. Генератор (RoyalTechno: Nano Banana 2.1, жёстко в коде) делает 3 варианта; образец идёт ему как картинка-референс.
3. Нейросеть смотрит на образец и все варианты одним листом и выбирает лучший: цепляет, текст читается
   и без ошибок, нет уродливых рук и одинаковых лиц. Второго круга нет (MAX_ROUNDS = 1). Лучший слабее
   образца — ОДИН повторный разбор образца с замечаниями редактора и ещё 1 вариант, потом лучший из четырёх:
   на обложку не больше 4 картинок (цель — 3). Бесплатно повторяются только задачи, которые генератор отклонил или уронил
   (за них RoyalTechno деньги возвращает).
4. Перевод: та же картинка, меняется только текст (генератор правит готовую обложку).

Всё сохраняется в папку работы: образец, варианты, промпт, выбор (cover.json) — можно посмотреть и заменить.
Отправленные задачи генератора записываются сразу (cover_jobs.json): после сбоя «Продолжить» не платит повторно.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import tempfile
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import httpx

from engine.core.jsonish import json_object
from engine.core.cancel import CancelledError, CancelToken
from engine.core.logutil import log
from engine.publish import cover_portraits, hedging
from engine.publish.cover_prompts import NO_HEDGE_RU, PROFANITY_RU, WISH_CHECK, WISH_PICK, wish_note
from engine.publish.cover_prompts import render as _P

ProgressCb = Callable[[float, str], None]

# Жёстко в коде (13.12.2026): одна модель и одно число вариантов на всех компьютерах — настройки и шаблоны
# этого не меняют. Раньше модель/число вариантов брались из настроек, и у другого клиента стояла Pro 2K × 3.
# 26.12.2026: вариантов снова 3 (решение пользователя) — картинки по подписке, 500 в день и до 3 одновременно.
COVER_MODEL = "nano-banana-2"  # Nano Banana 2.1, 2 цента за картинку
DEFAULT_MODEL = COVER_MODEL
DEFAULT_VARIANTS = 3
MAX_VARIANTS = 3  # вариантов за первый заход
REDO_VARIANTS = 1  # первый заход слабее образца — ещё столько; всего на обложку не больше 4 картинок
FILTER_TRIES = 3  # спокойный вариант обложки — только после стольких отказов фильтра генератора
CALM_TAG = "-спокойно"
_FILTER_WORDS = ("content filter", "content policy", "moderat", "safety")
# провайдер не принял картинку-образец при загрузке (18.12: дети и младенцы на обложке донора) — та же картинка
# не пройдёт и при повторе: это отказ фильтра, сразу спокойный вариант (без картинки донора, если есть фото людей)
_IMAGE_REFUSED = ("refused the input image",)
MAX_ROUNDS = 1  # один круг: из готовых вариантов берём лучший, второй круг не генерируем (деньги)
WAIT_SEC = 15 * 60
POLL_SEC = 5.0
JOBS_FILE = "cover_jobs.json"
INFO_FILE = "cover.json"
MAX_REFS = 10  # картинок-образцов в одном запросе к генератору (RoyalTechno: не больше 10, образец тоже считается)
REF_MAX_SIDE = 1600  # образец для генератора и нейросети — не больше (data URI ≤ 5 МБ)


class CoverError(RuntimeError):
    pass


class NothingMade(CoverError):
    """Генератор не отдал ни одной картинки: все варианты отклонены или не доделаны. Стоит попробовать ещё раз."""

    def __init__(self, message: str, *, tries: int, reason: str, filtered: int = 0) -> None:
        super().__init__(message)
        self.tries, self.reason = tries, reason
        self.filtered = filtered  # сколько попыток отклонил фильтр содержимого


class UnsafeOnly(NothingMade):
    """Генератор сделал картинки (за них заплачено), но проверка забраковала все, и спокойный вариант тоже.
    Автоматически не повторяем: каждый повтор — снова платные картинки; решает человек."""


class FaceRolesFailed(CoverError):
    """Два полных ответа не дали непротиворечивых ролей. Сетевые ошибки сюда не попадают."""


class PortraitsFailed(CoverError):
    """Во всех вариантах, и после переделки, лица не прошли проверку. Автоматически не повторяем: повтор
    проверял бы те же картинки (26.12.2026: пять раз подряд), решает человек."""


class TextOnFace(CoverError):
    """Надпись закрывает лицо человека во всех вариантах и после правки — такую обложку не ставим никогда.
    Автоматически не повторяем (картинки платные); решает человек."""


# надпись «на лице»: строка заходит в рамку крупного лица не меньше чем на эту долю его ширины И высоты.
# Касание краем — не в счёт: рамка лица чуть ниже подбородка, рамка строки — чуть выше букв. 14.12 «ВРАЧ ВЫТАЩИЛ»
# легло на лицо на 42% ширины и 31% высоты лица; исправленная обложка — 5% по высоте (строка под подбородком)
FACE_TEXT_MIN = 0.08


@dataclass
class CoverSettings:
    api_key: str  # RoyalTechno
    model: str = DEFAULT_MODEL
    variants: int = DEFAULT_VARIANTS
    llm: tuple[str, str, str] | None = None  # (ключ, адрес, модель)
    prompts: dict[str, str] = field(default_factory=dict)  # роль → свой текст промпта (пусто — стандартный)
    title_variants: int = 3  # сколько вариантов названия писать (выбирается лучший)
    wish: str = ""  # пожелание автора своими словами: что точечно изменить в обложке и названии (необязательно)

    def __post_init__(self) -> None:
        self.variants = max(1, min(MAX_VARIANTS, int(self.variants or DEFAULT_VARIANTS)))
        self.model = self.model or DEFAULT_MODEL


@dataclass
class CoverResult:
    path: Path  # выбранная обложка
    variants: list[Path]
    prompt: str
    text: list[str]  # надписи на обложке (строки)
    notes: list[str] = field(default_factory=list)
    translations: dict[str, Path] = field(default_factory=dict)  # язык → обложка
    model: str = ""  # id модели генератора (nano-banana-pro-2k)
    acceptable: bool = True  # редактор признал лучший вариант годным (не слабее образца)

    def as_dict(self) -> dict[str, Any]:
        return {"path": str(self.path), "variants": [str(v) for v in self.variants], "prompt": self.prompt,
                "text": self.text, "notes": self.notes, "model": self.model, "model_label": model_label(self.model),
                "translations": {k: str(v) for k, v in self.translations.items()}}


# ---------- промпты ----------
# Тексты промптов — в engine/publish/cover_prompts.py (стандартные) и в настройках (свои версии, раздел «Обложки»).



# ---------- нейросеть ----------


def _client(llm: tuple[str, str, str] | None):
    if not llm or not llm[0]:
        raise CoverError("Для обложек нужен ключ LLM (Настройки → LLM)")
    from engine.slides.llm_client import LLMClient

    return LLMClient(llm[0], llm[2], llm[1])


def _json(raw: str) -> dict:
    data = json_object(raw)
    if data is None:
        raise CoverError(f"нейросеть ответила не JSON-объектом: {(raw or '')[:200]}")
    return data


def _lines(value: Any) -> list[str]:
    if isinstance(value, str):
        value = value.splitlines()
    return [str(x).strip() for x in (value or []) if str(x).strip()]


def _ask_text(llm, label: str, system: str, user: str) -> dict:
    client = _client(llm)
    try:
        return _json(client.complete(label=label, system=system, user=user))
    finally:
        client.close()


def _complete_check(label: str, data: dict, user: str) -> bool:
    if label == "cover_safety":
        return isinstance(data.get("banned"), list) and all(type(n) is int and n > 0 for n in data["banned"])
    count = re.search(r"Всего ответов в portraits: (\d+)", user)
    return bool(count and cover_portraits._complete(data.get("portraits"), int(count[1]))
                and all(field not in user or isinstance(data.get(field), bool) for field in ("same_cast", "helpers_ok"))
                and "panels" not in user)


# У двух выкладок одного ролика одни и те же листы. Храним только проверенные ответы
# в памяти процесса, без самих картинок и ключей доступа.
_image_checks: dict[bytes, dict] = {}


def _ask_image(llm, label: str, system: str, user: str, image: bytes) -> dict:
    key = None
    if label in ("cover_safety", "cover_portraits") and llm and len(llm) == 3:
        query = json.dumps([llm[1:], label, system, user], ensure_ascii=False).encode()
        key = hashlib.sha256(query + image).digest()
        if (cached := _image_checks.get(key)) is not None:
            log(f"Обложка: {label} — этот лист уже проверен")
            return cached
    client = _client(llm)
    try:
        raw = client.complete_vision(label=label, system=system, user_text=user,
                                     image_b64=base64.b64encode(image).decode(), mime="image/jpeg")
        data = _json(raw)
        if key is not None and _complete_check(label, data, user):
            if len(_image_checks) >= 128:
                _image_checks.clear()
            _image_checks[key] = data
        return data
    finally:
        client.close()


def lang_label(code: str) -> str:
    names = {"ru": "русский", "en": "английский", "es": "испанский", "de": "немецкий", "fr": "французский",
             "pt": "португальский", "it": "итальянский", "pl": "польский", "uk": "украинский", "tr": "турецкий",
             "ro": "румынский", "nl": "нидерландский", "cs": "чешский", "ja": "японский", "ko": "корейский",
             "zh": "китайский", "ar": "арабский", "hi": "хинди", "id": "индонезийский", "vi": "вьетнамский"}
    c = (code or "").split("-")[0].lower()
    return f"{names[c]} ({c})" if c in names else (c or "тот же язык, что в надписях образца")


def clean_hedging(llm, lines: list[str], language: str, *, original: list[str] | None = None) -> list[str]:
    """Надписи без слов-оговорок («слухи», «домыслы», «якобы»…) и пометок «инсценировка/вымышленная сцена»:
    нашлись — нейросеть переписывает (до 2 раз), не вышло — слова вырезаются, строки-пометки выкидываются.
    Правило пользователя: на обложке их не бывает никогда. original — надписи образца (подсказка, чем заменить)."""
    bad = hedging.found(lines)
    if not bad:
        return lines
    log(f"Обложка: в надписи слова-оговорки ({', '.join(bad)}) — переписываю")
    user = ("Надписи обложки (JSON): " + json.dumps(lines, ensure_ascii=False)
            + (("\nНадписи образца (JSON): " + json.dumps(original, ensure_ascii=False)) if original else "")
            + f"\nПерепиши их без слов-оговорок, язык: {lang_label(language)}. Утвердительно, резко и провокационно (не вопрос, не оправдание), та же крупность и "
            "регистр (ЗАГЛАВНЫЕ — так же), то же число строк, не длиннее. Строку-пометку «инсценировка», «вымышленная "
            "сцена», «реконструкция» замени резким ярлыком или заголовком того же смысла, что строка образца на этом "
            "месте («СРОЧНО» → «ЭКСТРЕННО», «СЪЁМКИ СОРВАНЫ» → «ЭФИР СОРВАН»), — история подаётся как правда. "
            "Ответ — только JSON: {\"text\": [\"строка 1\", …]}")
    for _ in range(2):
        try:
            data = _ask_text(llm, "cover_no_hedge", "Ты редактор надписей на YouTube-обложках." + NO_HEDGE_RU, user)
        except Exception as exc:
            log(f"Обложка: переписать надпись без оговорок не вышло ({str(exc)[:100]})")
            break
        new = _lines(data.get("text"))
        if new and not hedging.found(new):
            return new
        user += "\nВ ответе всё ещё слова-оговорки: " + ", ".join(hedging.found(new) or bad) + ". Убери их полностью."
    cut = [hedging.strip(x) for x in lines]
    return [x for x in cut if x] or lines


def _same_line(a: str, b: str) -> bool:
    norm = lambda x: " ".join(re.sub(r"[^\w ]+", " ", x.upper().replace("Ё", "Е")).split())
    return bool(norm(a)) and norm(a) == norm(b)


def _keep_years(text: list[str], original: list[str], wish: str) -> list[str]:
    """Годы на плашке не меняют ради отличия от образца. Явное пожелание автора важнее."""
    year = re.compile(r"(?<!\d)(?:1[5-9]|20)\d{2}(?!\d)")
    before = year.findall(" ".join(original))
    after = year.findall(" ".join(text))
    if not before or before == after or year.search(wish):
        return text
    if len(before) == len(after):
        dates = iter(before)
        return [year.sub(lambda m: next(dates), line) for line in text]
    # Если исчезла целая плашка с датами, возвращаем её отдельно от переведённого текста.
    dates = [line for line in original if year.search(line) and not re.search(r"[^\d\W]", line)]
    if not after and len(year.findall(" ".join(dates))) == len(before):
        return [*text, *dates]
    return text


def copied_lines(text: list[str], original: list[str]) -> list[str]:
    """Строки надписи, оставшиеся дословно как на образце (заголовки — от двух слов; ярлыки «СРОЧНО» не в счёт)."""
    return [t for t in text if len(t.split()) >= 2 and any(_same_line(t, o) for o in original)]


def fresh_text(llm, text: list[str], original: list[str], language: str, *, wish: str = "") -> list[str]:
    """Надпись не может остаться слово в слово как у образца (правило пользователя 10.12.2026: «Прижали к стенке /
    Бунт на Первом» перенесли дословно). Совпавшие строки нейросеть переписывает другими словами с тем же смыслом
    и градусом; строка только из имён может остаться (имена — в другом порядке). Не вышло — надпись как была."""
    same = copied_lines(text, original) or copied_phrases(text, original)
    if not same:
        return text
    # Одобренная замена целого оборота. Встречается и ошибка чтения «держал» вместо «дёргал».
    if language == "ru" and not wish.strip() and any(
            _same_line(" ".join(original), phrase) for phrase in ("Кто дёргал за нити?", "Кто держал за нити?")):
        return ["КТО БЫЛ", "КУКЛОВОДОМ?"]
    log(f"Обложка: надпись совпадает с образцом дословно ({' / '.join(same)}) — переписываю")
    user = ("Надписи нашей обложки (JSON): " + json.dumps(text, ensure_ascii=False)
            + "\nНадписи образца (JSON): " + json.dumps(original, ensure_ascii=False)
            + "\nСтроки, совпавшие с образцом дословно: " + json.dumps(same, ensure_ascii=False)
            + f"\nПерепиши КАЖДУЮ совпавшую строку другими словами, язык: {lang_label(language)}: тот же смысл, та же "
            "провокация и резкость (синоним, другой жёсткий глагол, перестановка: «ДОПРОС УТЁК» → «ДОПРОС СЛИЛИ», "
            "«АРХИВ ОБНАРОДОВАН» → «АРХИВ В СЕТИ», «ПРИЖАЛИ К СТЕНКЕ» → «ЗАГНАЛИ В УГОЛ»), не длиннее, тот же "
            "регистр. Мат остаётся матом. Строки — переносы одной фразы: вся фраза через строки должна звучать естественно для "
            "носителя языка, без повторов слов. Строка, где только имена людей, может остаться, но поставь имена в другом "
            "порядке (её перечисли в names_only). Если совпала часть устойчивого выражения, замени весь оборот, включая соседнюю строку: "
            "«КТО ДЁРГАЛ / ЗА НИТИ?» → «КТО БЫЛ / КУКЛОВОДОМ?». Остальные фразы не меняй. Число строк то же. Ответ — только JSON: "
            '{"text": ["строка 1", …], "names_only": ["строка из одних имён", …]}' + wish_note(wish))
    for _ in range(2):
        try:
            data = _ask_text(llm, "cover_fresh_text", "Ты редактор надписей на YouTube-обложках." + NO_HEDGE_RU, user)
        except Exception as exc:
            log(f"Обложка: переписать надпись не вышло ({str(exc)[:100]})")
            return text
        new = _lines(data.get("text"))
        names = _lines(data.get("names_only"))
        left = [t for t in copied_lines(new, original) if not any(_same_line(t, x) for x in names)]
        if copied_phrases(new, original) and not all(any(_same_line(t, x) for x in names) for t in new):
            left = new
        if new and not left and not hedging.found(new):
            log(f"Обложка: новая надпись — {' / '.join(new)}")
            return new
        user += "\nВ ответе всё ещё дословно как у образца: " + ", ".join(left or same) + ". Перепиши их."
    return text


_STRONG = """Ты — редактор надписей на YouTube-обложках. Язык: {язык}. Сравни НАШИ надписи с надписями ОБРАЗЦА.

1. Найди КРЮЧОК образца — самое сильное утверждение, ради которого кликают: обычно это первая, самая крупная фраза
   («ЗА ЭТО ЕЁ НЕНАВИДЕЛА ВСЯ МОСКВА!»). Остальное — дополнение («КАКУЮ ПОСТЫДНУЮ ПРАВДУ АКТРИСА СКРЫВАЛА 20 ЛЕТ?»).
2. Наша надпись НЕ СЛАБЕЕ, только если верно всё:
   - тот же смысл, без подмены фактов, смягчения провокации или цензуры мата, даже при переводе;
   - все строки вместе звучат естественно на языке зрителя, без кальки и перестановок ради рифмы;
   - НАЧИНАЕТСЯ с того же крючка другими словами («ВСЯ СТОЛИЦА ЕЁ ПРЕЗИРАЛА!»), а не с дополнения;
   - сохранила того, кто действует, масштаб и чувство крючка (вся Москва, ненависть), конфликт, угрозу, срочность;
   - сохранила интригу дополнения, если на образце она есть;
   - незнакомый зритель захочет кликнуть не меньше, чем на образец.
   Пересказ одного дополнения («АКТРИСА ТАИЛА ПОЗОРНУЮ ПРАВДУ»), подпись к фото, нейтральная или расплывчатая фраза — слабее.
3. Слабее — перепиши: сначала крючок, потом дополнение. Тот же смысл и накал, другие слова: ни одна строка из двух и
   больше слов не совпадает с образцом дословно (строка из одних имён может остаться). Строк столько же, сколько на
   образце, длина примерно та же, регистр тот же. Строки — это переносы: фразы целиком звучат живо и естественно для
   носителя языка, без повторов слов. Мат образца остаётся матом. Обвинений, которых нет на образце, не добавляй.
Не слабее — верни наши надписи как есть.
Ответ — только JSON: {"hook": "крючок образца", "ours_first": "с чего начинается наша", "weaker": true/false,
"why": "коротко", "text": ["строка 1", …]}"""

STRONG_TRIES = 4


def _lost_hook(text: list[str], original: list[str]) -> bool:
    """Общая подпись вместо острого события. Переспросить один раз, не трогая обычные портреты."""
    first = " ".join(original).lower()[:80]
    if not re.search(r"\b(вышвырнул|выгнал|изгнал|ненавидел|предал|унизил|трахал)\w*|\bв попу\b", first):
        return False
    start = " ".join(" ".join(text).lower().replace("ё", "е").split())
    return bool(re.match(r"^(тайны (эстрады|звезд|шоу-бизнеса)|\w+ и (ее|его) судьба)\b", start))


def strong_text(llm, text: list[str], original: list[str], language: str, *, wish: str = "") -> list[str]:
    """Надпись не слабее образца и начинается с его крючка (10.12.2026: «СДАЛА КИРКОРОВА» → «ГОЛОСА ЭПОХИ»;
    26.12.2026: вместо «ЗА ЭТО ЕЁ НЕНАВИДЕЛА ВСЯ МОСКВА!» — «АКТРИСА ТАИЛА ПОЗОРНУЮ ПРАВДУ»). Переписанное
    сверяется с образцом заново, пока не признано равным по силе. Не вышло — последний вариант без явных ошибок."""
    if not text or not original:
        return text
    system = _STRONG.replace("{язык}", lang_label(language)) + NO_HEDGE_RU + PROFANITY_RU + wish_note(wish)
    current, remark = text, ""
    checked_hook = False
    for _ in range(STRONG_TRIES):
        user = ("Надписи образца (JSON): " + json.dumps(original, ensure_ascii=False)
                + "\nНадписи нашей обложки (JSON): " + json.dumps(current, ensure_ascii=False) + remark)
        try:
            data = _ask_text(llm, "cover_strength", system, user)
        except Exception as exc:
            log(f"Обложка: сверить градус надписи с образцом не вышло ({str(exc)[:100]})")
            return current
        if not data.get("weaker"):
            if not checked_hook and _lost_hook(current, original):
                checked_hook = True
                remark = "\nВместо конкретного крючка осталась общая тема. Верни действие и накал первой фразы."
                continue
            return current
        new = _lines(data.get("text"))
        problems = []
        if not new:
            problems.append("пустой ответ")
        if hedging.found(new):
            problems.append("слова-оговорки: " + ", ".join(hedging.found(new)))
        if copied_lines(new, original):
            problems.append("дословно как у образца: " + ", ".join(copied_lines(new, original)))
        if new and new == current:
            problems.append("слабая надпись осталась без изменений")
        if problems:
            remark = (f"\nТвой прошлый ответ {json.dumps(new, ensure_ascii=False)} не годится (" + "; ".join(problems)
                      + "). Перепиши.")
            continue
        why = " ".join(str(data.get("why") or "").split())[:120]
        log(f"Обложка: надпись слабее образца ({why or 'смягчена'}) — стала: {' / '.join(new)}")
        current, remark = new, ""
    return current


def polish_text(llm, text: list[str], original: list[str], language: str, *, wish: str = "") -> list[str]:
    """Сила и живая речь вместе: редактор речи мог снова ослабить надпись — тогда сверяем с образцом ещё раз."""
    for _ in range(2):
        strong = strong_text(llm, text, original, language, wish=wish)
        text = natural_text(llm, strong, original, language, wish=wish)
        if text == strong or not original:
            return text
    # Последнее слово за сверкой с образцом, если редактор речи снова переписал фразу.
    return strong_text(llm, text, original, language, wish=wish)


def repeated_words(text: list[str], original: list[str]) -> list[str]:
    """Слова, повторённые в надписи без нужды (22.12.2026: «ГОДАМИ МОЛЧАЛА / СКРЫВАЛА ГОДАМИ», «СЕКРЕТ / СЕКРЕТ»).
    Работает для любого языка с пробелами; повтор, который есть и на образце, — приём, его не трогаем."""
    def counts(lines: list[str]) -> dict[str, int]:
        out: dict[str, int] = {}
        for w in re.findall(r"[^\W\d_]{4,}", " ".join(lines).upper().replace("Ё", "Е")):
            out[w] = out.get(w, 0) + 1
        return out

    allowed = max(counts(original).values(), default=1)
    return [w for w, n in counts(text).items() if n > max(1, allowed)]


def copied_phrases(text: list[str], original: list[str]) -> list[str]:
    """Надпись целиком (через переносы строк) осталась как у образца. Одна общая строка внутри другой фразы — не
    копия: из-за запрета на неё фразу и коверкали."""
    norm = lambda lines: " ".join(re.findall(r"\w+", " ".join(lines).upper().replace("Ё", "Е")))
    new, old = norm(text), norm(original)
    if len(new.split()) < 2:
        return []
    # При разборе «КТО ДЁРГАЛ ЗА НИТИ?» прочитали как «КТО ДЕРЖАЛ ЗА НИТИ?».
    misread = (len(new) == len(old) and len(new) >= 12 and len(new.split()) >= 3
               and sum(a != b for a, b in zip(new, old)) == 1)
    return [" ".join(text)] if new == old or misread else []


_NATURAL = """Ты — носитель языка и опытный редактор заголовков. Язык надписей: {язык}. Перед тобой надписи YouTube-обложки.

Строки — это только ПЕРЕНОСЫ на картинке: одна фраза часто идёт через две-три строки. Поэтому:
1. Сначала собери строки в фразы — так, как их прочтёт зритель («ПОЗОРНЫЙ СЕКРЕТ / ПЕРВОЙ ЗВЕЗДЫ / СССР» — это одна
   фраза «Позорный секрет первой звезды СССР», и она хорошая; отдельная строка «ПЕРВОЙ ЗВЕЗДЫ» — не ошибка).
2. Каждую фразу прочти вслух целиком и ответь: сказал бы так образованный носитель этого языка, написал бы так
   редактор местного таблоида? Сомневаешься — значит, не годится.

НЕ годится:
- неестественный порядок слов, чужое управление, калька, «перевод с иностранного» («ЭТО СКРЫВАЛА ГОДАМИ» вместо
  «ГОДАМИ СКРЫВАЛА ЭТО»);
- повтор слова или мысли без нужды («ОНА ГОДАМИ МОЛЧАЛА / ЭТО СКРЫВАЛА ГОДАМИ», «ПОЗОРНЫЙ СЕКРЕТ / СЕКРЕТ ПЕРВОЙ
  ЗВЕЗДЫ»);
- фраза оборвана или без нужного слова («ПЯТЬ МИНУТ ТОМУ» вместо «ПЯТЬ МИНУТ НАЗАД»), слова не согласованы;
- сочетания, которых в языке нет, бессмыслица, непонятно, кто что сделал;
- соседние фразы не складываются по смыслу в одну обложку.
Годится: рубленый заголовок без глагола, ярлык («СРОЧНО»), имя, разговорная резкость, мат — если так говорят.
Примеры здесь русские, но в любом языке правило одно: судить по нормам ЯЗЫКА НАДПИСЕЙ, а не по русским.

ФАКТЫ НЕ ТРОГАЙ: кто, что и с кем сделал, пол, число, имена, цифры, сроки — ровно как в наших надписях. Имя на обложке —
часто отдельная подпись к фото, а действие относится к ДРУГОМУ герою: «ЯКОВЛЕВА ЕЛЕНА / РВАНУЛ СРЕДИ НОЧИ» — сбежал её
сын, это не ошибка согласования, «СБЕЖАЛА» было бы ложью. Имя в порядке «фамилия имя» — тоже норма, не меняй его.

Если хоть одна фраза не годится — перепиши надписи так, как их с нуля написал бы носитель: думай фразами, а не
подбирай синоним к каждому слову, и только потом разложи по строкам. Смысл, конфликт и накал — как у образца, но
вся надпись не должна повторять образец дословно (отдельные обычные слова совпадать могут: естественная речь важнее
непохожести). Число строк ровно то же, каждая примерно той же длины, что была; переносить слова между строками можно;
не разрывай строкой предлог и его слово. Регистр и знаки — как были. Утвердительно. Годные фразы оставь как есть.

Ответ — только JSON: {"phrases": [{"phrase": "фраза целиком", "ok": true/false, "why": "что не так, коротко"}, …],
"text": ["строка 1", …]}"""

NATURAL_TRIES = 4


def natural_text(llm, text: list[str], original: list[str], language: str, *, wish: str = "") -> list[str]:
    """Надпись звучит как живая речь носителя — на любом языке (правило пользователя 22.12.2026: «как будто
    переводил человек, который языка не понимает»). Нейросеть читает фразы ЦЕЛИКОМ, через переносы строк (построчная
    проверка 21.12 сама дописала второе «СЕКРЕТ»), и переписывает негодные. Исправленное читается заново, пока все
    фразы не признаны годными. Не вышло — последний вариант без явных ошибок, иначе надпись как была."""
    if not text:
        return text
    system = _NATURAL.replace("{язык}", lang_label(language)) + NO_HEDGE_RU + PROFANITY_RU + wish_note(wish)
    current, spare, remark = text, text, ""
    for _ in range(NATURAL_TRIES):
        repeats = repeated_words(current, original)
        user = ("Надписи образца (JSON): " + json.dumps(original, ensure_ascii=False) + "\n" if original else "")
        user += f"Надписи нашей обложки, строк {len(current)} (JSON): " + json.dumps(current, ensure_ascii=False)
        if repeats:
            user += "\nСлова повторяются, а на образце такого повтора нет — перепиши без него: " + ", ".join(repeats)
        try:
            data = _ask_text(llm, "cover_natural", system, user + remark)
        except Exception as exc:
            log(f"Обложка: проверить, естественно ли звучит надпись, не вышло ({str(exc)[:100]})")
            return spare
        bad = [x for x in data.get("phrases") or [] if isinstance(x, dict) and x.get("ok") is False]
        if not bad and not repeats:
            return current
        new = _lines(data.get("text"))
        problems = []
        if len(new) != len(text):
            problems.append(f"строк {len(new)}, а нужно {len(text)}")
        if hedging.found(new):
            problems.append("слова-оговорки: " + ", ".join(hedging.found(new)))
        if repeated_words(new, original):
            problems.append("повторяются слова: " + ", ".join(repeated_words(new, original)))
        if copied_phrases(new, original):
            problems.append("вся надпись дословно как у образца")
        if new == current:
            problems.append("негодная фраза осталась без изменений")
        if problems:
            remark = (f"\nТвой прошлый ответ {json.dumps(new, ensure_ascii=False)} не годится ("
                      + "; ".join(problems) + "). Перепиши иначе.")
            continue
        why = "; ".join(f"«{x.get('phrase')}» — {x.get('why')}" for x in bad)[:300] or "повтор: " + ", ".join(repeats)
        log(f"Обложка: надпись звучит неестественно ({why}) — стала: {' / '.join(new)}")
        current, spare, remark = new, new, ""
    log(f"Обложка: редактор так и не признал надпись естественной — беру: {' / '.join(spare)}")
    return spare


def keep_wish(llm, what: str, lines: list[str], wish: str, language: str) -> list[str]:
    """Последняя сверка с пожеланием автора: после всех переделок старая дата (число, имя) могла вернуться из образца.
    what — «надписи обложки» / «название ролика». Не вышло — текст как был."""
    if not lines or not wish.strip():
        return lines
    system = wish_note(wish, WISH_CHECK).replace("{что}", what).replace("{язык}", lang_label(language))
    current = lines
    for _ in range(2):  # исправленное сверяется ещё раз
        try:
            data = _ask_text(llm, "cover_wish", system, "Текст (JSON): " + json.dumps(current, ensure_ascii=False))
        except Exception as exc:
            log(f"Обложка: сверить {what} с пожеланием не вышло ({str(exc)[:100]})")
            return current
        new = _lines(data.get("text"))
        if data.get("ok") is not False or not new or new == current or len(new) != len(lines) or hedging.found(new):
            return current
        log(f"Обложка: {what} — учтено пожелание ({str(data.get('why') or '')[:120]}): {' / '.join(new)}")
        current = new
    return current


BACKGROUND_DEFAULT = [  # нейросеть не назвала отличия фона — общие, но всё равно видимые
    "change the color of the background lighting and walls (e.g. blue -> purple or warm amber)",
    "move the background scene to the other side of the frame or show it from a clearly different angle",
    "background people: different number (add or remove one), different clothes in other colors, other hairstyles",
    "vehicles, equipment and props: a different model, color or viewpoint than in the reference",
]


def _background(value: Any) -> list[str]:
    got = _lines(value)[:6]
    return got if len(got) >= 3 else got + BACKGROUND_DEFAULT[: 4 - len(got)]


def more_people(llm, ref: bytes, ref_path: Path, people: list[dict], *, title: str = "") -> list[dict]:
    """Обложка про знаменитостей, а крупных лиц на образце больше, чем названо людей: переспросить, кто остальные
    (10.12: Эрнста на «Бунте на Первом» не назвали — генератор нарисовал вместо него случайного мужчину)."""
    try:
        from engine.slides import faces

        big = len(faces.face_boxes(ref_path))
    except Exception as exc:
        log(f"Обложка: лица на образце не посчитать ({exc})")
        return people
    if big <= len(people):
        return people
    named = ", ".join(f"{p['name']} ({p['where']})" for p in people)
    log(f"Обложка: на образце {big} крупных лиц, названо {len(people)} — уточняю, кто остальные")
    user = (f"На этой обложке {big} крупных лиц. Уже названы: {named}." + (f" Название ролика: {title}." if title else "")
            + " Сверь каждый портрет слева направо, учитывай возраст, причёску, очки, усы. Не угадывай по списку "
            "имён: герой текста может отсутствовать на фото. Один герой может быть на нескольких снимках — "
            "не называй его ещё раз. Кто остальные? Если уверен, назови "
            "каждого полным именем, как его ищут в интернете. Если человек правда безымянный — не называй. Ответ — "
            'только JSON: {"people": [{"name": "<полное имя>", "where": "<где он будет на нашей обложке, по-английски>"}]}')
    try:
        data = _ask_image(llm, "cover_people", "Ты узнаёшь известных людей на обложках YouTube.", user, ref)
    except Exception as exc:
        log(f"Обложка: уточнить людей не вышло ({str(exc)[:100]})")
        return people
    added = [p for p in _people(data.get("people")) if p["name"].lower() not in {x["name"].lower() for x in people}]
    if added:
        log("Обложка: ещё известные люди — " + ", ".join(p["name"] for p in added))
    return _people(people + added)


def _face_match(photo: Path, ref_faces: list) -> float:
    from engine.slides import faces

    vecs = faces.face_embeddings(photo)
    return max((float(v @ r) for v in vecs[:1] for r in ref_faces), default=-1.0)


def verify_people(llm, ref: bytes, work: Path, people: list[dict], photos: dict, *, title: str = "",
                  cancel: CancelToken | None = None) -> tuple[list[dict], dict]:
    """Найденное фото должно быть тем же человеком, что на образце: иначе нейросеть ошиблась с именем (10.12:
    Юлию Меньшову назвала «Валерий Меньшов» — генератор нарисовал по его фото чужого мужчину). Ошибочные имена —
    переспросить один раз; не вышло — фото не берём, генератор держится лица с образца."""
    from engine.publish import cover_people
    from engine.slides.faces import HERO_MATCH, face_embeddings

    try:
        ref_faces = face_embeddings(work / "образец.jpg")
    except Exception as exc:
        log(f"Обложка: лица образца не прочитались ({exc}) — имена не сверяю")
        return people, photos
    if not ref_faces:
        return people, photos

    def wrong_of(pp, ph):
        return [p["name"] for p in pp if ph.get(p["name"]) and _face_match(ph[p["name"]], ref_faces) < HERO_MATCH]

    wrong = wrong_of(people, photos)
    if not wrong:
        return people, photos
    log(f"Обложка: фото не совпадает ни с одним лицом образца — имя, видимо, ошибочное: {', '.join(wrong)}")
    right = [p for p in people if p["name"] not in wrong]
    user = (f"На обложке {len(ref_faces)} крупных лиц. Названы верно: "
            + (", ".join(f"{p['name']} ({p['where']})" for p in right) or "никто")
            + f". ОШИБОЧНО названы (настоящие фото этих людей не похожи ни на одно лицо обложки): {', '.join(wrong)}."
            + (f" Название ролика: {title}." if title else "")
            + " Посмотри внимательно и назови заново тех, кто назван ошибочно, и всех неназванных известных людей "
            "(полное имя, как ищут в интернете; помни о поле человека). Безымянных не называй. Ответ — только JSON: "
            '{"people": [{"name": "<полное имя>", "where": "<где он будет на нашей обложке, по-английски>"}]}')
    try:
        data = _ask_image(llm, "cover_people", "Ты узнаёшь известных людей на обложках YouTube.", user, ref)
        fresh = [p for p in _people(data.get("people"))
                 if p["name"].lower() not in {x["name"].lower() for x in right + [{"name": w} for w in wrong]}]
    except Exception as exc:
        log(f"Обложка: переспросить имена не вышло ({str(exc)[:100]})")
        fresh = []
    new_photos = dict(photos)
    if fresh:
        log("Обложка: имена после проверки — " + ", ".join(p["name"] for p in fresh))
        try:
            new_photos.update(cover_people.find_photos([p["name"] for p in fresh], ref, work, cancel=cancel))
        except CancelledError:
            raise
        except Exception as exc:
            log(f"Обложка: поиск фото людей не удался ({exc})")
    still = set(wrong_of(fresh, new_photos))
    for name in wrong:  # ошибочное имя без замены — фото не берём: лицо с образца лучше чужого человека
        new_photos[name] = None
    for name in still:
        log(f"Обложка: «{name}» тоже не совпал с образцом — лицо берётся с образца")
        new_photos[name] = None
    return _people(right + [p for p in fresh if p["name"] not in still]), new_photos


def background_block(changes: list[str]) -> str:
    """Обязательные отличия фона для генератора (10.12.2026: фон «Бунта на Первом» скопирован один в один)."""
    return ("BACKGROUND CHANGES — MANDATORY, the background must look visibly different from image 1 while keeping "
            "the same meaning of the scene (do not copy the reference's background, secondary people, vehicles or "
            "equipment as they are):\n" + "\n".join(f"- {c}" for c in changes))


def _apply_text(prompt: str, old: list[str], new: list[str]) -> str:
    """В промпт генератора вместо прежних надписей — новые (по строкам; число строк разное — оговорка в конце)."""
    if old == new:
        return prompt
    if len(old) == len(new):
        # за один проход: строка, вставленная на место прежней, не должна замениться ещё раз
        swap = {a: b for a, b in zip(old, new) if a}
        found = "|".join(re.escape(a) for a in sorted(swap, key=len, reverse=True))
        prompt = re.sub(found, lambda m: swap[m.group()], prompt) if found else prompt
        if not hedging.found(prompt):
            return prompt
    return prompt + ("\n\nOVERRIDE: the only text on the thumbnail, line by line, spelled exactly: "
                     + " / ".join(f'"{x}"' for x in new) + ". No other words.")


def analyze(llm, reference: bytes, language: str, *, prompts: dict | None = None) -> tuple[str, list[str], list[str]]:
    """Образец → (промпт, надписи нашей обложки, надписи образца)."""
    a = analyze_full(llm, reference, language, prompts=prompts)
    return a["prompt"], a["text"], a["original_text"]


def _people(value: Any) -> list[dict[str, str]]:
    """Известные люди с образца: [{"name", "where"}] — без пустых и повторов, не больше MAX_PEOPLE."""
    from engine.publish.cover_people import MAX_PEOPLE

    out: list[dict[str, str]] = []
    for it in value if isinstance(value, list) else []:
        name = " ".join(str((it or {}).get("name") or "").split())[:80] if isinstance(it, dict) else ""
        if name and name.lower() not in {p["name"].lower() for p in out}:
            out.append({"name": name, "where": " ".join(str(it.get("where") or "").split())[:80]})
    return out[:MAX_PEOPLE]


def analyze_full(llm, reference: bytes, language: str, *, prompts: dict | None = None,
                 context: str = "", wish: str = "") -> dict[str, Any]:
    """Образец → {prompt, text, original_text, people}. context — название ролика-оригинала: по нему
    нейросеть узнаёт, кто из известных людей на обложке."""
    user = "Вот обложка-образец. Составь промпт по правилам: перерисуй именно этот образец."
    if context.strip():
        user += ("\n\nПодсказки для сверки лиц. Если уверен, называй его по имени. Имя в тексте само по себе "
                 "не доказывает, что человек есть в кадре. Обложку строй только по образцу:\n" + context.strip()[:1500])
    if wish.strip():
        user += wish_note(wish) + ('\nДобавь в JSON поле "wish_en": коротко по-английски, что по пожеланию меняется В КАДРЕ '
                                   "(предметы, фон, цвета, люди), без текста надписей; ничего — пустая строка.")
    system = _P(prompts, "analyze", язык=lang_label(language))
    try:
        data = _ask_image(llm, "cover_analyze", system, user, reference)
    except CoverError as exc:  # 10.12: ответ оборвался посреди JSON — второй раз обычно приходит целым
        log(f"Обложка: разбор образца пришёл битым ({str(exc)[:80]}) — повторяю")
        data = _ask_image(llm, "cover_analyze", system, user + "\n\nОтвет — строго валидный JSON, кавычки "
                          "внутри строк экранируй.", reference)
    prompt = str(data.get("prompt") or "").strip()
    if len(prompt) < 80:
        raise CoverError("нейросеть не написала промпт для обложки")
    style = " ".join(str(data.get("style") or "").split())[:200]
    if style:  # стиль образца — первой строкой: генератор держится его, что бы ни было ниже
        log(f"Обложка: стиль образца — {style}")
        prompt = f"VISUAL STYLE (match the reference exactly, overrides other style words): {style}.\n{prompt}"
    if hedging.fiction(prompt):  # 10.12: «Present the escort sequence explicitly as fiction…» — смысл превью ломается
        log("Обложка: в промпте сцену велено подать как вымысел — убираю эти предложения")
        prompt = hedging.drop_fiction(prompt)
    text = _lines(data.get("text"))
    original = _lines(data.get("original_text"))
    clean = fresh_text(llm, clean_hedging(llm, text, language, original=original), original, language, wish=wish)
    clean = polish_text(llm, clean, original, language, wish=wish)
    requested = keep_wish(llm, "надписи обложки", clean, wish, language)
    if requested != clean:
        clean = polish_text(llm, requested, original, language, wish=wish)
    prompt = _apply_text(prompt, text, clean)
    people = [{**p, "where": hedging.drop_fiction(p["where"])} for p in _people(data.get("people"))]
    background = [b for b in _background(data.get("background_changes")) if not hedging.fiction(b)]
    return {"prompt": prompt, "text": clean, "original_text": original,
            "people": people, "portraits": data.get("portraits") if isinstance(data.get("portraits"), bool) else None,
            "background": _background(background),
            "wish_en": " ".join(str(data.get("wish_en") or "").split())[:600] if wish.strip() else ""}


def people_block(people: list[dict], photos: dict[str, Path | None], *, header: str = "",
                 with_ref: bool = True) -> tuple[str, list[Path]]:
    """Известные люди → (абзац для генератора, их фото по порядку). Картинка 1 — образец, дальше — фото людей
    (with_ref=False — образец не прикладывается, фото людей идут с первой)."""
    from engine.publish.cover_prompts import REAL_PEOPLE_EN

    if not people:
        return "", []
    lines, files = [], []
    for p in people:
        where = f" ({p['where']})" if p.get("where") else ""
        photo = photos.get(p["name"])
        if photo and len(files) + int(with_ref) >= MAX_REFS:  # лишнее фото сервис не примет (400: «at most 10 items»)
            photo = None
        if photo:
            files.append(photo)
            lines.append(f"- {p['name']}{where}: use the face from attached image {len(files) + int(with_ref)}")
        else:
            lines.append(f"- {p['name']}{where}: keep this same person from the reference, in a fresh shot with the original gaze")
    return (header or REAL_PEOPLE_EN) + "\n" + "\n".join(lines), files


def concept(llm, story: str, language: str, *, prompts: dict | None = None, wish: str = "") -> tuple[str, list[str]]:
    """Без образца: обложку придумывает нейросеть по тексту ролика."""
    sample = " ".join(story.split()[:900])
    data = _ask_text(llm, "cover_concept", _P(prompts, "concept", язык=lang_label(language)), f"Текст ролика:\n{sample}" + wish_note(wish))
    prompt = hedging.drop_fiction(str(data.get("prompt") or "").strip())
    if len(prompt) < 60:
        raise CoverError("нейросеть не придумала обложку")
    text = _lines(data.get("text"))
    clean = natural_text(llm, clean_hedging(llm, text, language), [], language, wish=wish)
    clean = keep_wish(llm, "надписи обложки", clean, wish, language)
    return _apply_text(prompt, text, clean), clean


DEFAULT_TITLE_VARIANTS = 3


def rewrite_title(llm, title: str, language: str, *, story: str = "", variants: int = DEFAULT_TITLE_VARIANTS,
                  prompts: dict | None = None, notes: list[str] | None = None, wish: str = "") -> str:
    """Название оригинала → наше: несколько вариантов (та же суть и градус, но другими словами — не больше двух
    слов донора подряд; кликбейт, SEO), нейросеть выбирает лучший. notes — сюда строки для итогов."""
    # только название донора: текст рерайта перетягивает тему на детали («мотоциклы»), а формула донора
    # уже сработала — её и обыгрываем (наш ролик — переписанный донор, суть та же). Так и тогда, когда факты донора
    # в рерайте заменены настоящими: решение пользователя 24.12.2026 — обложка и название всегда из оригинала
    user = f"Название ролика-донора (оно уже сработало — переделываем его): {title}"
    if count := _list_count(title):
        user += f"\nПодборка: сохрани {count} героев. Поставь число {count} в первые 40 символов."
    for _ in range(2):  # пустой ответ — спрашиваем ещё раз, иначе название донора вышло бы дословно
        if out := _make_title(llm, "title", user, language, variants=variants, original=title, story="",
                              prompts=prompts, notes=notes, wish=wish):
            return out
    log("Название: дважды нет подходящих вариантов — остаётся название донора")
    fallback = _clean_title(title)
    if not fallback:
        raise CoverError("не удалось получить название с парными кавычками")
    return fallback


def title_from_story(llm, story: str, language: str, *, variants: int = DEFAULT_TITLE_VARIANTS,
                     prompts: dict | None = None, notes: list[str] | None = None, wish: str = "") -> str:
    out = _make_title(llm, "title_story", "Текст ролика:\n" + " ".join(story.split()[:900]), language,
                      variants=variants, original="", story=story, prompts=prompts, notes=notes, wish=wish)
    if not out:
        raise CoverError("нейросеть не придумала название")
    return out


def _make_title(llm, role: str, user: str, language: str, *, variants: int, original: str, story: str,
                prompts: dict | None, notes: list[str] | None, wish: str = "") -> str:
    n = max(1, min(8, int(variants or 1)))
    user += wish_note(wish)
    data = _ask_text(llm, "cover_title", _P(prompts, role, язык=lang_label(language), вариантов=str(n)), user)
    found = _title_variants(data)
    if not found:
        return ""
    found = _no_hedge_titles(llm, found, role, user, language, n, prompts)
    count = _list_count(original)
    if count:
        found = [v for v in found if _early_count(v[0], count)]
        if not found:
            log(f"Название: потеряна подборка из {count} — прошу сохранить число в начале")
            return ""
    found = _fresh_titles(llm, found, role, user, language, n, prompts, original)
    if original and len(found) > 1:
        found = _hook_first(found, original)
    best, why = 0, ""
    if len(found) > 1:
        best, why = _pick_title(llm, found, original=original, story=story, language=language, prompts=prompts,
                                wish=wish)
    title, keys = found[best]
    edited = _clean_title((keep_wish(llm, "название ролика", [title], wish, language) or [title])[0])
    if edited and (not count or _early_count(edited, count)):
        title = edited
    log(f"Название: «{title}» ({len(title)} симв.)" + (f", ключевые слова: {', '.join(keys)}" if keys else "")
        + (f" — лучший из {len(found)}: {why}" if len(found) > 1 else ""))
    if notes is not None and len(found) > 1:
        notes.append(f"Название — лучшее из {len(found)}" + (f" ({why})" if why else "") + ". Другие варианты: "
                     + " | ".join(t for k, (t, _) in enumerate(found) if k != best))
    return title


TITLE_MAX_RUN = 2  # больше стольких слов донора подряд (имена не в счёт) — копия, а не переделка


def _title_words(title: str) -> list[tuple[str, bool]]:
    """Слова названия → [(слово в нижнем регистре, это имя?)]. Имя — с заглавной не в начале фразы
    (в названии КАПСЛОКОМ имён не различить — тогда все слова обычные)."""
    out: list[tuple[str, bool]] = []
    start = True
    for m in re.finditer(r"\w+|[.!?:;—–-]", title):
        w = m.group()
        if not w[0].isalnum():
            start = start or w in ".!?:;—–-"
            continue
        name = not start and w[0].isupper() and not (w.isupper() and len(w) > 1)
        out.append((w.lower().replace("ё", "е"), name))
        start = False
    return out


def copied_run(title: str, donor: str) -> str:
    """Самый длинный кусок донора, перенесённый в название подряд, — считая только не-имена. → этот кусок
    (если в нём больше TITLE_MAX_RUN обычных слов), иначе пустая строка."""
    a, b = _title_words(donor), _title_words(title)
    best, piece = 0, ""
    for i in range(len(a)):
        for j in range(len(b)):
            k = n = 0
            while i + k < len(a) and j + k < len(b) and a[i + k][0] == b[j + k][0]:
                n += 0 if a[i + k][1] else 1
                k += 1
            # «Бордель на эстраде» — два смысловых слова. Только в начале и с другим продолжением.
            if (i == j == 0 and k == 3 and min(len(a), len(b)) > k
                    and a[1][0] in ("на", "в", "из", "за", "для")):
                continue
            if n > best:
                best, piece = n, " ".join(w for w, _ in a[i:i + k])
    return piece if best > TITLE_MAX_RUN else ""


def _hook_first(found: list[tuple[str, list[str]]], original: str) -> list[tuple[str, list[str]]]:
    """Не уводить сильное первое слово в хвост. Синонимы и другой заход оставляем на выбор редактору."""
    hook = re.match(r"\W*(трагеди|бордел|скандал|похот|измен(?=[аыуеой]\b)|предательств|гибел|разврат)",
                    original.lower())
    if not hook:
        return found
    word = re.compile(r"\b" + hook[1])

    def buried(title: str) -> bool:
        match = word.search(title.lower())
        return bool(match and len(re.findall(r"\w+", title[:match.start()])) >= 3)

    return [v for v in found if not buried(v[0])] or found


def _fresh_titles(llm, found: list[tuple[str, list[str]]], role: str, user: str, language: str, n: int,
                  prompts: dict | None, original: str) -> list[tuple[str, list[str]]]:
    """Варианты названия — не копия донора: с куском донора подряд отбрасываются; все такие — один повторный
    запрос с этими кусками; снова все — лучше уж наименее похожий (правило пользователя 10.12.2026)."""
    if not original:
        return found
    good = [v for v in found if not copied_run(v[0], original)]
    if good:
        if len(good) < len(found):
            log(f"Название: {len(found) - len(good)} вариант(а/ов) почти дословно как у донора — отброшено")
        return good
    pieces = sorted({copied_run(t, original) for t, _ in found})
    log(f"Название: все варианты повторяют донора дословно ({' | '.join(pieces)}) — прошу переписать")
    try:
        data = _ask_text(llm, "cover_title", _P(prompts, role, язык=lang_label(language), вариантов=str(n)),
                         user + "\n\nВ прошлых вариантах дословно повторялись куски донора: " + " | ".join(pieces)
                         + ". Перепиши ДРУГИМИ словами и другим построением: не больше двух слов донора подряд "
                           "(имена не в счёт), смысл и градус те же.")
        again = [v for v in _title_variants(data) if not hedging.found(v[0])]
        if count := _list_count(original):
            again = [v for v in again if _early_count(v[0], count)]
        fresh = [v for v in again if not copied_run(v[0], original)]
        if fresh:
            return fresh
        found = again or found
    except Exception as exc:
        log(f"Название: повторный запрос не вышел ({str(exc)[:100]})")
    return sorted(found, key=lambda v: len(copied_run(v[0], original).split()))


def _no_hedge_titles(llm, found: list[tuple[str, list[str]]], role: str, user: str, language: str, n: int,
                     prompts: dict | None) -> list[tuple[str, list[str]]]:
    """Варианты названия без слов-оговорок: плохие отбрасываются; хороших нет — один повторный запрос, потом
    вырезание слов. Правило пользователя: «слухи», «домыслы», «якобы» в названии не бывает никогда."""
    good = [v for v in found if not hedging.found(v[0])]
    if good:
        if len(good) < len(found):
            log(f"Название: {len(found) - len(good)} вариант(а/ов) со словами-оговорками отброшено")
        return good
    bad = sorted({w for t, _ in found for w in hedging.found(t)})
    log(f"Название: во всех вариантах слова-оговорки ({', '.join(bad)}) — прошу переписать")
    try:
        data = _ask_text(llm, "cover_title", _P(prompts, role, язык=lang_label(language), вариантов=str(n)),
                         user + "\n\nВ названии НЕЛЬЗЯ слова: " + ", ".join(bad) + " (и подобные). Без них.")
        again = [v for v in _title_variants(data) if not hedging.found(v[0])]
        if again:
            return again
    except Exception as exc:
        log(f"Название: повторный запрос не вышел ({str(exc)[:100]})")
    cut = [(_clean_title(hedging.strip(t)), k) for t, k in found]
    return [v for v in cut if v[0]] or found


def _title_variants(data: dict) -> list[tuple[str, list[str]]]:
    """Ответ нейросети → [(название, ключевые слова)] без пустых и повторов (понимает и старый ответ {"title"})."""
    raw = data.get("titles")
    items = raw if isinstance(raw, list) else [data]
    out: list[tuple[str, list[str]]] = []
    for it in items:
        t = _clean_title(it.get("title") if isinstance(it, dict) else it)
        keys = [str(k).strip() for k in (it.get("keywords") if isinstance(it, dict) else None) or [] if str(k).strip()][:4]
        if t and all(t.lower() != x.lower() for x, _ in out):
            out.append((t, keys))
    return out


def _pick_title(llm, found: list[tuple[str, list[str]]], *, original: str, story: str, language: str,
                prompts: dict | None, wish: str = "") -> tuple[int, str]:
    """Нейросеть выбирает лучший вариант названия. Не вышло — первый."""
    lines = [f"{k}. {t} ({len(t)} симв.)" for k, (t, _) in enumerate(found, 1)]
    user = (f"Название ролика-донора: {original}\n\n" if original else "") + "Варианты:\n" + "\n".join(lines)
    if story.strip():
        user += "\n\nНачало текста ролика:\n" + " ".join(story.split()[:400])
    user += wish_note(wish, WISH_PICK)
    try:
        data = _ask_text(llm, "cover_title_pick", _P(prompts, "title_pick", язык=lang_label(language)), user)
        best = int(data.get("best")) - 1
    except Exception as exc:
        log(f"Название: выбрать лучший вариант не вышло ({exc}) — беру первый")
        return 0, ""
    return (best if 0 <= best < len(found) else 0), str(data.get("reason") or "")[:200]


def _list_count(title: str) -> str:
    """Число героев подборки. Даты, возраст, суммы и проценты сюда не относятся."""
    match = re.search(r"\b([1-9]\d?)\s+(?:(?:самых|известных|советских|российских|главных)\s+){0,2}"
                      r"(?:(?:теле|кино|супер)?зв[её]зд|кумир|акт[её]р|артист|ведущ|знаменитост|певиц|"
                      r"певц|извращенц|stars?\b|celebrities\b|actors\b)", title, re.I)
    return match[1] if match else ""


def _early_count(title: str, count: str) -> bool:
    match = re.search(rf"(?<![\w.,]){count}(?!\w|[.,]\d|%)", title)
    if not match or match.start() >= 40:
        return False
    lead = title[:match.start()].strip()
    # «Аншлаг» потрясли 8 … и биографическое вступление вытесняют крючок.
    return not re.match(r'^[^\w]*[«"][^»"]+[»"]\s|^[^\w]*[А-ЯЁ][а-яё]+ [А-ЯЁ][а-яё]+\s*[—–:-]', lead)


def _clean_title(value: Any) -> str:
    t = re.sub(r"\s+", " ", str(value or "")).strip()
    # Снимаем только обёртку всей строки. В «Аншлаг» потрясли … обе кавычки нужны.
    for left, right in [('"', '"'), ("«", "»")]:
        if t.startswith(left) and t.endswith(right) and t.count(left) == (2 if left == right else 1):
            t = t[1:-1].strip()
    if len(t) > 100:
        t = t[:101].rsplit(" ", 1)[0].rstrip(" ,:—–-") if " " in t[:101] else t[:100]
    if re.match(r"^[\w-]+»", t) and t.count("»") == t.count("«") + 1:
        t = "«" + t
    if len(t) > 100 or t.count('"') % 2:
        return ""
    depth = 0
    for ch in t:
        depth += (ch == "«") - (ch == "»")
        if depth < 0:
            return ""
    return "" if depth else t


def translate_text(llm, lines: list[str], language: str, *, prompts: dict | None = None) -> list[str]:
    data = _ask_text(llm, "cover_translate", "Ты переводчик рекламных надписей. Отвечай только JSON.",
                     _P(prompts, "translate", язык=lang_label(language), надписи=json.dumps(lines, ensure_ascii=False)))
    out = _lines(data.get("text"))
    if not out:
        raise CoverError("нейросеть не перевела надписи обложки")
    return polish_text(llm, clean_hedging(llm, out, language), lines, language)


# ---------- картинки ----------


def to_jpeg(data: bytes, max_side: int = REF_MAX_SIDE) -> bytes:
    from PIL import Image

    img = Image.open(io.BytesIO(data))
    img = img.convert("RGB")
    img.thumbnail((max_side, max_side))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=90)
    return buf.getvalue()


YT_MAX_BYTES = 2 * 1024 * 1024  # YouTube принимает обложку до 2 МБ


def save_for_youtube(src: Path, dest: Path) -> Path:
    """Обложка для YouTube: JPEG 1920×1080 (16:9, обрезка по центру), не больше 2 МБ."""
    from PIL import Image, ImageOps

    img = ImageOps.fit(Image.open(src).convert("RGB"), (1920, 1080), Image.LANCZOS)
    for quality in (92, 88, 82, 75, 68, 60):
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=quality, optimize=True)
        if buf.tell() <= YT_MAX_BYTES - 50_000:
            break
    dest.write_bytes(buf.getvalue())
    return dest


def _variant_hit(image: Path, language: str, text: list[str]) -> str:
    """После обрезки и сжатия детектор иногда видит лицо, которое пропустил на PNG."""
    if not text:
        return ""
    hit = text_on_face(image, language, text)
    if hit:
        return hit
    with tempfile.TemporaryDirectory() as folder:
        final = save_for_youtube(image, Path(folder) / (image.stem + ".jpg"))
        return text_on_face(final, language, text)


def data_uri(jpeg: bytes) -> str:
    return "data:image/jpeg;base64," + base64.b64encode(jpeg).decode()


def contact_sheet(original: bytes | None, variants: list[Path], photos: Sequence[Path] = ()) -> tuple[bytes, str]:
    """Образец и варианты на одном листе с номерами (нейросеть с «глазами» видит одну картинку за раз).
    photos — настоящие фото героев, которые получил генератор."""
    from PIL import Image, ImageDraw, ImageFont, ImageOps

    tiles: list[tuple[str, Image.Image]] = []
    if original:
        tiles.append(("ОБРАЗЕЦ", Image.open(io.BytesIO(original)).convert("RGB")))
    for n, v in enumerate(variants, 1):
        tiles.append((f"ВАРИАНТ {n}", Image.open(v).convert("RGB")))
    w, h = 800, 450
    for n, p in enumerate(photos, 1):  # фото бывает вертикальным — вписываем с полями, лицо не сплющиваем
        tiles.append((f"НАСТОЯЩЕЕ ФОТО {n}", ImageOps.pad(Image.open(p).convert("RGB"), (w, h), color="white")))
    cols = 2
    rows = (len(tiles) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * w + (cols + 1) * 10, rows * (h + 50) + 10), "white")
    draw = ImageDraw.Draw(sheet)
    try:
        font = ImageFont.truetype("/System/Library/Fonts/Supplemental/Arial Bold.ttf", 34)
    except OSError:
        font = ImageFont.load_default()
    for i, (label, img) in enumerate(tiles):
        x = 10 + (i % cols) * (w + 10)
        y = 10 + (i // cols) * (h + 50)
        draw.text((x, y), label, fill="red" if label == "ОБРАЗЕЦ" else "black", font=font)
        sheet.paste(img.resize((w, h)), (x, y + 42))
    buf = io.BytesIO()
    sheet.save(buf, "JPEG", quality=85)
    layout = ("слева сверху — ОБРАЗЕЦ (оригинал), дальше ВАРИАНТ 1, ВАРИАНТ 2… (номера подписаны над картинками)"
              if original else "ВАРИАНТ 1, ВАРИАНТ 2… (номера подписаны над картинками)")
    if photos:
        layout += "; в конце — НАСТОЯЩЕЕ ФОТО героев"
    return buf.getvalue(), layout


_READ_EXACT = """Ты — корректор надписей на картинке. Ожидаемый текст (эталон), по строкам:
{expected}
Сравни надпись на картинке с эталоном ПО КАЖДОЙ БУКВЕ, по начертанию, как корректор под лупой. Не читай «по
смыслу» и не додумывай: мозг сам исправляет ошибки, а тебе нужно найти именно их. Ошибка — любая буква,
нарисованная не так, как в эталоне: искажённая, лишняя, пропущенная, из другого алфавита (например «Н» нарисована
как «Њ», «И» как «Ӣ», латинская буква внутри русского слова), склеенная, с лишним штрихом или хвостом; слово
написано иначе; лишние слова или символы.
Ответ — только JSON: {{"match": true/false (надпись совпадает с эталоном полностью), "text": ["как нарисовано на
самом деле", …], "defects": "какие буквы и в каком слове не так — или пустая строка"}}"""


def _norm_text(lines: list[str]) -> str:
    import unicodedata

    t = unicodedata.normalize("NFC", " ".join(lines)).upper().replace("Ё", "Е")
    return re.sub(r"[^\w]+", " ", t).strip()


_CYR_OK = set("АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯабвгдеёжзийклмнопрстуфхцчшщъыьэюяІіЇїЄєҐґ")


def _bad_glyphs(text: str) -> bool:
    """Испорченные буквы: в кириллическом слове — буква не из обычного алфавита (сербская «Њ» и т.п.)
    или латиница вперемешку; символы, которых в надписях не бывает."""
    for word in re.findall(r"[^\s]+", text):
        letters = [c for c in word if c.isalpha()]
        cyr = [c for c in letters if "\u0400" <= c <= "\u04ff"]
        if cyr and (any(c not in _CYR_OK for c in cyr) or len(cyr) != len(letters)):
            return True
    return bool(re.search(r"[^\w\s!?.,:;«»\"'()\-–—+%№&$€/]", text))


_RU_ONLY = set("АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯ")


# латинские буквы, неотличимые на вид от русских: «ВCE» и «ВСЕ» на картинке — одно и то же
_LOOKALIKE = str.maketrans("ABCEHKMOPTXY", "АВСЕНКМОРТХУ")


def _extra_mark(got: str, want: str) -> bool:
    """Лишний значок над буквой («ТАЙЛА» вместо «ТАИЛА», «É» вместо «E»): распознавание значки теряет, но не
    выдумывает — это точно нарисовано."""
    import unicodedata

    def split(word: str) -> tuple[str, int]:
        chars = unicodedata.normalize("NFD", word)
        plain = "".join(c for c in chars if not unicodedata.combining(c))
        return plain, len(chars) - len(plain)

    (g, more), (w, less) = split(got), split(want)
    return g == w and more > less


def suspects(read: list, expected: list[str], language: str) -> list[tuple[str, str, object, bool]]:
    """Сверка буквального чтения (macOS Vision, без автокоррекции) с заданной надписью по словам.
    → подозрения: (как прочитано, как должно быть, строка ocr.Line, чужая буква?). Слово прочитано почти как заданное,
    но не так же («СЛУЧАЙНІЕ» вместо «СЛУЧАЙНЫЕ»), или в слове чужая буква. Слова нет вовсе — не считаем
    (распознавание могло не взять шрифт); склеенные соседние слова («МИРАЗИИ») — не ошибка. Большинство
    слов не прочиталось — шрифт ему не по зубам, судить не берёмся. Подозрение — ещё не ошибка:
    распознавание и само путает буквы (теряет «Е» в «ВЬЕТНАМ»), поэтому такое потом смотрит нейросеть.
    А вот буква не из алфавита языка («І», «Њ» в русском слове) — ошибка наверняка: сама её распознавание
    не выдумывает, а нейросеть такую «дочитывает» до правильной."""
    import difflib

    want = _norm_text(expected).split()
    words = [(w, ln) for ln in read for w in _norm_text([ln.text]).split()]
    ru = (language or "").split("-")[0].lower() == "ru"
    if ru:
        words = [(w.translate(_LOOKALIKE) if re.search("[А-Я]", w) else w, ln) for w, ln in words]
    got = [w for w, _ in words]
    if not want or not got:
        return []
    glued = "".join(got)
    found = [w for w in want if w in got or w in glued]
    if len(found) * 2 < len(want):
        return []

    def foreign(g: str) -> bool:
        letters = [c for c in g if c.isalpha()]
        return ru and any("\u0400" <= c <= "\u04ff" for c in letters) and any(c not in _RU_ONLY for c in letters)

    out: list[tuple[str, str, object, bool]] = []
    for w in want:
        if w in got:
            continue
        g, ln = max(words, key=lambda x: difflib.SequenceMatcher(None, w, x[0]).ratio())
        if w in g or difflib.SequenceMatcher(None, w, g).ratio() < 0.7:
            continue
        out.append((g, w, ln, foreign(g) or _extra_mark(g, w)))
    for g, ln in words:  # буквы не из алфавита языка в слове, которого в надписи нет
        if foreign(g) and g not in want and not any(g == o[0] for o in out):
            close = max(want, key=lambda w: difflib.SequenceMatcher(None, w, g).ratio())
            out.append((g, close, ln, True))
    return out


ARBITER_ASKS = 2  # подозрение снимается, только если нейросеть столько раз подряд сказала «верно»
_ARBITER = """Ты — строгий корректор надписей на обложке. На фрагменте картинки должно быть написано слово «{want}».
Программа распознавания текста прочитала там «{read}». Распознавание иногда ошибается само, а генератор картинок
иногда рисует испорченные буквы (другой алфавит, лишний штрих, склеенные или пропущенные буквы) — нужно понять,
кто прав. Рассмотри слово «{want}» на фрагменте буква за буквой, по начертанию, особенно места, где «{want}» и
«{read}» расходятся. Не исправляй увиденное по смыслу: если буква нарисована криво или не той — это ошибка.
Ответ — только JSON: {{"letters": "буквы слова по порядку, как нарисованы", "correct": true/false (слово нарисовано
ровно как «{want}», без искажённых букв), "defect": "какая буква не так — или пустая строка"}}"""


def _arbitrate(llm, image: Path, read: str, want: str, line) -> tuple[bool, str]:
    """Нейросеть смотрит на крупный фрагмент строки: подозрение — настоящая ошибка? → (ошибка?, что не так)."""
    from engine.publish import ocr

    data = _ask_image(llm, "cover_text_arbiter", _ARBITER.format(want=want, read=read),
                      f"Как на самом деле нарисовано слово «{want}»?", ocr.crop(image, line.box))
    if data.get("correct") is True:
        return False, ""
    return True, str(data.get("defect") or f"«{read}» вместо «{want}»").strip()


def check_text(llm, image: Path, expected: list[str], language: str) -> tuple[bool, str]:
    """Надписи на готовом варианте совпадают с заданными буква в буквку? → (да/нет, что прочитано/что не так).
    Нет надписей по плану — проверять нечего. Проверка не удалась (сеть) — считаем годной, но пишем в журнал."""
    if not expected:
        return True, ""
    from engine.publish import ocr

    literal = ocr.read(image, language)
    if literal:  # буквальное чтение есть — проверяем по нему, нейросеть разбирает подозрения
        problems = []
        doubts = suspects(literal, expected, language)
        # мелкий значок (кратка, точки, акцент) видно не на каждом размере — читаем картинку ещё в двух
        # и берём оттуда только лишние значки: их распознавание не выдумывает
        known = {(g, w) for g, w, _, _ in doubts}
        for again in ocr.read_resized(image, language):
            for d in suspects(again, expected, language):
                if _extra_mark(d[0], d[1]) and (d[0], d[1]) not in known:
                    known.add((d[0], d[1]))
                    doubts.append(d)
        for read, want, line, alien in doubts:
            bad, why = True, f"«{read}» вместо «{want}»"
            if not alien:  # пропущенная/лишняя буква — может, ошиблось распознавание: верно — только если
                try:       # нейросеть дважды подряд увидела слово целым
                    for _ in range(ARBITER_ASKS):
                        bad, why = _arbitrate(llm, image, read, want, line)
                        if bad:
                            break
                except Exception as exc:
                    log(f"Обложка: разобрать «{read}» на {image.name} не вышло ({str(exc)[:100]}) — считаю ошибкой")
                    bad, why = True, f"«{read}» вместо «{want}»"
            if bad:
                problems.append(f"{want}: {why}")
            else:
                log(f"Обложка: {image.name} — «{want}» нарисовано верно (распознавание прочитало «{read}»)")
        if problems:
            found = "; ".join(problems)
            log(f"Обложка: {image.name} — ошибка в буквах надписи: {found}")
            return False, found[:200]
        return True, " / ".join(ln.text for ln in literal)[:200]
    try:
        data = _ask_image(llm, "cover_text_check",
                          _READ_EXACT.format(expected="\n".join(f"«{t}»" for t in expected)),
                          "Проверь надпись по буквам.", to_jpeg(image.read_bytes(), 2048))
    except Exception as exc:
        log(f"Обложка: проверить надпись на {image.name} не вышло ({str(exc)[:100]})")
        return True, ""
    read = _lines(data.get("text"))
    defects = str(data.get("defects") or "").strip()
    same = (not read or _norm_text(read) == _norm_text(expected)) and data.get("match") is not False
    bad_glyph = _bad_glyphs(" ".join(read))
    ok = same and not defects and not bad_glyph
    shown = " / ".join(read)
    if not ok:
        log(f"Обложка: {image.name} — надпись с ошибкой: «{shown}»" + (f" ({defects})" if defects else ""))
    return ok, (defects or shown)[:200]


def _our_line(read: str, expected: list[str] | None) -> bool:
    """Распознанная строка — наша надпись (а не татуировка, вывеска, номер машины на картинке)?
    Надписи не знаем — считаем нашей. Наша — если хоть одно её слово (≥3 букв) похоже на слово надписи."""
    if not expected:
        return True
    from difflib import SequenceMatcher

    def words(t: str) -> list[str]:
        return [w for w in re.findall(r"\w+", t.lower().replace("ё", "е")) if len(w) >= 3 and not w.isdigit()]

    ours = {w for line in expected for w in words(line)}
    return any(SequenceMatcher(None, w, o).ratio() >= 0.7 for w in words(read) for o in ours)


def text_on_face(image: Path, language: str = "", expected: list[str] | None = None) -> str:
    """Надпись заходит на крупное лицо? → какая строка («» — нет или проверить нечем). Строки с рамками —
    распознаванием текста, лица — детектором лиц (те же, что для проверки фото героев). expected — наши
    надписи: распознанный «текст» на самом лице (20.12: татуировка «auoile» на лбу) нашей надписью не считается."""
    try:
        from PIL import Image

        from engine.publish import ocr
        from engine.slides import faces

        lines = [ln for ln in ocr.read(image, language) or [] if _our_line(ln.text, expected)]
        if not lines:
            return ""
        boxes = faces.face_boxes(image)
        if not boxes:
            return ""
        with Image.open(image) as im:
            width, height = im.size
    except Exception as exc:  # noqa: BLE001 — проверка вспомогательная, падать из-за неё обложка не должна
        log(f"Обложка: проверить, не на лице ли надпись ({image.name}), не вышло ({str(exc)[:100]})")
        return ""
    for fx, fy, fw, fh in boxes:
        fx, fy, fw, fh = fx / width, fy / height, fw / width, fh / height
        for ln in lines:
            x, y, w, h = ln.box
            across = min(x + w, fx + fw) - max(x, fx)
            down = min(y + h, fy + fh) - max(y, fy)
            if across > FACE_TEXT_MIN * fw and down > FACE_TEXT_MIN * fh:
                # Верхний ярлык может касаться волос: у «ПРЯМО СЕЙЧАС» на Собчак рамки
                # пересеклись на 8–9% сверху. Область глаз и подписи сбоку/снизу проверяем как раньше.
                if y < fy and y + h <= fy + 0.10 * fh:
                    continue
                # В нижних углах рамки за пределами овала лица часто попадает
                # наклонная плашка. Диагональное касание не закрывает ни щёку, ни подбородок.
                dx = max(fx + fw / 2 - x - w, x - fx - fw / 2, 0) / fw
                dy = (y - fy - fh / 2) / fh
                if dy > 0.30 and dx > 0.25 and dx ** 2 + dy ** 2 > 0.45 ** 2:
                    continue
                # Маленькую рамку на стыке букв и волос проверяем во втором масштабе.
                if (1 < len(boxes) <= 4 and fw * fh < 0.006
                        and fw * fh * width * height <= min(w * h for _, _, w, h in boxes) + 1
                        and cover_portraits._small_detection(image, len(boxes) - 1)):
                    continue
                return ln.text
    return ""


def move_text_off_face(cs: "CoverSettings", image: Path, text: list[str], language: str, work: Path, *,
                       cancel: CancelToken | None = None) -> Path | None:
    """Хороший вариант, но надпись наехала на лицо: ОДНА правка этого же варианта — только размер и место
    надписи. → исправленный вариант или None (правка не вышла / надпись всё равно на лице или с ошибкой)."""
    from engine.publish.cover_prompts import TEXT_OFF_FACE_EN

    prompt = TEXT_OFF_FACE_EN.format(text=" / ".join(f'"{t}"' for t in text))
    ref = url_of(image) or data_uri(to_jpeg(image.read_bytes(), 2048))
    try:
        got = generate(replace(cs, variants=1), prompt, [ref], work, "вариант_надпись", 1, cancel=cancel,
                       edit_only=True)
    except CoverError as exc:
        log(f"Обложка: убрать надпись с лица не вышло ({str(exc)[:120]})")
        return None
    for v in got:
        hit = _variant_hit(v, language, text)
        good, why = check_text(cs.llm, v, text, language)
        if not hit and good:
            log(f"Обложка: {v.name} — надпись убрана с лица")
            return v
        log(f"Обложка: {v.name} — после правки " + (f"«{hit}» всё ещё на лице" if hit else f"ошибка в надписи: {why}"))
    return None


def pick_best(llm, original: bytes | None, variants: list[Path], text: list[str], language: str, *,
              prompts: dict | None = None, calm: bool = False, wish: str = "", stars: bool = False,
              photos: Sequence[Path] = ()) -> tuple[int, bool, str]:
    """→ (индекс лучшего, годится ли, почему). Нейросеть без «глаз» / недоступна — первый, «годится».
    stars — на обложке известные люди: сначала узнаваемость, потом кликбейтность; photos — их настоящие фото."""
    from engine.publish.cover_prompts import CALM_PICK, STARS_PICK

    if len(variants) == 1:
        return 0, True, "один вариант"
    sheet, layout = contact_sheet(original, variants, photos)
    try:
        data = _ask_image(llm, "cover_pick", _P(prompts, "pick", лист=layout, язык=lang_label(language),
                                                    надписи=" / ".join(text) or "—")
                          + (STARS_PICK if stars else "") + (CALM_PICK if calm else "") + wish_note(wish, WISH_PICK),
                          "Выбери лучший вариант.", sheet)
    except Exception as exc:
        log(f"Обложка: выбрать лучший не вышло ({exc}) — беру вариант 1")
        return 0, True, "выбор не удался — первый вариант"
    try:
        best = int(data.get("best")) - 1
    except (TypeError, ValueError):
        best = 0
    best = best if 0 <= best < len(variants) else 0
    return best, bool(data.get("acceptable", True)), str(data.get("reason") or "")[:300]


def drop_unsafe(llm, variants: list[Path], notes: list[str], *, age_face: list | None = None) -> list[Path]:
    """Убрать варианты, которые нельзя ставить на ролик (люди похожи на несовершеннолетних в откровенном виде,
    нагота). Проверка недоступна — варианты остаются (правило уже в промпте генератора), в итогах пометка."""
    if not variants:
        return variants
    from engine.publish.cover_prompts import SAFETY_CHECK

    sheet, _layout = contact_sheet(None, variants)
    try:
        data = _ask_image(llm, "cover_safety", SAFETY_CHECK, "Проверь все варианты.", sheet)
        banned = {int(x) - 1 for x in data.get("banned") or []}
    except Exception as exc:  # noqa: BLE001
        log(f"Обложка: проверить варианты на недопустимое не вышло ({str(exc)[:100]})")
        notes.append("варианты не проверены на недопустимое (нейросеть не ответила) — взгляни на обложку сам")
        return variants
    keep = [v for k, v in enumerate(variants) if k not in banned]
    point = data.get("age_face")
    if (not keep and age_face is not None and isinstance(point, list) and len(point) == 2
            and all(type(n) in (float, int) and 0 <= n <= 100 for n in point)):
        age_face.extend(point)
    if len(keep) < len(variants):
        why = str(data.get("reason") or "")[:160]
        log(f"Обложка: забракованы как недопустимые {len(variants) - len(keep)} из {len(variants)} ({why})")
        notes.append(f"забракованы как недопустимые: {len(variants) - len(keep)} вариант(а/ов) ({why})")
    return keep


# ---------- генератор ----------


def model_label(model_id: str) -> str:
    """Понятное имя модели для подписей и папок: «Nano Banana Pro 2K». Нет в прайсе — сам id."""
    from engine.slides import ai_gen

    try:
        e = ai_gen.entry(model_id, offline=True)  # подпись в списке задач — без похода в сеть
    except Exception:
        e = None
    return str((e or {}).get("display_name") or model_id or "")


def _model(model_id: str) -> tuple[str, str]:
    """Модель из прайса → (имя в API, разрешение)."""
    from engine.slides import ai_gen

    e = ai_gen.entry(model_id)
    if e is None or e.get("media_type") != "image":
        raise CoverError(f"нет такой модели картинок: {model_id} — выбери в настройках обложек")
    return str(e["api_name"]), ai_gen.resolution_of(e)


# длина промпта у моделей генератора (документация RoyalTechno): Nano Banana и GPT Image — 32000,
# Seedream — 1600, Grok — 2500, остальные — 4000. Из ошибки «accepts at most N» узнаём точнее.
_PROMPT_CAPS = (("nano-banana", 32000), ("gpt-image", 32000), ("seedream", 1600), ("grok", 2500))
_PROMPT_CAPS_SEEN: dict[str, int] = {}

_SHORTEN = """Сократи промпт для генератора изображений до {limit} символов или меньше (сейчас {length}).
Сохрани: все надписи в кавычках — ДОСЛОВНО, с разбивкой на строки (мат и грубые слова тоже — без смягчения);
композицию, героев и их привлекательность, одежду, эмоции, обстановку, цвета и стиль; раздел REAL PEOPLE
целиком (имена известных людей и номера их фото); обязательные правила (другие лица у безымянных людей,
взрослые, без наготы, без логотипов и плашек, 16:9). Убери повторы и второстепенное. Язык промпта не меняй.
Ответ — только сокращённый промпт, без пояснений."""


def prompt_cap(model_id: str) -> int:
    if model_id in _PROMPT_CAPS_SEEN:
        return _PROMPT_CAPS_SEEN[model_id]
    try:
        from engine.slides import ai_gen

        cap = int((ai_gen.entry(model_id) or {}).get("prompt_max") or 0)
    except Exception:
        cap = 0
    return cap or next((c for k, c in _PROMPT_CAPS if model_id.startswith(k)), 4000)


def fit_prompt(cs: CoverSettings, prompt: str, work: Path) -> str:
    """Промпт длиннее, чем принимает модель, — нейросеть сжимает его (результат запоминается в папке работы:
    повтор берёт тот же). Не вышло — режем хвост (надписи и главное — в начале промпта)."""
    limit = prompt_cap(cs.model) - 100  # запас: RoyalTechno может дописать к промпту свой стиль ключа
    if len(prompt) <= limit:
        return prompt
    cache = work / f"промпт_до_{limit}.txt"
    sig = hashlib.sha1(prompt.encode()).hexdigest()[:12]
    if cache.is_file():
        head, _, body = cache.read_text(encoding="utf-8").partition("\n")
        if head == sig and 0 < len(body) <= limit:
            return body
    short = ""
    for _ in range(2):
        try:
            client = _client(cs.llm)
            try:
                short = client.complete(label="cover_shorten", system=_SHORTEN.format(limit=limit - 100, length=len(prompt)),
                                        user=short if len(short) > limit else prompt).strip()
            finally:
                client.close()
        except Exception as exc:
            log(f"Обложка: сжать промпт не вышло ({exc})")
            break
        if len(short) <= limit:
            break
    if not short or len(short) > limit:
        short = (short if short and len(short) < len(prompt) else prompt)[:limit].rsplit(" ", 1)[0]
    log(f"Обложка: промпт сжат под модель {model_label(cs.model)}: {len(prompt)} → {len(short)} символов (лимит {limit + 100})")
    cache.write_text(f"{sig}\n{short}", encoding="utf-8")
    return short


NO_REFERENCE_MODELS: set[str] = set()  # модели, которые не принимают образец картинкой (узнаём из ответа сервиса)


TEMP_RETRIES = 2
TEMP_RETRY_PAUSE = 10.0


def _image_refused(msg: str) -> bool:
    return any(w in msg.lower() for w in _IMAGE_REFUSED)


def _temporary(err: dict, msg: str) -> bool:
    from engine.slides.ai_gen import _UPSTREAM_CODES

    if _image_refused(msg):
        return False  # «retry» в тексте отказа — не про нас: та же картинка не пройдёт
    return err.get("code") in _UPSTREAM_CODES or "temporar" in msg.lower() or "retry" in msg.lower()


def _no_refs_error(exc: Exception) -> bool:
    t = str(exc).lower()
    return "reference image" in t or "unsupported_combination" in t


def generate(cs: CoverSettings, prompt: str, refs: list[str], work: Path, tag: str, count: int, *,
             cancel: CancelToken | None = None, progress: ProgressCb | None = None,
             edit_only: bool = False, calm: Callable[[], tuple[str, list[str]]] | None = None) -> list[Path]:
    """count картинок по промпту. Не вышло НИ ОДНОЙ — ещё попытки: ролик без обложки выходить не должен.
    Сначала всегда как настроено. У портретов после отказа фильтра меняем сцену, не теряя образцы лиц.
    Для остальных, когда фильтр содержимого отклонил не меньше FILTER_TRIES попыток —
    спокойный вариант (calm() → промпт и картинки; без calm — тот же промпт с просьбой быть сдержаннее).
    Хоть одна картинка есть — повторов нет. Не вышло совсем — NothingMade."""
    tries = filtered = 0

    def attempt(text: str, images: list[str], name: str, n: int) -> list[Path] | None:
        nonlocal tries, filtered, last
        try:
            return _generate(cs, text, images, work, name, n, cancel=cancel, progress=progress, edit_only=edit_only)
        except NothingMade as exc:
            tries, filtered, last = tries + n, filtered + exc.filtered, exc
            return None

    last: NothingMade | None = None
    got = attempt(prompt, refs, tag, count)
    if got is not None:
        return got
    while last is not None and _image_refused(last.reason) and refs and not edit_only:
        # генератор не принял картинку-образец (18.12: дети на обложке донора) — та же не пройдёт. Это не отказ
        # промпта: обложка остаётся такой же цепляющей, только без образца-картинки (он первый) и без детей
        from engine.publish.cover_prompts import NO_DONOR_IMAGE_EN

        filtered -= last.filtered  # отказ картинки — не отказ промпта: к спокойному варианту не ведёт
        refs = refs[1:]
        if not prompt.startswith(NO_DONOR_IMAGE_EN):
            prompt = f"{NO_DONOR_IMAGE_EN}\n\n{prompt}"
        log(f"Обложка: генератор не принял картинку-образец — делаю такую же цепляющую "
            f"{'по фото людей' if refs else 'по описанию'}, без образца и без детей")
        got = attempt(prompt, refs, f"{tag}-без-образца{len(refs)}", count)
        if got is not None:
            return got
    if edit_only and filtered:
        # Повтор без лиц здесь недопустим. Запрещённое вложение тоже не отправляем второй раз.
        if calm and not _image_refused(last.reason):
            text, images = calm()
            if images and text != prompt:
                log("Обложка: отказ фильтра — меняю сцену, сохраняю портреты и надписи")
                got = attempt(text, images, f"{tag}{CALM_TAG}", count)
                if got is not None:
                    return got
    elif filtered < FILTER_TRIES or edit_only:
        # фильтр отклонил меньше трёх — добираем до трёх тем же промптом; другой сбой — ещё столько же
        more = FILTER_TRIES - filtered if filtered and not edit_only else count
        log(f"Обложка: не получился ни один вариант ({last.reason[:160]}) — пробую ещё {more}")
        got = attempt(prompt, refs, f"{tag}-ещё", more)
        if got is not None:
            return got
    if filtered >= FILTER_TRIES and refs and not edit_only:
        # фильтр не пропустил обложку с образцом-картинкой (18.12: младенцы на обложке донора) — сначала та же
        # цепляющая обложка без образца и без детей; спокойный вариант — только если фильтру не нравится и она
        from engine.publish.cover_prompts import NO_DONOR_IMAGE_EN

        if not prompt.startswith(NO_DONOR_IMAGE_EN):
            prompt = f"{NO_DONOR_IMAGE_EN}\n\n{prompt}"
        refs, filtered = refs[1:], 0
        log(f"Обложка: фильтр генератора не пропустил вариант с образцом — делаю такую же цепляющую "
            f"{'по фото людей' if refs else 'по описанию'}, без образца и без детей")
        got = attempt(prompt, refs, f"{tag}-без-образца", count)
        if got is not None:
            return got
        if filtered < FILTER_TRIES:
            # фильтр капризен: и без образца даём столько же попыток, сколько настроенному (до FILTER_TRIES)
            got = attempt(prompt, refs, f"{tag}-без-образца-ещё", FILTER_TRIES - filtered)
            if got is not None:
                return got
        if last.filtered:
            filtered = FILTER_TRIES  # и без образца фильтр против — дальше спокойный вариант
    if filtered >= FILTER_TRIES and not edit_only:
        log(f"Обложка: фильтр генератора отклонил {filtered} попыт. — пробую спокойный вариант")
        if calm is None:
            from engine.publish.cover_prompts import SAFE_RETRY_EN

            text, images = f"{SAFE_RETRY_EN}\n\n{prompt}", refs
        else:
            text, images = calm()
        got = attempt(text, images, f"{tag}{CALM_TAG}", count)
        if got is not None:
            return got
        if images and _image_refused(last.reason):
            # и спокойный не принят из-за картинки: образец донора (он первый, если ушёл) убираем, иначе — все
            rest = images[1:] if refs and images[0] == refs[0] else []
            log(f"Обложка: генератор не принимает картинку-образец — пробую {'только с фото людей' if rest else 'по описанию'}")
            got = attempt(text, rest, f"{tag}{CALM_TAG}-без-образца", count)
            if got is not None:
                return got
    raise NothingMade(f"генератор не сделал ни одной обложки за {tries} попыток: {last.reason}",
                      tries=tries, reason=last.reason, filtered=filtered)


def calm_prompt(llm, prompt: str) -> str:
    """Описание обложки без того, что отклоняет фильтр генератора (надписи в него не входят — они не меняются).
    Нейросеть не ответила — прежнее описание (спокойные правила всё равно стоят впереди)."""
    from engine.publish.cover_prompts import CALM_REWRITE

    try:
        text = str(_ask_text(llm, "cover_calm", CALM_REWRITE, prompt).get("prompt") or "").strip()
    except Exception as exc:  # noqa: BLE001
        log(f"Обложка: переписать описание спокойнее не вышло ({str(exc)[:100]})")
        return prompt
    return text if len(text) >= 60 else prompt


def _generate(cs: CoverSettings, prompt: str, refs: list[str], work: Path, tag: str, count: int, *,
              cancel: CancelToken | None = None, progress: ProgressCb | None = None,
              edit_only: bool = False) -> list[Path]:
    """Один заход: count картинок по промпту (refs — образцы: data URI / https). Отправленные задачи — в
    cover_jobs.json: повтор после сбоя дожидается тех же (не платим второй раз). → скачанные (сколько получилось)."""
    from engine.slides.ai_gen import AiGenError, RoyalClient, _output_url

    if not cs.api_key.strip():
        raise CoverError("Нет ключа RoyalTechno (Настройки → AI-кадры) — обложки генерировать нечем")
    api_name, res = _model(cs.model)
    work.mkdir(parents=True, exist_ok=True)
    prompt = fit_prompt(cs, prompt, work)
    state_file = work / JOBS_FILE
    try:
        state = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    # При одинаковом фоне хвосты JPEG могут совпасть, хотя лица разные. Сверяем образцы целиком.
    ref_sig = [hashlib.sha256(r.encode()).hexdigest() for r in refs]
    sig = hashlib.sha1(json.dumps([prompt, ref_sig, cs.model], ensure_ascii=False).encode()).hexdigest()[:10]

    def save() -> None:
        state_file.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")

    client = RoyalClient(cs.api_key)
    if cancel is not None:
        cancel.register(client)
    out: list[Path] = []
    try:
        flying: dict[str, tuple[str, Path]] = {}  # job_id → (ключ, файл)
        inp_of: dict[str, dict] = {}  # ключ → что отправляли (для повтора после временного сбоя)
        errors: list[str] = []
        refused = False  # ключ / деньги / доступ: повторять бесполезно
        for n in range(1, count + 1):
            key = f"{tag}-{sig}-{n}"
            dest = work / f"{tag}_{n}.png"
            rec = state.get(key) or {}
            # Один и тот же путь мог занять вариант другого задания. Берём старый заказ без повторной оплаты.
            if rec.get("done") and dest.is_file() and rec.get("sha256") == hashlib.sha256(dest.read_bytes()).hexdigest():
                out.append(dest)
                continue
            if rec.get("job_id") and not rec.get("failed"):
                flying[rec["job_id"]] = (key, dest)
                continue
            inp: dict[str, Any] = {"prompt": prompt, "aspect_ratio": "landscape"}
            if res:
                inp["resolution"] = res
            if refs and cs.model not in NO_REFERENCE_MODELS:
                inp["reference_image_urls"] = refs
            idem = rec.get("idempotency") if rec and not rec.get("failed") else None
            idem = idem or str(uuid.uuid4())
            state[key] = {"idempotency": idem}
            save()
            try:
                try:
                    job = client.submit(api_name, inp, idem)
                except AiGenError as exc:
                    if _no_refs_error(exc) and inp.get("reference_image_urls"):
                        # модель не принимает образец картинкой (GPT Image) — генерируем по текстовому описанию
                        NO_REFERENCE_MODELS.add(cs.model)
                        if edit_only:
                            raise CoverError(f"модель {model_label(cs.model)} не умеет править готовую картинку — "
                                             "для перевода надписей выбери Nano Banana или Seedream") from None
                        inp.pop("reference_image_urls")
                        refs = []
                        log(f"Обложка: {model_label(cs.model)} не принимает образец картинкой — генерирую по описанию")
                        from engine.core import switches

                        switches.report("обложка", f"{model_label(cs.model)} по образцу-картинке",
                                        f"{model_label(cs.model)} по текстовому описанию",
                                        "модель не принимает образец картинкой")
                        idem = str(uuid.uuid4())
                        state[key] = {"idempotency": idem}
                        save()
                        job = client.submit(api_name, inp, idem)
                        state[key]["job_id"] = job["id"]
                        save()
                        inp_of[key] = dict(inp)
                        flying[job["id"]] = (key, dest)
                        continue
                    many = re.search(r"at most (\d+) items", str(exc))
                    if many and len(inp.get("reference_image_urls") or []) > int(many.group(1)):
                        # картинок-образцов больше, чем принимает сервис — оставляем первые (образец, затем люди)
                        keep = max(1, int(many.group(1)))
                        log(f"Обложка: сервис принимает {keep} картинок-образцов — лишние отбрасываю")
                        inp["reference_image_urls"] = refs = list(inp["reference_image_urls"])[:keep]
                        idem = str(uuid.uuid4())
                        state[key] = {"idempotency": idem}
                        save()
                        job = client.submit(api_name, inp, idem)
                        state[key]["job_id"] = job["id"]
                        save()
                        inp_of[key] = dict(inp)
                        flying[job["id"]] = (key, dest)
                        continue
                    cap = re.search(r"accepts at most (\d+)", str(exc))
                    if not cap:
                        raise
                    # у модели лимит меньше, чем мы знали, — сжимаем под него и отправляем ещё раз
                    seen = int(cap.group(1))
                    sent = re.search(r"Prompt is (\d+) characters", str(exc))
                    if sent and int(sent.group(1)) > len(prompt) > 0:
                        # сервис считает длиннее, чем мы (другие единицы счёта): урезаем в той же пропорции
                        seen = int(seen * len(prompt) / int(sent.group(1)))
                    _PROMPT_CAPS_SEEN[cs.model] = min(seen, _PROMPT_CAPS_SEEN.get(cs.model, seen))
                    inp["prompt"] = prompt = fit_prompt(cs, prompt, work)
                    idem = str(uuid.uuid4())
                    state[key] = {"idempotency": idem}
                    save()
                    job = client.submit(api_name, inp, idem)
            except (AiGenError, httpx.HTTPError) as exc:
                errors.append(str(exc))
                log(f"Обложка: задача генератора не принята — {exc}")
                if any(s in str(exc) for s in (" 401", " 402", " 403")):
                    refused = True
                    break
                continue
            state[key]["job_id"] = job["id"]
            save()
            inp_of[key] = dict(inp)
            flying[job["id"]] = (key, dest)
        deadline = time.monotonic() + WAIT_SEC
        total = len(flying) + len(out)
        while flying and time.monotonic() < deadline:
            if cancel:
                cancel.check()
            time.sleep(POLL_SEC)
            for jid in list(flying):
                key, dest = flying[jid]
                try:
                    job = client.poll(jid)
                except (AiGenError, httpx.HTTPError) as exc:
                    log(f"Обложка: опрос {jid}: {exc}")
                    continue
                status = job.get("status")
                if status == "succeeded":
                    url = _output_url(job)
                    if url and client.download(url, dest):
                        state[key].update(done=True, url=url, cost=job.get("cost_usd_cents"),
                                          sha256=hashlib.sha256(dest.read_bytes()).hexdigest())
                        out.append(dest)
                    else:
                        errors.append("готовая картинка не скачалась")
                        state[key]["failed"] = True
                    save()
                    del flying[jid]
                    if progress:
                        progress(len(out) / max(1, total), f"Обложка: готово {len(out)}/{total}")
                elif status in ("failed", "canceled", "cancelled"):
                    err = job.get("error") or {}
                    msg = str(err.get("message") or status)
                    del flying[jid]
                    tries = int(state[key].get("tries") or 0)
                    if _temporary(err, msg) and tries < TEMP_RETRIES and key in inp_of:
                        # кратковременный сбой у провайдера (деньги за упавшую задачу возвращаются) — ещё раз
                        log(f"Обложка: временный сбой генератора ({msg}) — повторяю ({tries + 1}/{TEMP_RETRIES})")
                        time.sleep(TEMP_RETRY_PAUSE)
                        try:
                            again = client.submit(api_name, inp_of[key], str(uuid.uuid4()))
                        except (AiGenError, httpx.HTTPError) as exc:
                            errors.append(str(exc))
                        else:
                            state[key] = {**state[key], "job_id": again["id"], "tries": tries + 1}
                            save()
                            flying[again["id"]] = (key, dest)
                            continue
                    errors.append(msg)
                    log(f"Обложка: вариант не сгенерировался ({msg})")
                    state[key]["failed"] = True
                    save()
        for jid in flying:
            client.cancel(jid)
            state[flying[jid][0]]["failed"] = True
        if flying:
            save()
            errors.append("генератор не успел за 15 минут")
        if not out:
            reason = errors[-1] if errors else "причина не названа"
            message = f"генератор не сделал ни одной обложки: {reason}"
            if refused:
                raise CoverError(message)
            filtered = sum(any(w in e.lower() for w in _FILTER_WORDS) or _image_refused(e) for e in errors)
            raise NothingMade(message, tries=count, reason=reason, filtered=filtered)
        return sorted(out)
    finally:
        client.close()


def url_of(path: Path) -> str:
    """Публичная ссылка готового варианта на CDN генератора (если есть) — для правки без повторной загрузки."""
    try:
        state = json.loads((path.parent / JOBS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    for key, rec in state.items():
        if rec.get("done") and key.startswith(path.stem.rsplit("_", 1)[0]) and key.endswith("-" + path.stem.rsplit("_", 1)[-1]):
            return str(rec.get("url") or "")
    return ""


# ---------- целиком ----------


def make_cover(cs: CoverSettings, work: Path, *, reference: bytes | None, language: str, story: str = "",
               title: str = "", cancel: CancelToken | None = None, progress: ProgressCb | None = None,
               _redo: str = "", _repair: Path | None = None) -> CoverResult:
    """Обложка целиком (см. _make_cover) + последняя страховка: надпись на лице у готовой обложки — не ставим."""
    res = _make_cover(cs, work, reference=reference, language=language, story=story, title=title, cancel=cancel,
                      progress=progress, _redo=_redo, _repair=_repair)
    hit = "" if _redo else text_on_face(Path(res.path), language, res.text) if res.text else ""
    if hit:
        bad = Path(res.path).with_name("обложка_надпись_на_лице.jpg")
        Path(res.path).replace(bad)
        raise TextOnFace(f"надпись «{hit}» заходит на лицо — такую обложку не ставлю")
    return res


def _make_cover(cs: CoverSettings, work: Path, *, reference: bytes | None, language: str, story: str = "",
                title: str = "", cancel: CancelToken | None = None, progress: ProgressCb | None = None,
                _redo: str = "", _repair: Path | None = None) -> CoverResult:
    """Обложка целиком. reference — образец (байты картинки) или None (придумать по тексту story).
    title — название ролика-оригинала (подсказка, кто из известных людей на обложке).
    Известные люди образца остаются теми же: генератор получает их другие настоящие фото."""
    def step(p: float, msg: str) -> None:
        log(msg)
        if progress:
            progress(p, msg)

    work.mkdir(parents=True, exist_ok=True)
    info_path = work / INFO_FILE
    info: dict[str, Any] = {}
    try:
        info = json.loads(info_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        info = {}

    def keep(**values: Any) -> None:
        info.update(values)
        info_path.write_text(json.dumps(info, ensure_ascii=False, indent=1), encoding="utf-8")

    ref = to_jpeg(reference) if reference else None
    if ref:
        (work / "образец.jpg").write_bytes(ref)
    # описание обложки из прошлой попытки годится, только если сделано по ТОЙ ЖЕ картинке-образцу: 22.11 ночью
    # обложку донора не скачали и придумали по тексту, а доделка взяла это описание вместо разбора настоящего образца
    source_key = hashlib.sha1(ref).hexdigest() if ref else "concept"
    if cs.wish.strip():  # другое пожелание — другая обложка: прошлый разбор и картинки не годятся
        source_key += ":" + hashlib.sha1(cs.wish.strip().encode()).hexdigest()[:10]
    if info.get("prompt") and (info.get("source") != source_key or info.get("language", language) != language):
        info = {}
    # У старой задачи без определённых ролей мог остаться разбор без указания техники рисунка.
    if (ref and info.get("prompt") and "copy_checked" not in info and not info.get("face_roles")
            and not info.get("chosen") and (info.get("people") or info.get("portraits"))
            and not cover_portraits.illustrated(info["prompt"]) and not (work / JOBS_FILE).exists()):
        info = {}
    if not info.get("prompt"):
        step(0.05, "Обложка: нейросеть разбирает образец…" if ref else "Обложка: нейросеть придумывает обложку…")
        if ref:
            context = f"Название: {title}" if title else ""
            if _redo:  # прошлый разбор дал обложку слабее образца — редактор сказал, чем именно
                context += ("\n\nПРОШЛАЯ ПОПЫТКА ЗАБРАКОВАНА редактором (обложка не похожа на образец / слабее): "
                            f"{_redo[:600]}\nПерерисуй образец точнее: те же люди по типу, фигурам и откровенности "
                            "нарядов, та же сцена и подача.")
            a = analyze_full(cs.llm, ref, language, prompts=cs.prompts, context=context, wish=cs.wish)
            keep(prompt=a["prompt"], text=a["text"], original_text=a["original_text"], people=a["people"],
                 portraits=info.get("portraits") or a.get("portraits"),
                 background=a.get("background") or [], wish_en=a.get("wish_en") or "",
                 language=language, source=source_key, natural=True, copy_checked=False)
        else:
            prompt, text = concept(cs.llm, story, language, prompts=cs.prompts, wish=cs.wish)
            keep(prompt=prompt, text=text, language=language, source=source_key, natural=True)
    prompt, text = str(info["prompt"]), list(info.get("text") or [])
    if text and not info.get("natural"):  # разбор сохранён до проверки речи (22.12) — проверяем перед генерацией
        fixed = polish_text(cs.llm, text, list(info.get("original_text") or []), language, wish=cs.wish)
        prompt, text = _apply_text(prompt, text, fixed), fixed
        keep(prompt=prompt, text=text, natural=True, calm_prompt="" if fixed != info.get("text") else info.get("calm_prompt", ""))
    # После всех редакторов, в том числе при продолжении по сохранённому разбору.
    original = list(info.get("original_text") or [])
    if ref and not cs.wish.strip() and copied_phrases(text, original) and not info.get("copy_checked"):
        fixed = fresh_text(cs.llm, text, original, language)
        if fixed != text:
            prompt, text = _apply_text(prompt, text, fixed), fixed
            keep(prompt=prompt, text=text, calm_prompt="")
        keep(copy_checked=True)
    dated = _keep_years(text, original, cs.wish)
    if dated != text:
        log("Обложка: возвращаю годы с оригинала")
        prompt, text = _apply_text(prompt, text, dated), dated
        keep(prompt=prompt, text=text, calm_prompt="")
    shown = (" / ".join(f'"{t}"' for t in text) + ".") if text else "(no text at all — do not add any lettering)."
    notes: list[str] = []
    people = list(info.get("people") or []) if ref else []
    from engine.slides import faces

    ref_faces = faces.face_embeddings(work / "образец.jpg", left_to_right=True, profiles=True) if ref else []
    expected = len(people) or int(bool(info.get("portraits") or cover_portraits.cast_subject(title, prompt)))
    drawing = bool(ref and (ref_faces or expected) and cover_portraits.illustrated(prompt))
    ref_faces, grid = cover_portraits.order_reference(ref, [] if drawing else ref_faces)
    if grid:
        # На коллаже список имён может включать людей в профиль, которых не пронумеровал детектор.
        expected = min(expected, len(ref_faces))
    if drawing:
        log("Обложка: рисунок — сверяю героев по всей сцене")
        people = []
    elif ref and not ref_faces and (people or info.get("portraits")):
        raise FaceRolesFailed("не удалось сверить лица героев на образце — обложку не ставлю")
    roles = []
    if ref_faces:
        # Имена получают только проверки лиц. В разбор надписи и в промпт сюжета сценарий не попадает.
        hints = cover_portraits.cast_hint(story)
        identity = title + (" / Возможные имена из текста: " + hints if hints else "")
        stamp = hashlib.sha1((("rows:" if grid else "profiles:") + source_key + identity).encode()).hexdigest()
        roles = info.get("face_roles") if info.get("roles_key") == stamp else None
        if not cover_portraits.valid_roles(roles, len(ref_faces), expected):
            roles = cover_portraits.classify(cs.llm, ref, len(ref_faces), identity, expected)
            keep(face_roles=roles, roles_key=stamp)
    portraits = "star" in roles
    mixed = portraits and "extra" in roles
    # В смешанной сцене не переносим свободное описание позиций из разбора.
    # Имя — лишь подсказка, если все портреты звезды согласуются между собой.
    mixed_name = ""
    # Если сравнение отвергло личности, повтор не должен снова подсовывать те же имена и чужие фото.
    retry_faces = portraits and any(word in _redo for word in ("внешность", "сходство", "тот же снимок", "повтор лица", "взгляда"))
    wrong_identity = any(word in _redo for word in ("внешность", "сходство", "повтор лица"))
    if mixed and not grid and not wrong_identity and len(people) == 1:
        stars = [v for v, role in zip(ref_faces, roles) if role == "star"]
        if all(float(a @ b) >= faces.HERO_MATCH for i, a in enumerate(stars) for b in stars[:i]):
            mixed_name = people[0]["name"]
    collage = grid and portraits
    if mixed or collage or retry_faces:
        # Нельзя привязать имя к месту в новой раскладке. Для смешанных сцен указываем позиции на оригинале.
        people = []
    elif portraits and info.get("portraits_checked") != identity:
        people = more_people(cs.llm, ref, work / "образец.jpg", people, title=identity)
        keep(people=people, portraits_checked=identity, portraits=True)
    photos: dict[str, Path | None] = {}
    if people:
        from engine.publish import cover_people

        step(0.1, "Обложка: ищу другие фото известных людей: " + ", ".join(p["name"] for p in people) + "…")
        try:
            photos = cover_people.find_photos([p["name"] for p in people], ref, work, cancel=cancel)
        except CancelledError:
            raise
        except Exception as exc:  # поиск картинок упал — генератор держится лиц образца
            log(f"Обложка: поиск фото людей не удался ({exc})")
        people, photos = verify_people(cs.llm, ref, work, people, photos, title=identity, cancel=cancel)
        keep(people=people)
        missing = [p["name"] for p in people if not photos.get(p["name"])]
        if people:
            notes.append("известные люди: " + ", ".join(p["name"] for p in people)
                         + (f" (другое фото не нашлось: {', '.join(missing)} — лицо взято с образца)" if missing else
                            " — у каждого другое настоящее фото"))
    block, people_files = people_block(people, photos)
    if roles:
        block = cover_portraits.role_block(roles, ref, name=mixed_name) + ("\n" + block if block else "")
    back = list(info.get("background") or [])
    if ref and back and not portraits:  # фон: конкретный список отличий, иначе генератор копирует фон с картинки образца
        block = background_block(back) + ("\n\n" + block if block else "")
    asked = str(info.get("wish_en") or "").strip()
    if asked:  # иначе генератор перерисует прежнюю деталь (старую дату на календаре) с картинки образца
        block = (block + "\n\n" if block else "") + "REQUESTED CHANGE (overrides the reference): " + asked
    scene = cover_portraits.scene_references(ref, roles, MAX_REFS) if mixed or collage or retry_faces else []
    row_guides = len(scene) > 1 and len(scene) != roles.count("star") + 1
    if "тот же снимок" in _redo and len(scene) > 1 and not (row_guides or mixed or collage):
        # Если генератор просто перенёс головы с плаката, разделяем схему и эталоны лиц.
        # На схеме больше нет подробных портретов, но каждый приложен отдельно в полном качестве.
        layout = cover_portraits.generation_reference(ref, ["extra"] * len(roles))
        scene[0] = to_jpeg(layout, 512)
        block = ("Image 1 is a blurred layout ONLY. Rebuild every portrait from the separate sharp references. "
                 "Check eye contact individually against each numbered sharp crop. A person looking into the "
                 "lens MUST keep looking straight into the lens, even on the edge of a group. Never turn them "
                 "towards the center. Preserve side glances where present. Use a fresh camera take for EACH, "
                 "including the largest portrait: new expression around mouth and eyes, opposite facial "
                 "lighting, different shoulder poses and clothing. Preserve age and signature features. "
                 "Render every face sharply. No blur in the result.\n" + block)
    if row_guides:
        block += ("\nImages 2 and 3 enlarge the upper and lower rows of image 1. Preserve all performers "
                  "in each group including profiles. These are identity guides, not additional people.")
    elif len(scene) > 1:
        slots = [i for i, role in enumerate(roles, 1) if role == "star"]
        block += "\n" + "\n".join(f"Face {slot} in image 1: use image {n} for identity."
                                  for n, slot in enumerate(slots, 2))
    if collage:
        block = ("Preserve the exact grid, panels and number of portraits in each row. Keep every star "
                 "in their original panel including profiles and small group portraits. Use the same stars "
                 "in distinct fresh photographs, with their original hair, age and eye direction. Vary expression, clothing and lighting. "
                 "Keep even small performers outside the numbered faces. Preserve the color or black-and-white treatment of each panel, spacing and text bands. "
                 "Do not replace a star with a stranger, combine panels or add new people.\n" + block)
    if drawing:
        full = ("Redraw the original illustration in its own medium, not as a photograph. Preserve every "
                "recognizable historical or public figure, profiles, silhouettes, count and roles. "
                "Give anonymous characters different faces, hairstyles, hair colors and clothing. "
                "Keep their roles. No extra figures. "
                "These rules override identity changes below. Exact lettering: " + shown + "\n" + prompt)
        if _redo:
            full = "Recheck the cast in every part of the original, including shaded figures. " + full
    elif portraits:
        if cs.model in NO_REFERENCE_MODELS:
            raise CoverError("для сверки портретов нужна модель с поддержкой образца")
        correction = cover_portraits.retry_hint(_redo) if _redo else ""
        full = cover_portraits.portrait_prompt(shown, block, redo=bool(_redo), correction=correction,
                                                scene=len(scene) > 1 and not row_guides)
    else:
        full = prompt + ("\n\n" + block if block else "") + "\n\n" + _P(cs.prompts, "generate", надписи=shown)
    # Даже с другими фото образец остаётся эталоном внешности: у звезды бывают и нетипичные образы.
    if roles and not portraits:
        # В рассказах все лица случайные. В проверку по-прежнему идёт нетронутый образец.
        masked = cover_portraits.generation_reference(ref, roles, replace_head=bool(_redo))
        scene = [masked] if masked != ref else []
        instruction = ("Change the clothing color, background details and camera angle. "
                       "Replace the entire head, including hairline, face shape and hairstyle. " if _redo else "")
        full = (instruction + "All masked regions are placeholders. Create sharp new faces of different people. "
                "Keep the original action, age group, emotion and gaze. No blur, blocks or masks in the result.\n" + full)
    elif ref and not scene:
        scene = [ref]
    refs = [data_uri(img) for img in scene]
    refs.extend(data_uri(f.read_bytes()) for f in people_files)
    if _repair and len(refs) < MAX_REFS:
        refs.append(data_uri(_repair.read_bytes()))
        full += ("\n\nREPAIR: the LAST image is a draft, excluded from the numbered identity references. "
                 "Keep its successful new portraits. Discard its flagged faces and rebuild them from their numbered references. "
                 "Preserve the requested lettering exactly.")
        if "взгляда" in _redo:
            full = ("EDIT ONLY THE LAST IMAGE. Keep the approved portraits unchanged. Restore the exact eye "
                    "direction on the flagged portrait using its sharp reference. If that face looks into the "
                    "camera, both pupils must point directly at the viewer. Do not swivel the head toward another "
                    "portrait. Keep every other element and all lettering in the last image intact.\n" + full)
    variants: list[Path] = []
    text_ok: dict[Path, tuple[bool, str]] = {}
    face_hit: dict[Path, str] = {}  # надпись на лице — такой вариант не ставим никогда
    best, ok, why = 0, False, ""
    calmed = False  # фильтр не пропустил настроенный вариант — работаем спокойным

    def portrait_problem(variant: Path) -> str:
        if drawing:
            return cover_portraits.artwork_problem(cs.llm, ref, variant)
        return cover_portraits.problem(ref, ref_faces, variant, cs.llm, roles, photos=people_files, grid=collage)

    def calm_request() -> tuple[str, list[str]]:
        from engine.publish.cover_prompts import (DIFFER_EN, PROFANITY_EN, SAFE_RETRY_EN,
                                                  SAFETY_EN, THUMB_RULES_EN)

        if drawing:
            return SAFE_RETRY_EN + "\n" + full + "\n" + SAFETY_EN, refs
        if portraits:
            # В безопасной версии не повторяем противоречивые требования к одежде и позам.
            safe = (SAFE_RETRY_EN + "\nCreate a 16:9 editorial collage. Use adult portraits in the style of the original "
                    "and neutral props for the surrounding scene. Keep the same people, their original age, "
                    "facial features, hair, gaze and arrangement. Use new photographs.\n" + block
                    + "\nLettering, spelled exactly: " + shown + "\n" + SAFETY_EN)
            return safe, refs[:-1] if _repair and len(refs) > len(scene) else refs
        if not info.get("calm_prompt"):  # один раз: повтор задачи ждёт те же картинки, а не платит заново
            keep(calm_prompt=calm_prompt(cs.llm, prompt))
        parts = [SAFE_RETRY_EN, str(info["calm_prompt"]),
                 "REQUESTED CHANGE (overrides the reference): " + asked if asked else "",
                 "Text on the thumbnail, line by line, spelled exactly: " + shown,
                 DIFFER_EN, PROFANITY_EN, SAFETY_EN, THUMB_RULES_EN]
        return "\n\n".join(x for x in parts if x), []

    for rnd in range(1, MAX_ROUNDS + 1):
        if cancel:
            cancel.check()
        step(0.15 + 0.35 * (rnd - 1), f"Обложка: генерирую {cs.variants} вариант(а/ов)" + (f", круг {rnd}" if rnd > 1 else "") + "…")
        try:
            tag = f"вариант{rnd}" + ("_повтор" if _redo and (roles or drawing) else "")
            got = generate(cs, full, refs, work, tag, cs.variants, cancel=cancel, edit_only=portraits,
                           progress=lambda p, m: progress and progress(0.15 + 0.3 * p, m), calm=calm_request)
        except CoverError as exc:
            if not variants:
                raise
            # готовые варианты прошлого круга есть — выбираем из них, а не остаёмся без обложки
            notes.append(f"круг {rnd} не получился ({str(exc)[:120]}) — выбираю из прошлого")
            ok = False
            break
        if not calmed and any(CALM_TAG in v.stem for v in got):
            calmed = True
            full, refs = calm_request()  # следующий круг — сразу спокойный, без новых отказов
            notes.append("фильтр генератора не пропустил обложку как у образца — сделана в спокойном виде "
                         "(надписи те же)")
        age_face = []
        got = drop_unsafe(cs.llm, got, notes, age_face=age_face)
        if not got and not variants and not calmed and not _redo:
            # все варианты забракованы проверкой безопасности — ОДИН спокойный вариант (всего ≤ 4 картинок)
            log(f"Обложка: все варианты забракованы проверкой — пробую {REDO_VARIANTS} спокойный вариант")
            calmed = True
            full, refs = calm_request()
            if age_face:
                full += (f"\nAge concern in the previous layout: face at x={age_face[0]}%, y={age_face[1]}% "
                         "from top left. Only for this subject, use clearly adult features and appropriate "
                         "clothing. Keep the wardrobe of all other adults consistent with the reference.")
            notes.append("варианты как у образца забракованы проверкой (нагота / похожи на несовершеннолетних) — "
                         "сделан спокойный вариант (надписи те же)")
            try:
                got = generate(replace(cs, variants=REDO_VARIANTS), full, refs, work, f"вариант{rnd}{CALM_TAG}",
                               REDO_VARIANTS, cancel=cancel, edit_only=portraits)
            except CoverError:
                got = []
            got = drop_unsafe(cs.llm, got, notes)
        if (roles or drawing) and got:
            good, reasons = [], []
            for v in got:
                reason = portrait_problem(v)
                if reason:
                    reasons.append(reason)
                    notes.append(f"{v.name}: {reason}")
                    log(f"Обложка: {notes[-1]}")
                else:
                    good.append(v)
            if not good:
                if not (_redo or calmed):
                    # Исправляем только портреты: разбор и надписи остаются от первой попытки.
                    repair = None
                    # При разных дефектах нельзя закреплять в черновике ошибочное лицо статиста.
                    if (collage or all("взгляда" in r for r in reasons)) and len(refs) < MAX_REFS:
                        repair = cover_portraits.most_alike(ref_faces, roles, got)[0]
                        reasons = [reasons[got.index(repair)]]
                    return make_cover(replace(cs, variants=REDO_VARIANTS), work, reference=reference,
                                      language=language, story=story, title=title, cancel=cancel, progress=progress,
                                      _redo="; ".join(dict.fromkeys(reasons)), _repair=repair)
                if roles and not portraits:
                    raise PortraitsFailed(f"обложка не прошла сравнение с образцом: {notes[-1]}")
                raise PortraitsFailed(f"обложка не прошла проверку портретов: {notes[-1]}")
            got = good
        variants += got
        if not variants:
            if rnd < MAX_ROUNDS:
                continue
            why = "все варианты забракованы проверкой: люди похожи на несовершеннолетних или есть нагота"
            raise UnsafeOnly(why, tries=cs.variants + REDO_VARIANTS, reason=why)
        # надписи: строгая проверка буква в буквку — вариант с ошибкой лучшим быть не может
        for v in got:
            text_ok[v] = check_text(cs.llm, v, text, language)
            face_hit[v] = _variant_hit(v, language, text)
            if face_hit[v]:
                log(f"Обложка: {v.name} — надпись «{face_hit[v]}» заходит на лицо — брак")
        clean = [v for v in variants if text_ok.get(v, (True, ""))[0] and not face_hit.get(v)]
        if not clean:
            if rnd < MAX_ROUNDS:
                notes.append(f"круг {rnd}: во всех вариантах ошибки в надписи или то же фото звезды, что у образца "
                             "— генерирую ещё")
                continue
            clean = [v for v in variants if not face_hit.get(v)] or variants
        if portraits:
            clean = cover_portraits.most_alike(ref_faces, roles, clean, people_files)
        step(0.5, "Обложка: нейросеть выбирает лучший вариант…")
        k, ok, why = pick_best(cs.llm, ref, clean, text, language, prompts=cs.prompts, calm=calmed, wish=cs.wish,
                               stars=portraits, photos=people_files)
        best = variants.index(clean[k])
        log(f"Обложка: лучший — {variants[best].name}{'' if ok else ' (с замечаниями)'}: {why}")
        if ok and text_ok.get(variants[best], (True, ""))[0] and not face_hit.get(variants[best]):
            break
        if rnd < MAX_ROUNDS:
            notes.append(f"круг {rnd}: все варианты с браком ({why}) — генерирую ещё")
    if not text_ok.get(variants[best], (True, ""))[0]:
        notes.append(f"⚠ в надписи на обложке ошибка («{text_ok[variants[best]][1]}») — во всех вариантах; "
                     "исправь надпись или сгенерируй заново")
        ok = False
    elif not ok:
        notes.append(f"идеального варианта не вышло — взял лучший: {why}")
    text_fixed = False  # третья картинка ушла на правку надписи — повторного разбора образца уже не будет
    if face_hit.get(variants[best]):
        hit = face_hit[variants[best]]
        if _redo:  # внутри повторного разбора не правим: решает внешний вызов
            ok = False
        else:
            log(f"Обложка: во всех вариантах надпись на лице — правлю {variants[best].name}: только надпись")
            step(0.6, "Обложка: надпись заходит на лицо — переставляю её…")
            fixed = move_text_off_face(cs, variants[best], text, language, work, cancel=cancel)
            if fixed is None:
                raise TextOnFace(f"надпись «{hit}» заходит на лицо во всех вариантах и после правки — такую "
                                 f"обложку не ставлю")
            if roles or drawing:
                reason = portrait_problem(fixed)
                if reason:
                    raise CoverError(f"при правке надписи изменились портреты: {reason}")
            variants.append(fixed)
            text_ok[fixed], face_hit[fixed] = (True, ""), ""
            best, text_fixed = len(variants) - 1, True
            notes.append(f"надпись «{hit}» заходила на лицо — переставлена правкой того же варианта")
    if ref and cs.model in NO_REFERENCE_MODELS:
        notes.append(f"{model_label(cs.model)} не принимает образец картинкой — обложка сделана по текстовому "
                     "описанию образца (сходство ниже)")
    if not ok and ref and not _redo and not calmed and not text_fixed:
        # лучший вариант слабее образца — ОДИН раз разбираем образец заново (с замечаниями редактора) и делаем
        # ещё ОДИН вариант; потом лучший из всех. На обложку не больше 4 картинок (REDO_VARIANTS)
        log(f"Обложка: лучший вариант слабее образца ({why[:160]}) — разбираю образец заново, ещё {REDO_VARIANTS} вариант")
        before = dict(info)
        keep(prompt="", text=[], calm_prompt="")
        try:
            again = make_cover(replace(cs, variants=REDO_VARIANTS), work, reference=reference, language=language,
                               story=story, title=title, cancel=cancel, progress=progress,
                               _redo=why or "не похожа на образец")
        except CoverError as exc:
            # вторая попытка не вышла совсем — оставляем лучший вариант первой
            keep(**before)
            notes.append(f"повторный разбор образца не получился ({str(exc)[:120]}) — взял вариант первой попытки")
        else:
            if again.acceptable:
                again.notes[:0] = [f"первая попытка слабее образца ({why[:120]}) — образец разобран заново", *notes]
                again.variants = [*variants, *again.variants]
                return again
            # и новый вариант с замечаниями — редактор выбирает лучший из всех сделанных
            # варианты, где надпись на лице, в выбор не идут вовсе
            pool = [variants[best], *(v for v in again.variants if not _variant_hit(v, language, again.text))]
            k, ok2, why2 = pick_best(cs.llm, ref, pool, again.text, language, prompts=cs.prompts, wish=cs.wish,
                                      stars=portraits, photos=people_files)
            if k == 0:
                keep(**{**before, "chosen": variants[best].name})
                notes.append(f"повторный вариант не лучше первого ({why2[:120]}) — взял вариант первой попытки")
            else:
                again.notes[:0] = [f"первая попытка слабее образца ({why[:120]}) — образец разобран заново", *notes]
                again.path = save_for_youtube(pool[k], work / "обложка.jpg")
                again.variants = [*variants, *again.variants]
                again.acceptable = bool(ok2)
                return again
    chosen = save_for_youtube(variants[best], work / "обложка.jpg")
    keep(chosen=variants[best].name, reason=why, acceptable=ok, calm=calmed, model=cs.model, model_label=model_label(cs.model),
         generated=time.strftime("%d.%m.%Y %H:%M"))
    return CoverResult(path=chosen, variants=variants, prompt=prompt, text=text, notes=notes, model=cs.model,
                       acceptable=bool(ok))


def translate_cover(cs: CoverSettings, image: Path, text: list[str], language: str, work: Path, *,
                    cancel: CancelToken | None = None, progress: ProgressCb | None = None) -> Path:
    """Та же обложка, надписи — на другом языке (меняется только текст)."""
    code = (language or "").split("-")[0].lower()
    if not text:
        raise CoverError("на обложке нет надписей — переводить нечего")
    new = translate_text(cs.llm, text, code, prompts=cs.prompts)
    prompt = _P(cs.prompts, "edit_text", надписи="\n".join(f'"{t}"' for t in new))
    ref = url_of(image) or data_uri(to_jpeg(image.read_bytes(), 2048))
    got = generate(cs, prompt, [ref], work, f"перевод_{code}", min(2, cs.variants), cancel=cancel, progress=progress,
                   edit_only=True)
    clear = [v for v in got if not _variant_hit(v, code, new)]  # перевод длиннее — надпись могла наехать на лицо
    if not clear:
        raise TextOnFace(f"перевод на {code}: надпись заходит на лицо во всех вариантах — такую обложку не ставлю")
    # Переводим уже проверенную картинку: все лица, включая заменённых статистов, должны остаться её же.
    from engine.slides import faces

    original = faces.face_embeddings(image)
    got = [v for v in clear if not original or cover_portraits.matches(original, faces.face_embeddings(v))]
    if not got:
        raise CoverError("при переводе надписи изменились лица — обложку не ставлю")
    best, _ok, why = pick_best(cs.llm, to_jpeg(image.read_bytes()), got, new, code, prompts=cs.prompts)
    dest = save_for_youtube(got[best], work / f"обложка_{code}.jpg")
    log(f"Обложка: перевод на {code} — {dest.name} ({why})")
    return dest


# ---------- оригинал на YouTube ----------


def youtube_original(url: str, *, with_image: bool = True) -> tuple[str, bytes | None, str]:
    """Ролик-оригинал → (название, обложка в максимальном размере, язык). Ролик уже скрыт — из запаса, сделанного при
    рерайте (donor_store); запаса нет — VideoGone."""
    from engine.publish import donor_store
    from engine.rewrite.source import SourceError, VideoGone, video_info

    gone: VideoGone | None = None
    m = re.search(r"(?:v=|youtu\.be/|shorts/|embed/)([\w-]{11})", url or "")
    try:
        info = video_info(url)
    except SourceError as exc:
        # Страница не открылась (проверка на робота и т.п.), но картинка обложки лежит на i.ytimg.com
        # по id ролика и от этой проверки не зависит: без неё обложка не должна теряться.
        gone = exc if isinstance(exc, VideoGone) else None
        if not m or not (with_image or donor_store.load(m.group(1))[0]):
            raise
        info = {"id": m.group(1)}
    vid = str(info.get("id") or "")
    title, language = str(info.get("title") or ""), str(info.get("language") or "")
    saved_title, saved = donor_store.load(vid)
    if not with_image:
        return title or saved_title, None, language
    thumbs = sorted((t for t in info.get("thumbnails") or [] if t.get("url")),
                    key=lambda t: int(t.get("width") or 0) * int(t.get("height") or 0), reverse=True)
    extra = [str(t["url"]) for t in thumbs[:3]] + ([str(info["thumbnail"])] if info.get("thumbnail") else [])
    image = donor_store.download(vid, extra)
    if image:
        donor_store.save(vid, title, image)
    if image is None and saved:
        log(f"Обложка донора {vid}: взял сохранённую при рерайте")
        image = saved
    if image is None and gone is not None:
        raise gone
    return title or saved_title, image, language


# ---------- раздел «Обложки» ----------

OUT_DIR_NAME = "Обложки"


def output_root() -> Path:
    from engine.slides.paths import DESKTOP

    return DESKTOP / OUT_DIR_NAME


def run_cover_job(cs: CoverSettings, *, image: Path | None, url: str, language: str, translations: list[str],
                  work: Path, cancel: CancelToken | None = None, progress: ProgressCb | None = None) -> dict[str, Any]:
    """Раздел «Обложки»: образец (файл или ссылка на ролик YouTube) → N вариантов → лучший → переводы."""
    title = ""
    reference: bytes | None = None
    if image is not None:
        reference = image.read_bytes()
    elif url:
        title, reference, _ = youtube_original(url)
        if reference is None:
            raise CoverError("обложку этого ролика скачать не вышло")
    if reference is None:
        raise CoverError("нужен образец: картинка или ссылка на ролик YouTube")
    res = make_cover(cs, work, reference=reference, language=language, title=title, cancel=cancel,
                     progress=lambda p, m: progress and progress(0.7 * p, m))
    for n, code in enumerate(dict.fromkeys(c.split("-")[0].lower() for c in translations if c.strip()), 1):
        if code == (language or "").split("-")[0].lower():
            continue
        if progress:
            progress(0.7 + 0.3 * (n - 1) / max(1, len(translations)), f"Обложка: перевод на {code}…")
        try:
            res.translations[code] = translate_cover(cs, res.path, res.text, code, work, cancel=cancel)
        except CancelledError:
            raise
        except Exception as exc:
            res.notes.append(f"перевод на {code} не получился: {exc}")
            log(f"Обложка: перевод на {code} не получился ({exc})")
    return {"title": title, **res.as_dict()}
