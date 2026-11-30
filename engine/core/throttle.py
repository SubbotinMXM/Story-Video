"""Тяжёлые для процессора этапы (рендер, сборка видео) — по одному на всё приложение.

Когда параллельно идут два ролика, остальное (озвучка, подбор кадров, LLM)
идёт одновременно, а рендеры не делят процессор пополам, а встают в очередь.
"""

from __future__ import annotations

import threading
from contextlib import contextmanager

from engine.core.logutil import log

_HEAVY = threading.BoundedSemaphore(1)


@contextmanager
def heavy_stage(label: str, cancel=None, on_wait=None):
    """on_wait(текст) — показать в карточке задачи, что она стоит в очереди (иначе там висит старая строка и
    кажется, что всё зависло)."""
    if not _HEAVY.acquire(blocking=False):
        log(f"{label}: жду, пока закончится рендер другого ролика…")
        if on_wait is not None:
            try:
                on_wait(f"{label}: жду очереди — сейчас собирается другой ролик (по одному, чтобы не делить процессор)")
            except Exception:  # noqa: BLE001
                pass
        while not _HEAVY.acquire(timeout=0.5):
            if cancel is not None:
                cancel.check()
    try:
        yield
    finally:
        _HEAVY.release()
