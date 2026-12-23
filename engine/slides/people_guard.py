"""Последний контроль ролика про звёзд: в монтаже — только проверенные по лицу фото и видео его героев.

Ролик про звезду с галактикой, пасхальными яйцами и случайными людьми в первые 45 секунд уже выходил: стоковые
клипы искались по имени актёра, их смысл никто не проверял. Поэтому правило простое и не зависит от нейросети:
разрешён только кадр, у которого записан герой и который лежит в папке этого героя (pool/sNN). Всё остальное —
сток, AI-кадр, кадр без героя — брак, такой ролик не собирается.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from engine.slides.paths import TIMELINE_NAME

STARS_NAME = "stars.json"
CAST_VERSION = 4  # формат разметки; старые stars.json пересчитываются (4 — герой из названия ролика всегда звезда)
STOCK_PROVIDERS = frozenset({"pexels", "pixabay", "unsplash"})
_HERO_DIR = re.compile(r"^pool/s\d+\w*/")


def _read(path: Path) -> dict:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def is_star_video(cast: dict) -> bool:
    """В разметке ролика есть хотя бы одна звезда. Пометки нет — считаем звездой (строже)."""
    return any(isinstance(s, dict) and s.get("celebrity", True) for s in cast.get("stars") or [])


def _frames(raw: dict) -> list[dict]:
    return [it for key in ("slots", "loop_block", "videos", "images") for it in raw.get(key) or [] if isinstance(it, dict)]


def bad_frames(raw: dict, cast: dict) -> list[dict]:
    """Кадры, которым не место в ролике про звезду. Ролик не про звёзд — пусто."""
    if not is_star_video(cast):
        return []
    names = {str(s.get("name") or "") for s in cast.get("stars") or []}
    return [it for it in _frames(raw)
            if str(it.get("provider") or "") in STOCK_PROVIDERS | {"ai"}
            or not it.get("star") or it["star"] not in names
            or not _HERO_DIR.match(str(it.get("path") or ""))]


def check(run_dir: Path) -> list[dict]:
    return bad_frames(_read(Path(run_dir) / TIMELINE_NAME), _read(Path(run_dir) / STARS_NAME))


def is_stale(run_dir: Path, raw: dict) -> bool:
    """Кадры подобраны до этого правила (или нарушают его) — при продолжении ролика подобрать заново."""
    cast = _read(Path(run_dir) / STARS_NAME)
    if cast and cast.get("v") != CAST_VERSION:
        return True
    return bool(bad_frames(raw, cast))
