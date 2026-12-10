"""Слова-оговорки («слухи», «домыслы», «якобы»…): в названиях и надписях обложек их быть не должно никогда.

Правило пользователя (06.12.2026, обложка «СЛУХИ ОБ ОРГИЯХ В ОСТАНКИНО»): при переделке названий и обложек
нейросеть сама добавляла такие слова к тексту донора. Запрет двойной: в промптах (cover_prompts.NO_HEDGE_RU) и
проверка результата здесь — найденное переписывается, а не доходит до ролика.
"""
from __future__ import annotations

import re

# основы слов-оговорок на русском, украинском и самых частых языках каналов; граница слова — чтобы не задеть
# «слух» (слух = hearing) и «слушатели»; одиночное «слух» не трогаем, только слухи/по слухам
_WORDS = (
    r"слух(?:и|ов|ам|ами|ах)", r"по\s+слухам", r"домысл\w*", r"сплетн\w*", r"якобы", r"предположительно",
    r"предполагаем\w*", r"неподтвержд\w*", r"поговаривают", r"ходят\s+слухи", r"догадк\w*",
    r"чутк\w*", r"плітк\w*", r"нібито", r"припущен\w*",
    r"rumou?rs?", r"allegedly", r"alleged", r"speculations?", r"gossip", r"hearsay", r"supposedly", r"reportedly",
    r"zvonur\w*", r"presupus\w*", r"se\s+spune",
    r"rumores?", r"supuestamente", r"presuntamente", r"boatos", r"gerüchte\w*", r"angeblich", r"rumeurs?",
    r"prétendument", r"voci\s+di", r"presumibilmente",
    # 10.12.2026: не только слова, а посыл — «возможно», «по версии», «что известно» тоже ставят историю под сомнение
    r"возможн(?:о|ый|ая|ое|ые|ого|ой|ую)", r"по\s+версии", r"по\s+мнению", r"неофициальн\w*", r"что\s+известно",
    r"по\s+мотивам", r"possibly", r"unconfirmed", r"unverified",
)
# пометки «это вымысел» (правило пользователя 10.12.2026: на обложке про Долину нейросеть сама дописала
# «ИНСЦЕНИРОВКА / ВЫМЫШЛЕННАЯ СЦЕНА» — смысл превью перевернулся). Такая строка выкидывается целиком,
# а в промпте генератора — целое предложение
_FICTION = (
    r"инсценир\w*", r"вымышлен\w*", r"вымысл\w*", r"вымысел", r"выдуман\w*", r"выдумк\w*", r"реконструкц\w*",
    r"постановочн\w*", r"иллюстративн\w*", r"не\s+реальн\w*", r"інсцен\w*", r"вигадан\w*", r"вигадк\w*",
    r"dramati[sz]\w*", r"staged", r"fictional\w*", r"fiction", r"fictitious", r"re-?enact\w*", r"recreation",
    r"not\s+real", r"disclaimer\w*", r"disclosure\w*", r"for\s+illustration\w*", r"illustrative\s+purposes",
    r"ficțiun\w*", r"fictiv\w*", r"ficticio\w*", r"ficción", r"dramatización", r"escenificaci\w*",
    r"inszenier\w*", r"fiktiv\w*", r"fictif\w*", r"reconstitution",
)
_FICTION_RE = re.compile(r"(?<!\w)(?:" + "|".join(_FICTION) + r")(?!\w)", re.IGNORECASE)
_RE = re.compile(r"(?<!\w)(?:" + "|".join(_WORDS + _FICTION) + r")(?!\w)", re.IGNORECASE)
# «слухи об оргиях» → после слова-оговорки обычно идёт предлог, он без слова повисает
_TAIL = re.compile(r"(?<!\w)(?:об|о|про|вокруг|насчёт|что)(?!\w)", re.IGNORECASE)


def found(text: str | list[str] | None) -> list[str]:
    """Какие слова-оговорки есть в тексте (строке или списке строк): уникальные, в порядке появления."""
    if isinstance(text, (list, tuple)):
        text = "\n".join(str(x) for x in text)
    seen: list[str] = []
    for m in _RE.finditer(str(text or "")):
        w = " ".join(m.group(0).lower().split())
        if w not in seen:
            seen.append(w)
    return seen


def fiction(text: str | list[str] | None) -> bool:
    """Есть ли пометка «это вымысел/инсценировка/реконструкция» (на любом из частых языков)."""
    if isinstance(text, (list, tuple)):
        text = "\n".join(str(x) for x in text)
    return bool(_FICTION_RE.search(str(text or "")))


def drop_fiction(prompt: str) -> str:
    """Промпт генератора без предложений, где сцену велят подать как вымысел, инсценировку, с пометкой-оговоркой
    («Present the escort sequence explicitly as fiction, with a prominent Russian disclosure.»)."""
    parts = re.split(r"(?<=[.!?])\s+|\n", str(prompt or ""))
    seps = re.findall(r"(?<=[.!?])\s+|\n", str(prompt or ""))
    out = []
    for k, part in enumerate(parts):
        if not fiction(part):
            out.append(part + (seps[k] if k < len(seps) else ""))
    return "".join(out).strip()


def strip(text: str) -> str:
    """Запасной вариант, когда нейросеть не справилась: слово-оговорка и предлог после него вырезаются
    («слухи об оргиях» → «оргиях»…) — читается хуже, но оговорки на ролике нет. Строка-пометка «вымысел» —
    выкидывается целиком (без неё смысл не теряется, а «СЦЕНА» без «ВЫМЫШЛЕННАЯ» бессмысленна)."""
    if fiction(text):
        return ""
    out, pos = [], 0
    s = str(text or "")
    for m in _RE.finditer(s):
        out.append(s[pos:m.start()])
        pos = m.end()
        ws = pos + len(s[pos:]) - len(s[pos:].lstrip())
        t = _TAIL.match(s, ws)
        if t:
            pos = t.end()
    out.append(s[pos:])
    return re.sub(r"[ \t]{2,}", " ", "".join(out)).strip(" \t-—:,;")
