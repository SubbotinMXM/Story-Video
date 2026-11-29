"""Что можно вставить в поля «Исходник»: ссылки на ролики, ссылки на каналы, готовый текст.
Поля не должны путаться: сплошной текст в поле каналов или ссылки в поле текста — ошибка, а не молчаливый запуск
(случай: рассказ вставили в поле каналов, и программа переписывала его вместо роликов с канала).
Те же правила — в web/src/lib/sourceInput.ts."""

from __future__ import annotations

import re

_URL = re.compile(r"^(?:https?://)?(?:www\.|m\.|music\.)?(youtube\.com|youtu\.be)(/[^?#]*)?(\?[^#]*)?", re.I)
_ID = re.compile(r"^[\w-]{11}$")
_SPLIT = re.compile(r"[\s,]+")


def tokens(text: str) -> list[str]:
    return [t for t in _SPLIT.split(text or "") if t]


def classify(token: str) -> str:
    """video | channel | playlist | other (любое слово текста)."""
    t = (token or "").strip()
    if re.fullmatch(r"@[^\s/@]{2,}", t):
        return "channel"
    m = _URL.match(t)
    if not m:
        return "other"
    host, path, query = m.group(1).lower(), m.group(2) or "", m.group(3) or ""
    parts = [p for p in path.split("/") if p]
    if host == "youtu.be":
        return "video" if parts and _ID.match(parts[0]) else "other"
    if not parts:
        return "other"
    head = parts[0]
    if head.startswith("@") and len(head) > 1:
        return "channel"
    if head in ("channel", "c", "user") and len(parts) > 1:
        return "channel"
    if head == "watch":
        return "video" if re.search(r"(?:^|[?&])v=[\w-]{11}", query) else "other"
    if head in ("shorts", "live", "embed", "v") and len(parts) > 1 and _ID.match(parts[1]):
        return "video"
    if head == "playlist":
        return "playlist"
    return "other"


def _short(s: str) -> str:
    return s if len(s) <= 40 else s[:37] + "…"


def check_links(text: str, want: str) -> tuple[list[str], str]:
    """Поле ссылок: want — video | channel. → (верные ссылки, ошибка или пусто).
    Любое «чужое» слово — ошибка: поле принимает только ссылки нужного вида."""
    good: list[str] = []
    bad: dict[str, list[str]] = {}
    for tok in tokens(text):
        kind = classify(tok)
        if kind == want:
            good.append(tok)
        else:
            bad.setdefault(kind, []).append(tok)
    if not bad:
        return good, ""
    place = "Ссылки на ролики" if want == "video" else "Ссылки на каналы"
    if "other" in bad:
        return good, (f"Здесь только ссылки, а не текст: «{_short(bad['other'][0])}» — не ссылка YouTube. "
                      "Готовый текст вставляют в «Текст».")
    other_place = "Ссылки на каналы" if want == "video" else "Ссылки на ролики"
    first = next(iter(bad.values()))[0]
    if "playlist" in bad:
        return good, f"«{_short(bad['playlist'][0])}» — плейлист; нужна ссылка на {'ролик' if want == 'video' else 'канал'}."
    return good, (f"«{_short(first)}» — ссылка на {'канал' if want == 'video' else 'ролик'}, а в «{place}» нужны "
                  f"ссылки на {'ролики' if want == 'video' else 'каналы'}. Для неё — вариант «{other_place}».")


def links_only(text: str) -> bool:
    """Весь «текст» — только ссылки/@имена: это не рассказ, а список ссылок в чужом поле."""
    toks = tokens(text)
    return bool(toks) and len(toks) <= 200 and all(classify(t) != "other" or t.lower().startswith(("http://", "https://"))
                                                   for t in toks)
