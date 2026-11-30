"""Чёрный список доноров: ролик без речи отбраковывается один раз и навсегда, задача не падает."""

from __future__ import annotations

import _isolate  # noqa: F401  (до импорта engine)

import types
import unittest
from unittest import mock

from engine.publish.store import write_json
from engine.rewrite import channels as ch
from engine.rewrite import source as src
from engine.slides import whisper_timings as wt

VID = "abcdefghijk"


class BlacklistTests(unittest.TestCase):
    def setUp(self) -> None:
        write_json(ch.FILE, {})

    def test_blocked_video_is_never_picked_again(self) -> None:
        ch.block(VID, title="Музыка без слов", reason="нет речи")
        self.assertIn(VID, ch.taken({}), "даже если задачи в очереди нет")
        self.assertIn(VID, ch.taken(None))
        self.assertEqual([r["id"] for r in ch.blocked()], [VID])

    def test_blocked_survives_job_deletion_unlike_queued(self) -> None:
        ch.reserve("queuedvid_1", title="t", channel="c", section="slides", job="j1")
        ch.block(VID, title="t", reason="нет речи")
        held = ch.taken({"j1": "cancelled"})  # задача отменена
        self.assertNotIn("queuedvid_1", held)
        self.assertIn(VID, held)

    def test_reserve_and_mark_done_do_not_unblock(self) -> None:
        ch.block(VID, title="t", reason="нет речи")
        ch.reserve(VID, title="t", channel="c", section="slides", job="j2")
        ch.mark_done(VID, title="t")
        self.assertEqual(ch.ledger()[VID]["status"], "blocked")

    def test_manual_link_warns_about_blacklist(self) -> None:
        ch.block(VID, title="Музыка", reason="в ролике нет речи")
        dups = ch.duplicates([f"https://www.youtube.com/watch?v={VID}"], {})
        self.assertEqual(len(dups), 1)
        self.assertIn("чёрном списке", dups[0]["status"])

    def test_unblock(self) -> None:
        ch.block(VID, title="t", reason="нет речи")
        self.assertTrue(ch.unblock(VID))
        self.assertNotIn(VID, ch.taken({}))
        self.assertFalse(ch.unblock(VID))


class NoSpeechClassTests(unittest.TestCase):
    def test_hierarchy(self) -> None:
        self.assertTrue(issubclass(wt.NoSpeechError, wt.WhisperError))
        self.assertTrue(issubclass(src.NoSpeech, src.SourceError))

    def _whisper(self, err: Exception):
        with mock.patch.dict("sys.modules", {"yt_dlp": mock.Mock()}), \
             mock.patch("engine.slides.source_youtube.ydl_download", side_effect=lambda o, u, cleanup=None: __import__("pathlib").Path(o["outtmpl"]).parent.joinpath("audio.webm").write_bytes(b"x")), \
             mock.patch("engine.slides.whisper_timings.transcribe_words", side_effect=err), \
             mock.patch("engine.slides.ffmpeg_util.find_ffmpeg", return_value="/usr/bin/ffmpeg"):
            return src._whisper_text("https://youtu.be/x", "", None, None)

    def test_real_silence_is_nospeech(self) -> None:
        with self.assertRaises(src.NoSpeech):
            self._whisper(wt.NoSpeechError("Whisper не нашёл речи"))

    def test_recognition_failure_is_not_blacklisted(self) -> None:
        with self.assertRaises(src.SourceError) as cm:
            self._whisper(wt.WhisperError("Whisper transcribe failed: oom"))
        self.assertNotIsInstance(cm.exception, src.NoSpeech)
        self.assertNotIn("не нашлось речи", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
