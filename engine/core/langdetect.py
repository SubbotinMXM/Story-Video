"""Язык текста по частым словам — для языков, на которые переводим ролики.

Нужен до распознавания речи: чтобы не заказывать перевод на тот же язык,
на котором написан рассказ (это стоило бы денег и дало бы второй такой же ролик).
"""

from __future__ import annotations

import re
from collections import Counter

# служебные слова, которые почти не встречаются в других языках списка
_STOP: dict[str, frozenset[str]] = {
    "ru": frozenset("и в не на что он она они я с как это его но по из за от был была было так же уже только".split()),
    "en": frozenset("the and of to is was that it with for his her they he she had have this from were".split()),
    "es": frozenset("el los las del que y es por una con para se su lo como pero más fue era muy".split()),
    "de": frozenset("der die und das ist nicht ein eine ich sie mit auf den dem war sich auch es zu".split()),
    "fr": frozenset("le la les et est une des du que qui dans pour pas sur il elle était avec au".split()),
    "pl": frozenset("i w nie na się że to jest z do jak ale był była od po tak już jego".split()),
    "it": frozenset("il la di che è e per una non sono con gli della nel ma come anche era più".split()),
    "ro": frozenset("și în nu la că este cu pe un o din care era sau mai de lui ei fost".split()),
}

_WORD = re.compile(r"[^\W\d_]+(?:['’][^\W\d_]+)?", re.UNICODE)
_CYRILLIC = re.compile(r"[а-яё]")


def detect_language(text: str) -> str | None:
    """Код языка (ru, en, es, de, fr, pl, it, ro) или None, если уверенности нет."""
    words = [w.lower() for w in _WORD.findall(text or "")][:5000]
    if len(words) < 5:
        return None
    if sum(1 for w in words if _CYRILLIC.search(w)) > len(words) / 2:
        # кириллица: русский, если это не украинский/болгарский и т.п.
        hits = sum(1 for w in words if w in _STOP["ru"])
        return "ru" if hits >= max(2, len(words) * 0.04) else None
    score: Counter[str] = Counter()
    for w in words:
        for lang, stop in _STOP.items():
            if lang != "ru" and w in stop:
                score[lang] += 1
    if not score:
        return None
    (best, n), *rest = score.most_common(2) + [("", 0)]
    second = rest[0][1]
    if n < max(2, len(words) * 0.04) or n < second * 1.3:
        return None
    return best


# ---------- язык названий роликов канала (поиск ниш) ----------
# Названия короткие и часто без служебных слов, поэтому кроме стоп-слов считаем и буквы, характерные для языка.
# Ошибиться в «неизвестно» не страшно (дальше язык проверит нейросеть), а вот «уверенно не тот язык» — это отсев.

_TITLE_STOP: dict[str, frozenset[str]] = {
    **{k: v for k, v in _STOP.items() if k != "ru"},
    "en": _STOP["en"] | frozenset("how why what who when you your my life story true truth secret secrets final last "
                                  "days years never about their wife husband mother father after before".split()),
    "es": _STOP["es"] | frozenset("la un al qué así sin sus entre cuando también".split()),
    "pt": frozenset("o os as do da dos das que e é um uma com para se seu sua como mas mais foi era muito não "
                    "nos nas pelo pela".split()),
    "tr": frozenset("bir ve bu da de için ne ile çok daha gibi ama ben sen o mi mı değil var yok".split()),
    "nl": frozenset("de het een en van is dat niet te zijn op voor met als ze hij zij ook maar aan dit".split()),
}
_MARKS: dict[str, str] = {"pl": "ąęłńśźżć", "ro": "ășț", "tr": "ığş", "pt": "ãõ", "es": "ñ¿¡", "de": "ßä", "fr": "œèêùû",
                          "it": "ìò"}
_UK_ONLY, _RU_ONLY = "іїєґ", "ыэъё"
_UK_STOP = frozenset("та що це як із від для або які його їх він вона вони був була було але".split())
_RU_STOP = _STOP["ru"]
# письменности, на которых нет ни одного из наших языков поиска
_OTHER_SCRIPT = re.compile("[Ͱ-Ͽ֐-ۿऀ-ॿ฀-๿぀-ヿ一-鿿가-힯]")


def title_language(text: str) -> str | None:
    """Язык по названиям роликов: код (ru, uk, en, es, pt, de, fr, it, pl, ro, tr, nl), «other» — язык не из наших
    (арабский, китайский…), None — уверенности нет."""
    low = (text or "").lower()
    letters = [ch for ch in low if ch.isalpha()]
    if len(letters) < 12:
        return None
    if len(_OTHER_SCRIPT.findall(low)) > len(letters) / 2:
        return "other"
    words = [w for w in _WORD.findall(low)][:600]
    if sum(1 for ch in letters if "а" <= ch <= "я" or ch in "ёіїєґ") > len(letters) / 2:
        uk, ru = sum(low.count(c) for c in _UK_ONLY), sum(low.count(c) for c in _RU_ONLY)
        if uk or ru:
            return "uk" if uk > ru else "ru" if ru > uk else None
        u, r = sum(1 for w in words if w in _UK_STOP), sum(1 for w in words if w in _RU_STOP)
        return "uk" if u > r else "ru" if r >= 2 and r > u else None
    score: Counter[str] = Counter()
    for w in words:
        for lang, stop in _TITLE_STOP.items():
            if w in stop:
                score[lang] += 1
    for lang, marks in _MARKS.items():
        score[lang] += sum(low.count(c) for c in marks)
    if not score:
        return None
    (best, n), *rest = score.most_common(2) + [("", 0)]
    if n < 3 or n < rest[0][1] * 1.5:
        return None
    return best
