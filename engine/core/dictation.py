"""Голосовой ввод: запись с микрофона этого компьютера → текст (Whisper на самом компьютере, без интернета).

Окно программы (pywebview) до микрофона не допускается — у него нет своего разрешения macOS. Поэтому пишет ffmpeg,
запущенный программой: разрешение спрашивается один раз, для «Терминала». Запись одна за раз, не длиннее MAX_SEC,
файл удаляется сразу после распознавания.
"""

from __future__ import annotations

import subprocess
import tempfile
import threading
import time
from pathlib import Path

import numpy as np

from engine.core.logutil import log

MAX_SEC = 120
MODEL_SIZE = "small"  # base путает даты и имена
SILENCE = 0.0005  # громче — уже звук; нет разрешения на микрофон — macOS отдаёт чистый ноль
START_WAIT = 0.7
NO_ACCESS = ("Микрофон не слышно. Разреши доступ: Системные настройки → Конфиденциальность и безопасность → "
             "Микрофон → Терминал, затем перезапусти программу")


class DictationError(RuntimeError):
    pass


_lock = threading.Lock()
_proc: subprocess.Popen | None = None
_file: Path | None = None


def _source() -> list[str]:
    return ["-f", "avfoundation", "-i", ":default"]


def _finish() -> Path | None:
    """Остановить запись → файл (или None, если не писали)."""
    global _proc, _file
    proc, path, _proc, _file = _proc, _file, None, None
    if proc is None:
        return None
    if proc.poll() is None:
        try:
            proc.communicate(b"q", timeout=5)  # «q» — ffmpeg дописывает файл и выходит сам
        except (subprocess.TimeoutExpired, OSError, ValueError):
            proc.kill()
            proc.wait()
    return path


def start() -> None:
    from engine.slides.ffmpeg_util import find_ffmpeg

    global _proc, _file
    with _lock:
        old = _finish()  # забытая запись — выбрасываем
        if old:
            old.unlink(missing_ok=True)
        fd = tempfile.NamedTemporaryFile(prefix="dictation_", suffix=".wav", delete=False)
        fd.close()
        path = Path(fd.name)
        proc = subprocess.Popen([find_ffmpeg(), "-hide_banner", "-loglevel", "error", "-y", *_source(), "-t", str(MAX_SEC),
                                 "-ac", "1", "-ar", "16000", str(path)],
                                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(START_WAIT)
        if proc.poll() not in (None, 0):
            path.unlink(missing_ok=True)
            raise DictationError(NO_ACCESS)
        _proc, _file = proc, path


def cancel() -> None:
    with _lock:
        path = _finish()
    if path:
        path.unlink(missing_ok=True)


def stop(language: str = "ru") -> str:
    """Закончить запись → распознанный текст."""
    with _lock:
        path = _finish()
    if path is None:
        raise DictationError("Запись не идёт — нажми на микрофон ещё раз")
    try:
        return _transcribe(path, language)
    finally:
        path.unlink(missing_ok=True)


def _transcribe(path: Path, language: str) -> str:
    from engine.slides.whisper_timings import WhisperError, _load_audio_16k

    try:
        audio = _load_audio_16k(path)
    except WhisperError as exc:
        raise DictationError(NO_ACCESS) from exc
    if not len(audio) or float(np.abs(audio).max()) < SILENCE:
        raise DictationError(NO_ACCESS)
    text = _recognize(audio, language)
    if not text:
        raise DictationError("Речи не слышно — скажи ещё раз, ближе к микрофону")
    log(f"Голосовой ввод: распознано слов — {len(text.split())}")
    return text


def _recognize(audio: np.ndarray, language: str) -> str:
    # своя копия модели, а не общая с роликами: та занята, пока распознаётся озвучка, а после ввода память освобождается
    from faster_whisper import WhisperModel

    model = WhisperModel(MODEL_SIZE, device="cpu", compute_type="int8")
    segments, _ = model.transcribe(audio, language=language or None, vad_filter=True, beam_size=5,
                                   condition_on_previous_text=False)
    return " ".join(" ".join(s.text.strip() for s in segments).split())
