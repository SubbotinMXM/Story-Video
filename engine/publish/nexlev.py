"""Расширение NexLev в профилях AdsPower: нужно каналам на монетизации (им расставляется реклама).

Что помним (data/publish/nexlev.json): какие каналы на монетизации (узнаётся при выкладке) и где NexLev не
нашёлся. Зачем:
  1) предупредить заранее — плашка в программе, пока NexLev нет в профиле монетизированного канала;
  2) одна ошибка вместо десяти: первая выкладка без NexLev зовёт человека, остальные на этот канал не открывают
     профиль, а ждут и продолжают сами, как только расширение появится (или через PROBE_SEC пробуют ещё раз).

Есть ли расширение, смотрим по файлам профиля на этом компьютере. Это подсказка, а не истина: не нашли папку
профиля (другое место установки AdsPower, расширение из раздела расширений AdsPower) — «неизвестно».
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

from engine.publish.store import LOCK, read_json, write_json

EXTENSION_ID = "ddlgficaecdmmddmjmnhcmlidjokcijd"  # NexLev в Chrome Web Store
FILE = "nexlev.json"  # {channel_id: {"profile", "label", "missing_since", "seen"}}
RECHECK_SEC = 10 * 60  # ждущая выкладка проверяет, не появилось ли расширение
PROBE_SEC = 3 * 3600  # по файлам не видно — раз в столько пробуем по-настоящему
WAIT_TEXT = ("жду NexLev: в профиле канала нет этого расширения — поставь его, "
             "и выкладка продолжится сама")


def roots() -> list[Path]:
    """Где AdsPower держит профили (внутри — cache/<профиль>_…/Default/Extensions)."""
    env = os.environ.get("STORY_VIDEO_ADSPOWER_DIR")
    if env:
        return [Path(env)]
    if sys.platform == "darwin":
        return [Path.home() / "Library/Application Support/adspower_global/cwd_global/source"]
    if sys.platform == "win32":
        return [Path("C:/.ADSPOWER_GLOBAL")]
    return []


def _shared(root: Path) -> bool:
    """NexLev лежит в общем разделе расширений AdsPower (кому он назначен, по файлам не понять)."""
    base = root / "extension"
    if not base.is_dir():
        return False
    for depth in ("*", "*/*", "*/*/*"):
        for manifest in base.glob(f"{depth}/manifest.json"):
            try:
                if EXTENSION_ID in str(manifest) or "nexlev" in manifest.read_text(encoding="utf-8", errors="ignore").lower():
                    return True
            except OSError:
                continue
    return False


def has_extension(profile_id: str) -> bool | None:
    """True — NexLev стоит в профиле, False — профиль на диске есть, а расширения в нём нет, None — не понять."""
    seen_profile = shared = False
    try:
        for root in roots():
            for folder in (root / "cache").glob(f"{profile_id}_*"):
                seen_profile = True
                if (folder / "Default" / "Extensions" / EXTENSION_ID).is_dir():
                    return True
            shared = shared or _shared(root)
    except OSError:
        return None
    if shared or not seen_profile:
        return None
    return False


def _load() -> dict:
    return read_json(FILE, {})


def _update(channel_id: str, value: dict | None) -> None:
    with LOCK:
        data = _load()
        if value is None:
            if data.pop(channel_id, None) is None:
                return
        else:
            data[channel_id] = value
        write_json(FILE, data)


def mark_ok(channel_id: str, profile_id: str, label: str) -> None:
    """Канал на монетизации, реклама расставилась — NexLev на месте."""
    _update(channel_id, {"profile": profile_id, "label": label, "missing_since": 0, "seen": None})


def mark_missing(channel_id: str, profile_id: str, label: str) -> None:
    _update(channel_id, {"profile": profile_id, "label": label, "missing_since": time.time(),
                         "seen": has_extension(profile_id)})


def forget(channel_id: str) -> None:
    """Ролик вышел без шага монетизации — канал не на монетизации, NexLev ему не нужен."""
    _update(channel_id, None)


def known_missing(channel_id: str) -> bool:
    return bool((_load().get(channel_id) or {}).get("missing_since"))


def blocked(channel_id: str) -> bool:
    """Не открывать профиль: на этом канале NexLev недавно не нашёлся и с тех пор на диске ничего не изменилось."""
    entry = _load().get(channel_id) or {}
    since = float(entry.get("missing_since") or 0)
    if not since or time.time() - since >= PROBE_SEC:
        return False
    return has_extension(str(entry.get("profile") or "")) == entry.get("seen")


def warnings() -> list[dict]:
    """Каналы на монетизации, где NexLev сейчас нет: [{"channel_id", "label"}]."""
    out = []
    for channel_id, entry in _load().items():
        state = has_extension(str(entry.get("profile") or ""))
        if state is False or (entry.get("missing_since") and state is not True):
            out.append({"channel_id": channel_id, "label": str(entry.get("label") or channel_id)})
    return out
