"""Проверка YouTube «вы не робот»: ролик открывается через запасной клиент, обложка качается и без страницы."""

from __future__ import annotations

import _isolate  # noqa: F401  (до импорта engine)

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine.publish import cover as cv
from engine.rewrite import source as src

BOT = "ERROR: [youtube] X: Sign in to confirm you’re not a bot."


class _FakeYDL:
    """yt-dlp, у которого обычный клиент упирается в проверку, а запасной проходит."""

    seen: list = []

    def __init__(self, opts):
        self.clients = (opts.get("extractor_args") or {}).get("youtube", {}).get("player_client")
        _FakeYDL.seen.append(self.clients)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def extract_info(self, url, download=False):
        if not self.clients:
            raise RuntimeError(BOT)
        return {"id": "abcdefghijk", "title": "T"}


class VideoInfoFallback(unittest.TestCase):
    def test_fallback_client_opens_page(self) -> None:
        _FakeYDL.seen = []
        with mock.patch.dict(sys.modules, {"yt_dlp": mock.Mock(YoutubeDL=_FakeYDL)}):
            info = src.video_info("https://www.youtube.com/watch?v=abcdefghijk")
        self.assertEqual(info["title"], "T")
        self.assertEqual(_FakeYDL.seen[0], None)
        self.assertEqual(_FakeYDL.seen[1], ["tv_embedded"])

    def test_other_errors_do_not_try_other_clients(self) -> None:
        class Gone(_FakeYDL):
            def extract_info(self, url, download=False):
                raise RuntimeError("Video unavailable")

        _FakeYDL.seen = []
        with mock.patch.dict(sys.modules, {"yt_dlp": mock.Mock(YoutubeDL=Gone)}):
            with self.assertRaises(src.SourceError):
                src.video_info("https://www.youtube.com/watch?v=abcdefghijk")
        self.assertEqual(len(_FakeYDL.seen), 1)


class CoverWithoutPage(unittest.TestCase):
    def test_thumbnail_by_id_when_page_blocked(self) -> None:
        class Resp:
            status_code = 200
            content = b"x" * 9000

        class Http:
            urls: list = []

            def __init__(self, *a, **k):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def get(self, u):
                Http.urls.append(u)
                return Resp()

        with mock.patch("engine.rewrite.source.video_info", side_effect=src.SourceError("bot")), \
                mock.patch("engine.publish.donor_store.httpx.Client", Http):
            title, image, _ = cv.youtube_original("https://www.youtube.com/watch?v=abcdefghijk")
        self.assertTrue(image)
        self.assertIn("abcdefghijk", Http.urls[0])

    def test_without_id_still_raises(self) -> None:
        with mock.patch("engine.rewrite.source.video_info", side_effect=src.SourceError("bot")):
            with self.assertRaises(src.SourceError):
                cv.youtube_original("https://example.com/none")


if __name__ == "__main__":
    unittest.main()


class WhisperFallbackTests(unittest.TestCase):
    """Whisper вернул пусто: сначала без фильтра тишины, потом с автоопределением языка; тишина — понятная причина."""

    def _run(self, samples, calls):
        import numpy as np
        from engine.slides import whisper_timings as wt

        class W:
            def __init__(self, word): self.word, self.start, self.end, self.probability = word, 0.0, 1.0, 0.9

        class Seg:
            def __init__(self, words): self.words, self.text, self.end = [W(x) for x in words], " ".join(words), 1.0

        class Info:
            duration, language, language_probability = 10.0, "en", 0.9

        class Model:
            def transcribe(self, smp, *, language, word_timestamps, vad_filter, beam_size):
                calls.append((language, vad_filter))
                ok = (language is None and not vad_filter)
                return iter([Seg(["hello", "world"])] if ok else []), Info()

        with mock.patch.object(wt, "get_model", lambda **k: Model()), \
                mock.patch.object(wt, "_load_audio_16k", lambda p: samples):
            import tempfile
            from pathlib import Path
            with tempfile.NamedTemporaryFile(suffix=".mp3") as f:
                return wt._transcribe_words(Path(f.name), language="ru", model_size="base", cancel=None, on_progress=None)

    def test_retries_without_vad_then_auto_language(self) -> None:
        import numpy as np
        calls = []
        res = self._run(np.full(16000 * 3, 0.2, dtype=np.float32), calls)
        self.assertEqual(calls, [("ru", True), ("ru", False), (None, False)])
        self.assertEqual(len(res.words), 2)

    def test_silent_audio_gets_clear_error(self) -> None:
        import numpy as np
        from engine.slides.whisper_timings import WhisperError
        calls = []
        with self.assertRaises(WhisperError) as cm:
            self._run(np.zeros(16000 * 3, dtype=np.float32), calls)
        self.assertIn("тишина", str(cm.exception))
        self.assertEqual(calls, [], "на тишине модель не гоняем")


class NoSpeechRetryTests(unittest.TestCase):
    def test_no_speech_is_diagnosed_and_not_retried(self) -> None:
        from server import retry_policy
        from server.report import diagnose
        text = "В ролике не нашлось речи для распознавания — Whisper не нашёл речи (аудио 300 с)"
        self.assertEqual(diagnose(text)["tag"], "nospeech")
        self.assertEqual(retry_policy.plan(text, n=0, kind="rewrite", first_failure=0, now=1, early=(3, 10))[0], None)
