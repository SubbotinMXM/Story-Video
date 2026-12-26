"""Текст ролика YouTube по ссылке: субтитры (ручные, иначе автоматические), а если их нет —
звук ролика и локальный Whisper.

Автоматические субтитры — сплошной текст без знаков препинания; расставить их — дело
переписывания (LLM всё равно пишет текст заново).
"""

from __future__ import annotations

import json
import re
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import httpx

from engine.core.cancel import CancelToken
from engine.core.logutil import log

ProgressCb = Callable[[float, str], None]


@dataclass
class Source:
    url: str
    video_id: str
    title: str
    channel: str
    language: str  # код языка ролика (ru, en…) или ""
    text: str
    origin: str  # subtitles | auto_subtitles | whisper

    @property
    def words(self) -> int:
        return len(self.text.split())


class SourceError(RuntimeError):
    pass


class NoSpeech(SourceError):
    """В самом ролике нет речи (музыка, тишина, почти без слов): сколько ни повторяй — рассказа из него не выйдет.
    Такой ролик попадает в чёрный список доноров (engine.rewrite.channels.block)."""


class VideoGone(SourceError):
    """Автор скрыл или удалил ролик: повторы не помогут — берём следующий ролик донора."""


# ответы YouTube «ролика больше нет»; недоступность по стране, сбои и проверка «вы не робот» сюда не входят
_GONE = ("private video", "video is private", "has been removed", "removed by the uploader", "no longer available",
         "account associated with this video has been terminated", "members-only", "join this channel")


def is_gone(msg: str) -> bool:
    low = (msg or "").lower()
    return any(w in low for w in _GONE)


def _ydl_opts() -> dict:
    from engine.slides.source_youtube import _SilentLogger

    return {"quiet": True, "no_warnings": True, "skip_download": True, "logger": _SilentLogger(),
            "socket_timeout": 30, "retries": 3}


# Запасные «клиенты» YouTube: когда обычный запрос упирается в «подтвердите, что вы не робот» (бывает ночью
# на адресе VPN), через другой клиент та же страница обычно открывается — субтитры и обложка те же.
_FALLBACK_CLIENTS = (["tv_embedded"], ["android_vr"], ["mweb", "web_safari"])


def _is_bot_check(msg: str) -> bool:
    return not is_gone(msg) and ("not a bot" in msg or "Sign in" in msg)


def video_info(url: str) -> dict:
    try:
        import yt_dlp
    except ImportError as exc:
        raise SourceError("Нет yt-dlp — переустанови зависимости (run.sh)") from exc
    first: Exception | None = None
    for clients in (None, *_FALLBACK_CLIENTS):
        opts = _ydl_opts()
        if clients:
            opts["extractor_args"] = {"youtube": {"player_client": clients}}
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False) or {}
            if clients:
                log(f"Ролик {url}: обычный запрос упёрся в проверку на робота, открылся через клиент {clients[0]}")
            return info
        except Exception as exc:
            first = first or exc
            if not _is_bot_check(str(exc)):
                break  # другая беда (ролик удалён, закрыт) — другие клиенты не помогут
    msg = str(first)
    if is_gone(msg):
        raise VideoGone(f"Автор скрыл или удалил ролик: {url}") from first
    if _is_bot_check(msg):
        raise SourceError("YouTube просит подтвердить, что это не робот (временное ограничение с этого адреса) — "
                          "повторю сам позже; если не пройдёт — другая сеть или повтор через пару часов") from first
    raise SourceError(f"Не открыл ролик: {msg[:200]}") from first


def _pick_track(info: dict) -> tuple[str, str, list[dict]] | None:
    """(язык, вид, форматы): ручные субтитры на языке ролика → автоматические на языке ролика → ручные на другом.

    YouTube сам добавляет роликам озвучку на других языках, и у такого ролика несколько дорожек «…-orig» (en-orig, ru-orig):
    бралась первая, и до 24.12.2026 каждый третий русский донор попадал в рерайт машинным переводом на английский."""
    lang = str(info.get("language") or "").split("-")[0]
    manual: dict = info.get("subtitles") or {}
    auto: dict = info.get("automatic_captions") or {}
    manual = {k: v for k, v in manual.items() if k != "live_chat"}

    def find(table: dict, code: str) -> str | None:
        for key in (code, f"{code}-orig"):
            if key in table:
                return key
        return next((k for k in table if k.split("-")[0] == code), None)

    if lang and (key := find(manual, lang)):
        return key, "subtitles", manual[key]
    # автоматические: распознанная речь (у YouTube есть ещё десятки машинных переводов — их не берём)
    heard = [k for k in auto if k.endswith("-orig")]
    own = [k for k in heard if lang and k.split("-")[0] == lang]
    orig = next(iter(own), None) or (heard[0] if len(heard) == 1 else None)
    if orig is None and lang and (key := find(auto, lang)) and not any("tlang=" in str(f.get("url") or "") for f in auto[key]):
        orig = key
    if orig:
        return orig, "auto_subtitles", auto[orig]
    if manual:
        key = next(iter(manual))
        return key, "subtitles", manual[key]
    return None  # дорожек несколько, а языка ролика среди них нет — надёжнее распознать сам звук


def _foreign(text: str, lang: str) -> bool:
    """Текст точно не на языке ролика: английский вместо своего или латиница вместо кириллицы. Близкие языки не судим."""
    from engine.core.langdetect import _STOP, detect_language

    if not lang or len(text.split()) < 50:
        return False
    letters = re.findall(r"[^\W\d_]", text[:20000])
    cyrillic = sum(1 for c in letters if "а" <= c.lower() <= "я") > len(letters) / 2
    if lang in ("ru", "uk", "bg", "be"):
        return not cyrillic
    return lang in _STOP and (cyrillic or (lang != "en" and detect_language(text) == "en"))


def _json3_text(raw: str) -> str:
    data = json.loads(raw)
    # строки соединяем пробелом: слово на стыке строк слипалось («сухимнекрологам»); внутри строки пробелы уже есть
    return _clean(" ".join("".join(str(seg.get("utf8") or "") for seg in ev.get("segs") or []) for ev in data.get("events") or []))


def _vtt_text(raw: str) -> str:
    lines: list[str] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line or "-->" in line or line.startswith(("WEBVTT", "Kind:", "Language:", "NOTE")) or line.isdigit():
            continue
        line = re.sub(r"<[^>]+>", "", line)
        if lines and lines[-1] == line:  # автоматические субтитры повторяют строку
            continue
        lines.append(line)
    return _clean(" ".join(lines))


def _clean(text: str) -> str:
    text = re.sub(r"\[[^\]]{0,40}\]", " ", text)  # [музыка], [аплодисменты], [♪♪♪]
    text = re.sub(r"♪|(?:>|&gt;){2,}", " ", text)  # «>>» — смена говорящего в субтитрах YouTube
    return re.sub(r"\s+", " ", text).strip()


def _subtitle_text(formats: list[dict]) -> str:
    by_ext = {f.get("ext"): f for f in formats if f.get("url")}
    for ext, parse in (("json3", _json3_text), ("vtt", _vtt_text)):
        fmt = by_ext.get(ext)
        if fmt is None:
            continue
        try:
            resp = httpx.get(fmt["url"], timeout=60.0, follow_redirects=True)
            resp.raise_for_status()
            text = parse(resp.text)
            if text:
                return text
        except Exception as exc:
            log(f"Субтитры: формат {ext} не скачался ({exc})")
    return ""


def _whisper_text(url: str, language: str, cancel: CancelToken | None, progress: ProgressCb | None) -> str:
    """Субтитров нет: скачать только звук и распознать локально. Звук не распознался (тишина, оборванный файл) —
    ещё раз другим форматом, прежде чем сдаваться."""
    from engine.slides.ffmpeg_util import find_ffmpeg
    from engine.slides.source_youtube import ydl_download
    from engine.slides.whisper_timings import NoSpeechError, WhisperError, transcribe_words

    last: Exception | None = None
    for n, fmt in enumerate(("bestaudio/best", "worstaudio/worst")):
        with tempfile.TemporaryDirectory() as tmp:
            opts = {**_ydl_opts(), "skip_download": False, "format": fmt,
                    "outtmpl": str(Path(tmp) / "audio.%(ext)s"), "ffmpeg_location": str(Path(find_ffmpeg()).parent)}
            if progress:
                progress(0.1, "Субтитров нет — скачиваю звук ролика для распознавания…" if not n
                         else "Звук не распознался — скачиваю другим форматом…")
            try:
                ydl_download(opts, url, cleanup=lambda t=tmp: [f.unlink(missing_ok=True) for f in Path(t).glob("*")])
            except Exception as exc:  # noqa: BLE001
                last = exc
                if n:
                    break
                continue
            audio = next(Path(tmp).glob("audio.*"), None)
            if audio is None:
                last = SourceError("Не скачал звук ролика")
                continue
            try:
                res = transcribe_words(audio, language=language or "", cancel=cancel,
                                       on_progress=(lambda p, m: progress(0.15 + 0.35 * p, m)) if progress else None)
            except WhisperError as exc:
                log(f"Распознавание звука ролика не удалось ({str(exc)[:200]})")
                last = exc
                continue
            return _clean(res.text)
    if isinstance(last, NoSpeechError):
        raise NoSpeech(f"В ролике не нашлось речи для распознавания — {last}") from last
    if isinstance(last, WhisperError):  # сбой самого распознавания (модель, декодирование) — ролик тут ни при чём
        raise SourceError(f"Звук ролика не удалось распознать — {last}") from last
    if isinstance(last, SourceError):
        raise last
    raise last if last is not None else SourceError("Не скачал звук ролика")  # сетевые сбои — как раньше, на повтор


def fetch_source(url: str, *, cancel: CancelToken | None = None, progress: ProgressCb | None = None) -> Source:
    """Ссылка на ролик → его текст."""
    url = (url or "").strip()
    if not re.match(r"https?://", url):
        raise SourceError("Нужна ссылка на ролик YouTube (https://…)")
    if progress:
        progress(0.02, "Открываю ролик…")
    info = video_info(url)
    if info.get("_type") == "playlist" or info.get("entries"):
        raise SourceError("Это ссылка на канал или плейлист, а нужна ссылка на один ролик")
    title = str(info.get("title") or "ролик")
    from engine.publish import donor_store

    donor_store.grab(str(info.get("id") or ""), title)  # автор может скрыть ролик раньше, чем дойдёт до обложки
    lang = str(info.get("language") or "").split("-")[0]
    track = _pick_track(info)
    text, origin, spare = "", "", ""
    if track is not None:
        key, origin, formats = track
        if progress:
            progress(0.05, f"Субтитры ({'ручные' if origin == 'subtitles' else 'автоматические'}, {key})…")
        text = _subtitle_text(formats)
        lang = lang or key.split("-")[0]
        if _foreign(text, lang):
            log(f"Субтитры на другом языке, чем сам ролик ({lang}), — это перевод, распознаю речь")
            spare, text = text, ""
    if len(text.split()) < 50:
        origin = "whisper"
        try:
            text = _whisper_text(url, "" if spare else lang, cancel, progress)
        except SourceError as exc:
            if not spare:
                raise
            log(f"Речь не распозналась ({str(exc)[:120]}) — беру субтитры как есть")
            origin, text = track[1], spare
    if len(text.split()) < 50:
        raise NoSpeech("В ролике почти нет речи — переписывать нечего")
    if not lang:
        from engine.core.langdetect import detect_language

        lang = detect_language(text) or ""
    log(f"Исходник: «{title}» — {len(text.split())} слов ({origin}, язык {lang or '?'})")
    return Source(url=url, video_id=str(info.get("id") or ""), title=title, channel=str(info.get("channel") or info.get("uploader") or ""),
                  language=lang, text=text, origin=origin)
