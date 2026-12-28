"""Обложка и название ролика-донора, сохранённые, пока ролик открыт.

Обложка нашего ролика делается из обложки донора уже после сборки — через часы после рерайта. За это время автор может
скрыть ролик (25.12.2026: «Темные Секреты Эстрады» закрыл весь канал, и три ролика остались без обложек). Поэтому
обложку и название запоминаем в начале рерайта. Старше KEEP_DAYS — удаляются.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

import httpx

from engine.core.logutil import log
from engine.publish.store import publish_dir

KEEP_DAYS = 60
_ID = re.compile(r"[\w-]{11}")


def _dir() -> Path:
    return publish_dir() / "donors"


def image_path(vid: str) -> Path:
    return _dir() / f"{vid}.jpg"


def save(vid: str, title: str, image: bytes | None) -> None:
    if not _ID.fullmatch(vid or ""):
        return
    try:
        folder = _dir()
        folder.mkdir(parents=True, exist_ok=True)
        if image:
            image_path(vid).write_bytes(image)
        if title:
            (folder / f"{vid}.json").write_text(json.dumps({"title": title}, ensure_ascii=False), encoding="utf-8")
        for p in folder.iterdir():
            if time.time() - p.stat().st_mtime > KEEP_DAYS * 86400:
                p.unlink(missing_ok=True)
    except OSError as exc:  # запас, а не условие работы
        log(f"Донор {vid}: обложку в запас не сохранил ({exc})")


def load(vid: str) -> tuple[str, bytes | None]:
    """→ (название, обложка) из запаса; названия нет — из журнала рерайтов."""
    if not _ID.fullmatch(vid or ""):
        return "", None
    try:
        image = image_path(vid).read_bytes()
    except OSError:
        image = None
    try:
        title = str(json.loads((_dir() / f"{vid}.json").read_text(encoding="utf-8")).get("title") or "")
    except (OSError, ValueError, AttributeError):
        title = ""
    if not title:
        from engine.rewrite.channels import ledger

        title = str((ledger().get(vid) or {}).get("title") or "")
    return title, image


def download(vid: str, extra: list[str] | None = None) -> bytes | None:
    """Обложка ролика в наибольшем размере; None — не скачалась."""
    urls = [f"https://i.ytimg.com/vi/{vid}/maxresdefault.jpg"] if vid else []
    urls += extra or []
    if vid:
        urls.append(f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg")
    with httpx.Client(timeout=30, follow_redirects=True, trust_env=False) as http:
        for u in dict.fromkeys(urls):
            try:
                r = http.get(u)
            except httpx.HTTPError:
                continue
            if r.status_code == 200 and len(r.content) > 5000:
                return r.content
    return None


def grab(vid: str, title: str) -> None:
    """В начале рерайта: запомнить обложку и название, пока ролик открыт. Сбой рерайту не мешает."""
    if os.environ.get("STORY_VIDEO_DONOR_OFFLINE") or not vid:
        return
    try:
        save(vid, title, None if load(vid)[1] else download(vid))
    except Exception as exc:  # noqa: BLE001
        log(f"Донор {vid}: обложку в запас не сохранил ({str(exc)[:100]})")
