"""Быстрая проверка рерайта программой: путаница имён, грубые смысловые ошибки и сила хука.

Один запрос на весь текст: Claude → Codex → встроенная нейросеть (кто доступен первым). Ответ — не новый текст, а короткий список точечных
правок «найти → заменить» и, если начало слабое, новый хук на первые 15–30 секунд. Так дёшево по
токенам и не ломает остальной текст. Свой текст пользователя не проверяется — только рерайт.
Любой сбой проверки — оставляем текст как есть (проверка не должна валить ролик).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from engine.core.jsonish import json_dict
from engine.core.cancel import CancelToken
from engine.core.logutil import log
from engine.rewrite.prompts import SLIDES_HOOK_RULE

# хук — первые 15–30 секунд озвучки: ~35–75 слов
HOOK_MIN_WORDS, HOOK_MAX_WORDS = 35, 75
OPENING_WORDS = 70  # сколько слов начала показываем как «текущий хук»
HOOK_GOOD = 8  # оценка хука, при которой начало не трогаем
MAX_FIXES = 30
# сверка фактов стоков: исходник — ЦЕЛИКОМ (раньше первые 6000 слов — конец длинного оригинала не сверялся, 23.12.2026)
FACTS_PART_WORDS = 4000  # рерайта за один запрос
MAX_FACT_FIXES = 40
MAX_FACT_SPAN = 14  # предложений в одной правке: больше — это уже переписывание, а не правка
REVIEW_BUSY_WAIT = 3 * 60  # сервис перегружен — ждём недолго: проверка необязательна
REVIEW_SUB_TIMEOUT = 10 * 60  # Claude/Codex на проверку (ответ — короткий список правок)

_COMMON = """Ты — выпускающий редактор. Перед тобой текст для озвучки, его написала нейросеть по частям.
Задача — ДОТОШНО, фразу за фразой, найти ошибки по списку ниже и дать минимальные точечные правки. Пройди
текст целиком, не останавливайся на первых находках. Стиль не улучшай, текст не сокращай и не переписывай.
Нет ошибок — пустой список.

Что считать ошибкой:
{checks}
- повтор: тот же абзац или та же сцена рассказаны дважды подряд почти одинаково.
- слово, которое ИИ-диктор прочтёт с неверным ударением (КРИТИЧНО, одна такая ошибка портит весь ролик): омограф
  без однозначного контекста («дома», «замок», «стрелка», «мука», «стоит», «плачу», «узнаю», «полки», «белки»,
  «духи», «атлас», «вина», «село»…), редкое или книжное слово с неочевидным ударением, сокращение, инициалы, цифры.
  Замени на однозначный вариант (синоним или перестройка фразы), меняя как можно меньше (например «был дома» →
  «был у себя дома», «стрелка часов» → «указатель на часах»). Ударных знаков и «+» не ставь. Если программа
  ниже показала подозрительные места — проверь КАЖДОЕ: где ударение может прочитаться по-разному, дай правку.
  Сначала правь смысловые ошибки, потом это.

Призывы подписаться/лайкнуть/написать комментарий не трогай и не добавляй.
Острые, резкие, дерзкие формулировки не смягчай: правка не должна делать текст мягче, вежливее или нейтральнее.

{hook_task}
Ответь только JSON:
{{"fixes": [{{"find": "точная цитата из текста, 5–30 слов, скопирована символ в символ",
             "replace": "исправленный фрагмент", "why": "очень коротко"}}]{hook_fields}}}
Правок в этой части — не больше {maxfix}."""

# оценка и замена начала: внутри общей проверки или отдельным запросом подписки (решение владельца 10.12.2026:
# хук — Claude → Codex → встроенная, сам текст — встроенная средняя модель)
_HOOK_TASK = """{hook_style}
Оцени текущее начало по 10-балльной шкале. Если оценка ниже {good} — напиши новое начало ({hmin}–{hmax} слов)
на языке текста, с теми же именами и фактами; оно заменит показанный фрагмент НАЧАЛО и должно гладко перейти
в текст после него.
"""
# хук отдельно: исходник показан для сравнения силы. У «Рассказов» имена и обстановка рерайта другие — их не трогаем
_HOOK_SOURCE_NOTE = ("Имена, места, профессии и детали бери ТОЛЬКО из рерайта (начало и абзац после него); из исходника "
                     "бери силу и набор крючков, а не его имена и обстановку.\n")
_HOOK_FIELDS = ',\n "hook_score": число 1–10,\n "hook": "новое начало или пустая строка"'
_NO_HOOK = ("Силу хука (первые ~30 секунд) не оценивай и начало целиком не переписывай — его проверяют отдельно. "
            "Но ошибки по списку выше правь везде, в том числе в первых абзацах.\n")

_HOOK_ONLY = """Ты — редактор YouTube-роликов, отвечаешь за удержание в первые полминуты.
Перед тобой НАЧАЛО ИСХОДНИКА (ролик-донор, который уже набрал просмотры), НАЧАЛО РЕРАЙТА и абзац после него.
Острые, резкие, дерзкие формулировки не смягчай. Призывы подписаться не добавляй.

""" + _HOOK_TASK + _HOOK_SOURCE_NOTE + """
Ответь только JSON: {{"hook_score": число 1–10, "hook": "новое начало или пустая строка"}}"""
HOOK_SOURCE_WORDS = 450  # начало донора для сравнения: первые ~3 минуты, с запасом на все его крючки

_HOOK_STYLE = {
    "broll": """ХУК. Начало (первые 15–30 секунд, ~{hmin}–{hmax} слов) должно мощно цеплять: самый острый момент,
загадка, ставка или неожиданный факт ИМЕННО этой истории, чтобы слушатель захотел узнать, что дальше.
За первой сценой — два-три конкретных открытых вопроса и поворот или недосказанность в конце вступления.
Без приветствий, без «в этом видео», без призывов, без пересказа финала. Без затёртых шаблонов,
кочующих из рассказа в рассказ (требование подписать документы, нотариус, угроза выгнать из квартиры), если сюжет
не построен именно на этом: такой шаблонный хук оценивай не выше 6 и замени на хук из сути этой истории.""",
    "slides": (
        "ХУК документального ролика — первые ~30 секунд ({hmin}–{hmax} слов).\n"
        + SLIDES_HOOK_RULE
        + """\nПри проверке сравни начало с началом ИСХОДНИКА и оцени вместе с переходом к следующему абзацу.
Оцени в {good} или выше и оставь, если первая фраза — острый конкретный факт, в первых ~30 секундах звучат крючки
исходника (два-четыре конкретных вопроса, ставка или срок), главная разгадка не отдана, а вступление кончается
поворотом или недосказанностью. Начало, которое не острее и не провокационнее начала исходника, оценивай не выше 7.
Меняй хук, когда он слабее начала исходника, теряет его крючки или обещание
названия, долго подводит к теме, уходит в предысторию, обещает то, чего в рассказе нет, или содержит оговорки о
достоверности. В новом начале сохрани факты, которые нужны, чтобы понять следующий абзац. Не дублируй этот абзац."""
    ),
}
# слова начала: (минимум, максимум, сколько слов показываем как текущий хук, оценка «хватит»)
HOOK_PARAMS = {"broll": (HOOK_MIN_WORDS, HOOK_MAX_WORDS, OPENING_WORDS, HOOK_GOOD), "slides": (60, 110, 100, 9)}

_CHECKS = {
    "broll": """- путаница имён: один и тот же герой назван разными именами, имя одного героя отдано другому,
  перепутан пол героя (он/она, окончания), перепутаны родственные связи (сын ↔ внук, муж ↔ брат);
- противоречия сюжета: умерший герой снова действует без объяснения, возраст или годы скачут,
  событие из прошлого пересказано иначе, герой знает то, чего не мог знать;
- грубая бессмыслица: оборванная мысль, фраза не по смыслу, противоречие в соседних предложениях.""",
    "slides": """- грубые фактические ошибки: не та страна, столица, эпоха или век, перепутанные даты ключевых событий,
  известный человек назван не тем, кем был (профессия, страна, роль), перепутанные люди;
  правь только то, в чём уверен полностью; не уверен — не трогай (с исходником текст уже сверен отдельно);
- путаница имён и пола одного и того же человека в разных местах текста;
- оговорки о достоверности («в пересказе», «официально не подтверждено», «известно со
  слов», «не стану придумывать»), и любой намёк, что история вымышлена или сомнительна («инсценировка», «события
  воссозданы», «по мотивам», «совпадения случайны», «это лишь версия»): убери оговорку, остальное во фразе не меняй;
- грубая бессмыслица: оборванная мысль, противоречие в соседних предложениях.""",
}


@dataclass
class Review:
    text: str
    fixed: int = 0  # сколько правок применено
    hook: bool = False  # заменено начало
    hook_score: int = 0
    notes: list[str] = field(default_factory=list)

    def summary(self) -> str:
        parts = []
        if self.fixed:
            parts.append(f"исправлено мест: {self.fixed}")
        if self.hook:
            parts.append(f"усилен хук (было {self.hook_score}/10)")
        elif self.hook_score:
            parts.append(f"хук {self.hook_score}/10 — оставлен")
        return "Проверка рерайта: " + (", ".join(parts) if parts else "явных ошибок нет")


def opening(text: str, words: int = OPENING_WORDS) -> tuple[str, str]:
    """(начало ~words слов целыми предложениями, остальное)."""
    text = text.strip()
    pos = n = 0
    for s in re.split(r"(?<=[.!?…])\s+", text):
        if n >= words:
            break
        i = text.find(s, pos)
        if i < 0:
            break
        pos = i + len(s)
        n += len(s.split())
    return text[:pos].strip(), text[pos:].lstrip()


# слова, которые без «ё» всегда значат одно и то же: ИИ-диктор без «ё» читает их неверно («еще», «ее»)
_YO = {"еще": "ещё", "Еще": "Ещё", "ЕЩЕ": "ЕЩЁ", "ее": "её", "Ее": "Её", "ЕЕ": "ЕЁ"}
_YO_RE = re.compile(r"(?<![\w-])(" + "|".join(_YO) + r")(?![\w-])")


def fix_yo(text: str) -> tuple[str, int]:
    """«еще» → «ещё», «ее» → «её» (русский текст). → (текст, сколько замен)."""
    out, n = _YO_RE.subn(lambda m: _YO[m.group(1)], text)
    return out, n


_LATIN = re.compile(r"[A-Za-zÀ-ɏ]")
_CYRILLIC = re.compile(r"[А-Яа-яЁё]")
_TOKEN = re.compile(r"[\w'’-]+")
CYRILLIC_LANGS = ("ru", "uk")
MAX_FOREIGN = 80  # больше мест за раз не правим (текст явно испорчен — это уже не точечные правки)

_FOREIGN_SYSTEM = """Ты — корректор. В тексте для озвучки на {prep} языке затесались слова другого языка или алфавита — сбой нейросети
(например, «она dala ему» вместо «она дала ему», «znalazła», «knew»). Тебе дан список фрагментов с такими словами.
Для каждого исправь ТОЛЬКО чужое слово: замени его на правильное слово на {prep} языке в нужной по смыслу форме (род, число, падеж,
время); если это имя собственное — запиши его на {prep} языке. Больше в фрагменте ничего не меняй.
Ответь только JSON: {{"fixes": [{{"find": "фрагмент точно как в списке", "replace": "тот же фрагмент с исправленным словом"}}]}}"""


def foreign_tokens(text: str, language: str) -> list[str]:
    """Слова чужого алфавита в тексте: в русском/украинском — с латиницей, в остальных — с кириллицей.
    (Чужой язык той же латиницы — «dala» в польском тексте — так не найти; это забота проверки смысла.)"""
    bad = _LATIN if (language or "").split("-")[0].lower() in CYRILLIC_LANGS else _CYRILLIC
    return [t for t in _TOKEN.findall(text) if bad.search(t)]


def fix_foreign(story: str, *, language: str, llm, subs: list[tuple[str, str]] | None = None,
                cancel: CancelToken | None = None) -> tuple[str, int]:
    """Чужие слова в тексте («dala», «znalazła», «encontró» среди русских) → правильные слова языка рассказа
    точечными правками. Нет ключа/сбой — текст как был. → (текст, сколько мест исправлено)."""
    found = foreign_tokens(story, language)
    if not found:
        return story, 0
    from engine.rewrite.prompts import language_names

    prep = language_names(language)[1] or "языке рассказа"
    words = story.split()
    snippets: list[str] = []
    seen: set[str] = set()
    for i, w in enumerate(words):
        if w.strip(".,!?…«»\"'():;—-") and any(t in w for t in set(found)):
            frag = " ".join(words[max(0, i - 7):i + 8])
            if frag not in seen:
                seen.add(frag)
                snippets.append(frag)
        if len(snippets) >= MAX_FOREIGN:
            break
    log(f"Рерайт: в тексте {len(found)} слов чужого алфавита ({', '.join(sorted(set(found))[:8])}) — исправляю")
    system = _FOREIGN_SYSTEM.format(prep=prep)
    user = "ФРАГМЕНТЫ:\n" + "\n".join(f"- {sn}" for sn in snippets)
    raw = _ask(system, user, llm if (llm and llm[0]) else None, subs or [], cancel)
    if raw is None:
        log("Чужие слова не исправлены: проверка недоступна — они останутся в тексте")
        return story, 0
    text, n = story, 0
    for fx in (_parse(raw).get("fixes") or [])[:MAX_FOREIGN]:
        if not isinstance(fx, dict):
            continue
        new = apply_fix(text, str(fx.get("find") or ""), str(fx.get("replace") or ""))
        if new is not None:
            text, n = new, n + 1
    left = len(foreign_tokens(text, language))
    log(f"Рерайт: чужие слова — исправлено мест {n}, осталось слов {left}")
    return text, n


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def apply_fix(text: str, find: str, replace: str) -> str | None:
    """Точечная правка; цитата не найдена (нейросеть исказила) — None."""
    find, replace = find.strip(), replace.strip()
    if not find or find == replace or len(find.split()) < 2:
        return None
    if text.count(find) >= 1:
        return text.replace(find, replace, 1)
    # цитата с другими пробелами/переносами: ищем по словам
    pattern = r"\s+".join(re.escape(w) for w in find.split())
    m = re.search(pattern, text)
    if m:
        return text[: m.start()] + replace + text[m.end():]
    return None


# 10.12.2026 (правило владельца): факты проверяем, но в тексте ролика НИКОГДА не пишем, что история — слухи,
# пересказ или не подтверждена. Рерайт «Игорь Николаев» вставил ~30 таких оговорок — программа их находит.
_HEDGE_RE = re.compile(
    r"(?<!\w)(?:по\s+слухам|слух(?:и|ов|ам|ами|ах)|якобы|предположительно|"
    r"(?:официально\s+)?(?:никем\s+)?не\s+подтвержд\w*|неподтвержд\w*|"
    r"в\s+пересказ\w*|известн\w*\s+(?:лишь\s+|только\s+)?со\s+слов|со\s+слов\s+(?:людей|знакомых|источник\w*)|"
    r"по\s+словам\s+(?:людей|знакомых|источник\w*|очевидц\w*)|как\s+рассказывают|как\s+говорят|"
    r"не\s+стан(?:у|ем)\s+(?:придумывать|гадать|выдумывать|утверждать)|достоверно\s+не\s+известно|"
    r"информаци\w*\s+не\s+проверен\w*|не\s+проверен\w*\s+(?:данн|информац|сведени)\w*|"
    # 10.12.2026: и посыл «это вымысел/версия» (обложка Долиной вышла с «ИНСЦЕНИРОВКА»)
    r"инсценир\w*|(?:вымышлен|выдуман)\w*\s+(?:истори|сцен|событи|сюжет)\w*|"
    r"(?:истори|сцен|событи|сюжет)\w*\s+(?:вымышлен|выдуман|воссозда|реконструир)\w*|"
    r"по\s+мотивам|совпадени\w*\s+случайн\w*|художественн\w*\s+(?:вымысел|пересказ|версия|реконструкци\w*)|"
    r"(?:это\s+)?лишь\s+(?:одна\s+из\s+)?верси\w*)"
    r"(?!\w)",
    re.IGNORECASE,
)


def find_hedges(story: str, source: str = "", *, context: int = 7, limit: int = 40) -> list[str]:
    """Оговорки о достоверности в тексте: кусок фразы вокруг каждой. Оговорку, которая дословно есть в исходнике,
    не показываем (её мог сказать сам донор — смысл не трогаем)."""
    in_source = {m.group(0).lower() for m in _HEDGE_RE.finditer(source or "")}
    out: list[str] = []
    for m in _HEDGE_RE.finditer(story or ""):
        if m.group(0).lower() in in_source:
            continue
        before = story[:m.start()].split()[-context:]
        after = story[m.end():].split()[:context]
        out.append(f"«{m.group(0)}»: {' '.join(before + [m.group(0)] + after)}")
        if len(out) >= limit:
            break
    return out


def _hook_ok(hook: str, hmin: int = HOOK_MIN_WORDS, hmax: int = HOOK_MAX_WORDS) -> bool:
    n = len(hook.split())
    if not (hmin * 0.7 <= n <= hmax * 1.4):
        return False
    from engine.rewrite.cta import strip_cta

    _clean, removed = strip_cta(hook)
    return not removed


REVIEW_PART_WORDS = 2000  # текст проверяется частями: по одной части модель читает внимательнее (10.12.2026)


def _parts(story: str, size: int = REVIEW_PART_WORDS) -> list[str]:
    """Текст → части по абзацам примерно по size слов (абзац не режем)."""
    parts: list[str] = []
    cur: list[str] = []
    n = 0
    for para in story.split("\n\n"):
        cur.append(para)
        n += len(para.split())
        if n >= size:
            parts.append("\n\n".join(cur))
            cur, n = [], 0
    if cur:
        if parts and n < size // 3:  # короткий хвост — к последней части
            parts[-1] += "\n\n" + "\n\n".join(cur)
        else:
            parts.append("\n\n".join(cur))
    return parts


def review_story(
    story: str,
    *,
    section: str,
    llm: tuple[str, str, str] | None,
    source: str = "",
    cast: list[str] | None = None,
    cancel: CancelToken | None = None,
    subs: list[tuple[str, str]] | None = None,
    hook_subs: list[tuple[str, str]] | None = None,
    truth: str | None = None,
    title: str = "",
) -> Review:
    """Проверки (решение владельца 10.12.2026; для стоков первой идёт сверка фактов со всем исходником):
    1) текст — встроенной нейросетью, частями по REVIEW_PART_WORDS слов, с полными размышлениями: имена, факты,
       повторы, ударения и оговорки (последние два списка находит программа и отдаёт ей);
    2) хук — отдельным коротким запросом: подписки hook_subs по порядку (Claude → Codex), не смогли — встроенная.
    truth — факты донора в рерайте заменены настоящими: сверяем с этими фактами («» — сверять не с чем), а не с донором, иначе
    проверка вернула бы его выдумки. Списанное ищем всё равно у донора.
    subs — подписки для текста, только если ключа встроенной нет. Без ключа и подписок или при сбое — текст как был."""
    has_llm = bool(llm and llm[0])
    hook_chain = subs if hook_subs is None else hook_subs
    if (not has_llm and not subs and not hook_chain) or len(story.split()) < 200:
        return Review(story)
    rv = Review(story)
    text = story
    donor, source = source, source if truth is None else truth
    if (has_llm or subs) and section == "slides" and source.strip():
        text = _review_facts(text, rv, llm=llm if has_llm else None, subs=[] if has_llm else (subs or []), source=source,
                             cancel=cancel)
    if (has_llm or subs) and donor.strip():
        text = _review_copied(text, rv, llm=llm if has_llm else None, subs=[] if has_llm else (subs or []), source=donor,
                              cancel=cancel)
    if has_llm or subs:
        text = _review_text(text, rv, section=section, llm=llm if has_llm else None, subs=[] if has_llm else (subs or []),
                            source=source, cast=cast, cancel=cancel)
    text = _review_hook(text, rv, section=section, llm=llm if has_llm else None, subs=hook_chain or [],
                        source=source, cancel=cancel, title=title)
    rv.text = text.strip()
    log(rv.summary() + (f" ({'; '.join(n for n in rv.notes if n)})" if rv.notes else ""))
    return rv


_FACTS = """Ты — редактор отдела проверки фактов. ИСХОДНИК — текст документального ролика о реальных людях и событиях, РЕРАЙТ — наш
авторский пересказ. Предложения рерайта пронумерованы. Сверь КАЖДОЕ конкретное утверждение рерайта с исходником.

Ошибка — это:
1. ПРОТИВОРЕЧИЕ: в исходнике иначе (не виделись до смерти ↔ помирились; узнал впервые ↔ давно знал; другое число, место,
   порядок событий, другой человек сказал или сделал).
2. ВЫДУМКА о реальных людях: событие, встреча, звонок, реплика, свидетель, знакомый, предмет, число или поступок, которых нет
   в исходнике и которые не являются твёрдо и широко известным фактом.
3. Мысль, чувство или мотив героя, поданные как факт, когда исходник говорит другое или о них молчит и это меняет смысл.
НЕ ошибка: другие слова, образы, сравнения, порядок подачи, острые формулировки, вопросы зрителю, выводы автора, объяснение
эпохи, общеизвестные факты; исправление явной ошибки исходника или автоматической расшифровки (имена, даты, термины).

Каждую ошибку исправь: дай новый текст вместо предложений с «from» по «to». Противоречие — напиши, как в исходнике.
Выдумку замени подходящей к этому месту подробностью ИЗ ИСХОДНИКА, которой в рерайте ещё нет, или авторским объяснением
причин и последствий, близким по длине; нечем заменить — сократи, а лишнее предложение убери (пустая строка).
Новый текст гладко стыкуется с соседними предложениями, того же накала и стиля, числа словами. Не смягчай и НИКОГДА не пиши,
что сведения не подтверждены, неизвестны или рассказаны с чьих-то слов. На то, что ты убрал, не должно остаться ссылок в других
предложениях — исправь и их. Правка — не длиннее {span} предложений подряд. Ошибок нет — пустой список.
Ответь только JSON: {{"fixes": [{{"from": 12, "to": 13, "text": "новый текст", "why": "очень коротко"}}]}}, правок не больше {maxfix},
сначала самые грубые."""

_SENTENCE = re.compile(r"[^\n]*?[.!?…]+[»\")]*(?=\s|$)|[^\n]+")


def _review_facts(story: str, rv: Review, *, llm, subs, source: str, cancel) -> str:
    """Стоки: рерайт против ВСЕГО исходника — противоречия и выдумки. Предложения под номерами: правка указывает номера,
    а не цитирует (ответ короче, и цитату не исказить). Исходник — в начале запроса: второй раз сервис берёт его из кеша."""
    system = _FACTS.format(span=MAX_FACT_SPAN, maxfix=MAX_FACT_FIXES)
    parts, n = _parts(story, FACTS_PART_WORDS), 0
    for i, part in enumerate(parts):
        spans = [m.span() for m in _SENTENCE.finditer(part) if m.group().strip()]
        listed = "\n".join(f"{k}. {part[a:b].strip()}" for k, (a, b) in enumerate(spans, 1))
        raw = _ask(system, f"ИСХОДНИК:\n{source}\n\nРЕРАЙТ, ЧАСТЬ {i + 1} ИЗ {len(parts)}:\n{listed}", llm, subs, cancel,
                   label="rewrite_facts")
        if raw is None:
            rv.notes.append("сверка фактов с исходником пропущена")
            continue
        parts[i], done = _apply_numbered(part, spans, _parse(raw).get("fixes") or [])
        n += done
    if n:
        rv.fixed += n
        log(f"Рерайт: сверил факты с исходником — исправлено мест: {n}")
    return "\n\n".join(parts)


COPY_RUN = 6  # столько слов подряд, как в исходнике, — уже списано
COPY_SHARE = 0.5  # списана такая доля предложения — пересказываем его заново
MAX_COPIED = 60  # предложений за один запрос; больше — следующим запросом

_COPIED = """Ты — автор документальных текстов. Предложения с пометкой [СПИСАНО] почти дословно взяты из чужого текста. Перескажи КАЖДОЕ
из них по-своему: другой строй фразы, другие слова, другой заход — чтобы ни пяти слов подряд не совпадало с прежним. Смысл,
имена, числа, даты и отношения людей не меняй, новых фактов не добавляй, остроту не смягчай, длина близкая. Фраза живая,
естественная для языка текста, для чтения вслух, и гладко стыкуется с соседними. Предложения без пометки даны для связи, их не меняй.
Ответь только JSON: {"fixes": [{"from": 12, "text": "новый текст предложения"}]}"""


def copied_sentences(sentences: list[str], source: str) -> list[int]:
    """Номера (с 1) предложений, списанных из исходника. Считает программа, без нейросети; прямые реплики — не в счёт."""
    def words(t: str) -> list[str]:
        return re.findall(r"\w+", t.lower())

    src = words(source)
    grams = {tuple(src[i:i + COPY_RUN]) for i in range(len(src) - COPY_RUN + 1)}
    out = []
    for k, sent in enumerate(sentences, 1):
        w = words(sent)
        if re.search(r'[«„“"]', sent) or sent.lstrip().startswith(("—", "–")) or len(w) < COPY_RUN:  # реплика на любом языке
            continue
        hit = [False] * len(w)
        for i in range(len(w) - COPY_RUN + 1):
            if tuple(w[i:i + COPY_RUN]) in grams:
                hit[i:i + COPY_RUN] = [True] * COPY_RUN
        if sum(hit) >= len(w) * COPY_SHARE:
            out.append(k)
    return out


def _review_copied(story: str, rv: Review, *, llm, subs, source: str, cancel) -> str:
    """Списанные у донора предложения → пересказ своими словами. Уходят только они и соседние; списанного нет — без запроса."""
    parts, n, found = _parts(story, FACTS_PART_WORDS), 0, 0
    for i, part in enumerate(parts):
        spans = [m.span() for m in _SENTENCE.finditer(part) if m.group().strip()]
        sents = [part[a:b].strip() for a, b in spans]
        bad, fixes = copied_sentences(sents, source), []
        found += len(bad)
        for at in range(0, len(bad), MAX_COPIED):
            marked = set(bad[at:at + MAX_COPIED])
            near = sorted({k + d for k in marked for d in (-1, 0, 1) if 1 <= k + d <= len(sents)})
            listed = "\n".join(f"{k}. {'[СПИСАНО] ' if k in marked else ''}{sents[k - 1]}" for k in near)
            raw = _ask(_COPIED, f"ПРЕДЛОЖЕНИЯ:\n{listed}", llm, subs, cancel, label="rewrite_copied")
            if raw is None:
                rv.notes.append("пересказ списанных фраз пропущен")
                continue
            fixes += [{"from": fx["from"], "text": fx["text"]} for fx in _parse(raw).get("fixes") or []
                      if isinstance(fx, dict) and fx.get("from") in marked and str(fx.get("text") or "").strip()]
        if not fixes:
            continue
        parts[i], done = _apply_numbered(part, spans, fixes, len(fixes))
        n += done
    if found:
        rv.fixed += n
        log(f"Рерайт: фраз, списанных у донора, — {found}, пересказано своими словами: {n}")
    return "\n\n".join(parts)


def _apply_numbered(text: str, spans: list[tuple[int, int]], fixes: list, limit: int = MAX_FACT_FIXES) -> tuple[str, int]:
    """Правки по номерам предложений, с конца к началу; перекрывающиеся и слишком длинные пропускаются."""
    good: list[tuple[int, int, str]] = []
    for fx in fixes[:limit]:
        try:
            a, b, new = int(fx["from"]), int(fx.get("to") or fx["from"]), " ".join(str(fx.get("text") or "").split())
        except (TypeError, ValueError, KeyError, AttributeError):
            continue
        if 1 <= a <= b <= len(spans) and b - a < MAX_FACT_SPAN and all(b < x or a > y for x, y, _ in good):
            good.append((a, b, new))
    for a, b, new in sorted(good, reverse=True):
        lo, hi = spans[a - 1][0], spans[b - 1][1]
        text = text[:lo] + (new if not new or text[lo:lo + 1] != " " else " " + new) + text[hi:]
    text = re.sub(r"[ \t]{2,}", " ", re.sub(r"\n{3,}", "\n\n", text))
    return text.strip(), len(good)


def _review_text(story: str, rv: Review, *, section: str, llm, subs, source: str, cast, cancel) -> str:
    """Точечные правки по частям текста. Начало здесь не оценивается — у него своя проверка."""
    from engine.rewrite.pronunciation import find_risky

    system = _COMMON.format(checks=_CHECKS.get(section, _CHECKS["broll"]), maxfix=MAX_FIXES, hook_task=_NO_HOOK,
                            hook_fields="")
    common = ""
    if cast:
        common += "ГЕРОИ ПО ПЛАНУ (имена должны совпадать везде):\n" + "\n".join(f"- {c}" for c in cast[:20]) + "\n\n"
    text = story
    parts = _parts(story)
    asked = 0
    for i, part in enumerate(parts, 1):
        user = common
        # «слухи» в «Рассказах» — часть сюжета (вымысел), а не оговорка: ищем только в документальных стоках
        hedges = find_hedges(part, source) if section == "slides" else []
        if hedges:
            user += ("ОГОВОРКИ О ДОСТОВЕРНОСТИ (нашла программа; в тексте их быть не должно — убери КАЖДУЮ, остальное "
                     "во фразе не меняй, факты подавай утвердительно):\n" + "\n".join(f"- {h}" for h in hedges) + "\n\n")
        risky = find_risky(part)
        if risky:
            user += ("ПОДОЗРИТЕЛЬНЫЕ ПО УДАРЕНИЮ МЕСТА (нашла программа; в каждом реши, прочтётся ли слово однозначно, "
                     "и если нет — исправь):\n" + "\n".join(f"- {r}" for r in risky) + "\n\n")
        where = f"ЧАСТЬ {i} ИЗ {len(parts)}" if len(parts) > 1 else "ТЕКСТ ЦЕЛИКОМ"
        user += (f"{where} (проверь её медленно, фразу за фразой; правки — только цитатами из этой части):\n{part}")
        raw = _ask(system, user, llm, subs, cancel)
        if raw is None:
            continue
        asked += 1
        for fx in (_parse(raw).get("fixes") or [])[:MAX_FIXES]:
            if not isinstance(fx, dict):
                continue
            new = apply_fix(text, str(fx.get("find") or ""), str(fx.get("replace") or ""))
            if new is None:
                continue
            text = new
            rv.fixed += 1
            rv.notes.append(str(fx.get("why") or "").strip()[:120])
    if not asked:
        rv.notes.append("проверка пропущена")
    return text


def _review_hook(text: str, rv: Review, *, section: str, llm, subs, source: str, cancel, title: str = "") -> str:
    """Начало против начала донора: оценка и, если слабее нужного, новое начало."""
    if not llm and not subs:
        return text
    hmin, hmax, head_words, good = HOOK_PARAMS.get(section, HOOK_PARAMS["broll"])
    head, rest = opening(text, head_words)
    style = _HOOK_STYLE.get(section, _HOOK_STYLE["broll"]).format(hmin=hmin, hmax=hmax, good=good)
    system = _HOOK_ONLY.format(hook_style=style, good=good, hmin=hmin, hmax=hmax)
    nxt = rest.split("\n\n")[0] if rest else ""
    user = f"НАЗВАНИЕ ИСХОДНИКА: «{title}»\n\n" if title.strip() else ""
    if section == "slides" and not re.search(r"[?¿？؟]", head):  # считает программа: нейросеть это место пропускает
        user += ("В НАЧАЛЕ РЕРАЙТА НЕТ НИ ОДНОГО ВОПРОСА ЗРИТЕЛЮ — оценка не выше 7: в новом начале задай два-три интригующих "
                 "вопроса, ответы на которые есть в этой истории.\n\n")
    if source.strip():
        user += f"НАЧАЛО ИСХОДНИКА:\n{' '.join(source.split()[:HOOK_SOURCE_WORDS])}\n\n"
    user += f"НАЧАЛО (текущий хук рерайта):\n{head}\n\nАБЗАЦ ПОСЛЕ НАЧАЛА:\n{nxt}"
    raw = _ask(system, user, llm, subs, cancel, label="rewrite_hook", what="проверка хука")
    if raw is None:
        return text
    data = _parse(raw)
    try:
        rv.hook_score = int(float(data.get("hook_score") or 0))
    except (TypeError, ValueError):
        rv.hook_score = 0
    hook = _norm(str(data.get("hook") or ""))
    if hook and rv.hook_score < good and _hook_ok(hook, hmin, hmax):
        # хук — отдельным абзацем, сразу после вступления канала (если оно есть)
        rv.hook = True
        return f"{hook}\n\n{rest}"
    return text


def _ask(system: str, user: str, llm, subs: list[tuple[str, str]], cancel: CancelToken | None, *,
         label: str = "rewrite_review", what: str = "проверка рерайта") -> str | None:
    """Подписки по порядку, потом встроенная нейросеть. → ответ; None — никто не смог (текст остаётся как был)."""
    from engine.core import switches

    prev, why = "", ""
    if subs:
        from engine.rewrite.engines import RewriteError, run_sub

        prompt = (f"{system}\n\n=====\n\n{user}\n\n=====\nОтветь строго JSON в формате, который требуется выше, "
                  "без пояснений и без markdown-обёртки.")
        for engine, model in subs:
            if prev:
                switches.report(what, prev, engine, why)
            try:
                return run_sub(engine, prompt, model=model, cancel=cancel, timeout=REVIEW_SUB_TIMEOUT)
            except RewriteError as exc:
                if cancel is not None:
                    cancel.check()
                prev, why = engine, str(exc).splitlines()[0][:160]
                log(f"{what.capitalize()}: {switches.name(engine)} не смог ({why})")
    if not llm:
        log(f"{what.capitalize()} не получилась — текст оставляю как есть")
        return None
    if prev:
        switches.report(what, prev, "llm", why)
    from engine.slides.llm_client import LLMClient

    key, base, model = llm
    client = LLMClient(key, model, base)
    client.busy_wait = REVIEW_BUSY_WAIT
    if cancel is not None:
        cancel.register(client)
    try:
        return client.complete(label=label, system=system, user=user)
    except Exception as exc:
        if cancel is not None:
            cancel.check()
        log(f"{what.capitalize()} не получилась ({str(exc)[:160]}) — текст оставляю как есть")
        return None
    finally:
        client.close()


_parse = json_dict
