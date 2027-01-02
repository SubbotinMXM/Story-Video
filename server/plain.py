"""Ошибки для человека: всё, что программа показывает, — на понятном русском.

Ошибки приходят отовсюду: сеть, Python, браузер, ffmpeg, чужие сервисы — на английском и с кусками кода. Переводим их
в одном месте, на выходе к интерфейсу (ответы сервера и события), а не в сотнях мест, где они возникают. Задачи, повторы
и диагностика работают с исходным текстом, он же целиком остаётся в файле журнала data/app.log — по нему разбираем сбой.
"""

from __future__ import annotations

import re
from typing import Any

from fastapi.responses import JSONResponse

UNKNOWN = "внутренний сбой программы, подробности записаны в файл журнала"

# технический текст → что это значит (первое совпадение; смотрим на весь английский кусок)
_MEANING: tuple[tuple[str, str], ...] = (
    (r"nodename nor servname|name or service not known|getaddrinfo|ERR_NAME_NOT_RESOLVED|could not resolve", "нет связи с интернетом: адрес сайта не находится"),
    (r"ERR_INTERNET_DISCONNECTED|network is unreachable|no route to host", "нет интернета"),
    (r"ERR_PROXY|ERR_TUNNEL|proxy", "прокси не отвечает"),
    (r"no space left", "на диске нет места"),
    (r"permission denied|operation not permitted|PermissionError", "нет доступа к файлу или папке"),
    (r"no such file|FileNotFound", "файл не найден"),
    (r"insufficient|payment required|CODE402\b", "на счёте сервиса закончились деньги"),
    (r"invalid.{0,3}api.?key|incorrect api key|unauthorized|CODE401\b", "ключ доступа к сервису не подошёл"),
    (r"quota|rate.?limit|too many requests|queue_full|concurrency|CODE429\b", "сервис временно ограничил число запросов"),
    (r"upload limit", "YouTube временно ограничил число загрузок"),
    (r"requested format", "YouTube не отдал видео в нужном качестве"),
    (r"private video|video unavailable|has been removed|not available", "ролик недоступен: скрыт, удалён или закрыт для этой страны"),
    (r"sign in to confirm|not a bot", "YouTube просит подтвердить, что вы не робот"),
    (r"forbidden|CODE403\b", "сервис отказал в доступе"),
    (r"CODE404\b|not found", "страница или файл на сервере не найдены"),
    (r"target.{0,30}closed|browser.{0,30}closed|page crashed|has been closed", "браузер закрылся во время работы"),
    (r"time[d ]{0,2}.?out|timeout", "сервис не ответил вовремя"),
    (r"ssl|handshake|EOF occurred|certificate", "защищённое соединение оборвалось"),
    (r"ERR_[A-Z_]+|connect|connection|disconnected|transport|RemoteProtocol|broken pipe|unable to download", "связь с сервисом оборвалась"),
    (r"ffmpeg|ffprobe|codec|moov atom", "не удалось обработать видео или звук"),
    (r"out of memory|MemoryError|cannot allocate", "не хватило оперативной памяти"),
    (r"bad gateway|service unavailable|internal server error|overloaded|unavailable|CODE5\d\d\b", "сервис временно не работает"),
    (r"invalid.?request|BadRequest|bad request|unprocessable|CODE4\d\d\b", "сервис не принял запрос"),
)
# CODE — номер ответа сервера: «Error code: 400», «HTTP 502»; просто число (строка кода, размер) — не он
_CODE = r"(?:code|http|status|api|server error|client error)\W{0,12}"
_MEANING_RE = tuple((re.compile(p.replace("CODE", _CODE), re.I), ru) for p, ru in _MEANING)

_CYR = re.compile(r"[А-Яа-яЁё]")
_LATIN = re.compile(r"[A-Za-z]{3}")
_CLASS = re.compile(r"\b(?:[a-z_]\w*\.)*[A-Z]\w*(?:Error|Exception|Timeout|Warning|Closed|Interrupt)\b:?\s*")
# приметы технического текста: без них английские слова — это имена, названия и кнопки, их не трогаем
_TECH = re.compile(
    r"\w+(?:Error|Exception|Timeout)\b|\bERROR\b|net::|\bErrno\b|\bHTTP/?[\d. ]*\d{3}\b|Error code|Traceback|Page\.\w+|Locator\.|"
    r"\b(?:failed|unable to|timed out|timeout|unavailable|refused|cannot|could not|not found|unexpected|invalid|denied|"
    r"expected|exceeded|exit status|queue_full|no such|no JSON|too large|incomplete|loop)\b", re.I)
_SAFE = re.compile(r"«[^«»]*»|https?://[^\s);,»]+|@[\w.\-]+")  # названия, ссылки и адреса каналов остаются как есть


def _meaning(text: str) -> str:
    return next((ru for rx, ru in _MEANING_RE if rx.search(text)), "")


def _studio(text: str) -> str:
    """Ошибки YouTube Studio: вместо имён элементов страницы — что произошло."""
    text = re.sub(r"\s*Снимок и страница:\s*.*?(?=(?:\s*;\s|\n|$))", "", text)
    text = re.sub(r"\.(?=\s*;)", "", text)
    text = re.sub(r"(?:ни разу )?не дождался элемента[^()\n]*(?:\([^()\n]*\)[^()\n]*?)*?\(таймаут\)", "страница YouTube не ответила вовремя", text)
    text = re.sub(r"нет элемента «[^»]*» ни в одном варианте вёрстки(?:\s*\(пробовал:.*\))?",
                  "на странице YouTube не нашлась нужная кнопка или поле", text, flags=re.S)
    return re.sub(r"\(таймаут\)", "(не ответила вовремя)", text)


def plain(text: Any, *, strict: bool = True) -> str:
    """Понятный русский текст. strict — это точно ошибка: непонятное английское заменяем целиком; иначе (сообщения, где
    бывает обычный английский текст) — только явно технические куски."""
    raw = str(text or "")
    if not _LATIN.search(raw):
        return raw
    if "Traceback (most recent call last)" in raw:
        raw = raw.split("Traceback (most recent call last)", 1)[0].rstrip(" :\n") or raw.strip().splitlines()[-1]
    out = _studio(raw)
    if not _CYR.search(out):
        if not strict and not _TECH.search(out):
            return out
        why = _meaning(out) or UNKNOWN
        return why[:1].upper() + why[1:]
    if not _TECH.search(_SAFE.sub(" ", out)):
        return out
    kept: list[str] = []

    def hide(m: re.Match[str]) -> str:
        kept.append(m.group(0))
        return f"\x00{len(kept) - 1}\x00"

    lines = []
    for line in _SAFE.sub(hide, out).split("\n"):
        line = _clean_line(line)
        if line is not None:
            lines.append(line)
    return re.sub(r"\x00(\d+)\x00", lambda m: kept[int(m.group(1))], "\n".join(lines)).strip() or UNKNOWN.capitalize()


_RUN = re.compile(r"[^А-Яа-яЁё\n]+")
_PART = re.compile(r"(: | — |; | \()")


def _clean_line(line: str) -> str | None:
    if not _TECH.search(line):
        return line
    if not _CYR.search(line):
        return None  # вывод ffmpeg или yt-dlp под русским объяснением — лишний
    return _RUN.sub(_run, re.sub(rf"{_CLASS.pattern}(?=(?:[\w-]+ )?[А-Яа-яЁё])", "", line))


def _run(m: re.Match[str]) -> str:
    """Английский кусок между русскими словами: имя в начале остаётся, техническая часть — по-русски."""
    parts = _PART.split(m.group(0))
    first = next((n for n, part in enumerate(parts) if _TECH.search(part)), None)
    if first is None:
        return m.group(0)
    tech = "".join(parts[first:])
    lead = re.match(r"[\s(]*", tech).group(0)
    trail = re.search(r"[\s.,;:)»—-]*$", tech).group(0)
    extra = tech.count(")") - tech.count("(") + lead.count("(")  # скобки, открытые в русской части или перед куском
    return "".join(parts[:first]) + lead + (_meaning(tech) or UNKNOWN) + ")" * max(0, extra) + trail.rpartition(")")[2]


# ---------- на выходе к интерфейсу ----------

_STRICT = frozenset({"error", "detail", "last_error", "why"})
_SOFT = frozenset({"message", "reason", "stage", "summary", "notice", "warnings", "notes", "lines", "details", "line", "logs"})
_SKIP = frozenset({"params", "settings", "template", "templates"})


def clean(data: Any, key: str = "") -> Any:
    """Ответ или событие сервера: тексты ошибок — по-русски, остальное без изменений."""
    if isinstance(data, str):
        return plain(data, strict=key in _STRICT) if key in _STRICT or key in _SOFT else data
    if isinstance(data, dict):
        problem = "cause" in data and "steps" in data  # карточка проблемы: сырой текст лежит в text
        return {k: v if k in _SKIP else clean(v, "error" if problem and k == "text" else str(k)) for k, v in data.items()}
    if isinstance(data, (list, tuple)):
        return [clean(v, key) for v in data]
    return data


class PlainJSON(JSONResponse):
    def render(self, content: Any) -> bytes:
        return super().render(clean(content))


def log_line(line: str) -> str:
    """Строка вкладки «Журнал» (время впереди); трассировка Python — только в файле («» — строку не показывать)."""
    if "Traceback (most recent call last)" in line:
        return ""
    at, gap, text = line.partition("  ")
    return at + gap + re.sub(r"\bNone\b", "нет данных", plain(text, strict=False))
