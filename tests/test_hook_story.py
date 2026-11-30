"""Начало ролика («строгое соответствие»): природа/места — красивые планы, история/война/прочее — кадры по смыслу."""

from __future__ import annotations

import _isolate  # noqa: F401

import tempfile
import unittest
from pathlib import Path

from engine.slides import strict_media as sm
from engine.slides.hook import hook_mode
from engine.slides.story_context import StoryContext
from engine.slides.theme_plan import ThemePlan
from test_judge import FakeClient, image, verdicts


def plan(**kw) -> ThemePlan:
    ctx = StoryContext.from_dict({"era": "1945", "place": "Okinawa", "brief": "Kamikaze pilots", **kw})
    return ThemePlan(context=ctx, summary="Kamikaze", video_queries=[], image_queries=[])


class ModeTests(unittest.TestCase):
    def test_modes(self) -> None:
        for kw, want in (
            ({"subject": "history", "historical": True}, "story"),
            ({"subject": "history"}, "story"),
            ({"subject": "other"}, "story"),
            ({"subject": "place", "historical": True}, "story"),
            ({"subject": "nature"}, "spectacle"),
            ({"subject": "place"}, "spectacle"),
            ({"subject": "person", "historical": True}, "spectacle"),
            ({}, "spectacle"),
        ):
            self.assertEqual(hook_mode(plan(**kw).context), want, kw)


class QueryPromptTests(unittest.TestCase):
    def test_story_prompt_is_about_the_story(self) -> None:
        story, spectacle = sm._query_system(True), sm._query_system(False)
        self.assertIn("ABOUT\nTHE STORY", story)
        self.assertIn("archival", story)
        self.assertNotIn("always a visually stunning REAL shot", story)
        self.assertIn("always a visually stunning REAL shot", spectacle)
        # остальное правило запросов осталось на месте в обоих вариантах
        for text in (story, spectacle):
            self.assertIn("If a beat is mainly about numbers", text)
            self.assertIn("4 to 10 English words", text)


class WeakHeadTests(unittest.TestCase):
    def test_story_keeps_on_topic_photos_and_archival_video(self) -> None:
        photo = {"kind": "image", "quality": 6}
        old_video = {"kind": "video", "quality": 6}
        bad_video = {"kind": "video", "quality": 3}
        self.assertTrue(sm._head_weak(photo))
        self.assertTrue(sm._head_weak(old_video))
        self.assertFalse(sm._head_weak(photo, True))
        self.assertFalse(sm._head_weak(old_video, True))
        self.assertTrue(sm._head_weak(bad_video, True))
        self.assertTrue(sm._head_weak(None, True))


class JudgePromptTests(unittest.TestCase):
    def _prompt(self, p: ThemePlan) -> str:
        from engine.slides.judge import Judge

        client = FakeClient([verdicts((8, 8, 8, ""))])
        judge = Judge(client, p)
        with tempfile.TemporaryDirectory() as tmp:
            judge.rate([image(Path(tmp) / "a.jpg", (200, 30, 30))], moment="Пилот взлетает", query="zero fighter",
                       opening=True, prime=True)
        return client.users[0]

    def test_story_judge_asks_for_subject_not_scenery(self) -> None:
        text = self._prompt(plan(subject="history", historical=True))
        self.assertIn("ABOUT this film's subject", text.replace("AND be about", "ABOUT"))
        self.assertIn("grainy archival film is FINE", text)
        self.assertNotIn("aerial/drone flyovers, sweeping landscapes", text)

    def test_nature_judge_unchanged(self) -> None:
        text = self._prompt(plan(subject="nature"))
        self.assertIn("aerial/drone flyovers, sweeping landscapes", text)



class ArchiveQueryTests(unittest.TestCase):
    def test_long_query_is_shortened_to_key_words(self) -> None:
        from engine.slides.source_archive import shorter_queries

        self.assertEqual(shorter_queries("Mitsubishi G4M bomber carrying Yokosuka MXY7 Ohka airborne archival"),
                         ["Mitsubishi G4M bomber carrying", "Mitsubishi G4M bomber", "Mitsubishi G4M"])
        self.assertEqual(shorter_queries("Kamikaze"), [])
        self.assertEqual(shorter_queries("aerial drone cinematic footage"), [])

    def test_short_query_used_only_when_full_finds_too_little(self) -> None:
        from engine.slides.source_archive import ArchiveOrgClient

        c = ArchiveOrgClient()
        asked: list[str] = []

        def fake(q, *, prefer_video, per_page):
            asked.append(q)
            return [] if len(q.split()) > 3 else [type("C", (), {"id": f"{q}-{i}"})() for i in range(3)]

        c._search_all = fake  # type: ignore[method-assign]
        got = c.search("Mitsubishi G4M bomber carrying Yokosuka MXY7 archival")
        self.assertEqual(len(got), 3)
        self.assertEqual(asked[0], "Mitsubishi G4M bomber carrying Yokosuka MXY7 archival")
        self.assertEqual(len(asked), 3)  # полный, из 4 слов, из 3 слов — и хватило
        c.close()



class ArchiveTrimTests(unittest.TestCase):
    def _clip(self, tmp: Path, seconds: int) -> Path:
        import subprocess

        from engine.slides.ffmpeg_util import find_ffmpeg

        clip = tmp / f"c{seconds}.mp4"
        subprocess.run([find_ffmpeg(), "-v", "error", "-f", "lavfi", "-i", f"testsrc2=s=320x180:d={seconds}:r=10",
                        "-g", "10", "-pix_fmt", "yuv420p", str(clip)], check=True)
        return clip

    def test_long_archive_clip_skips_title_cards(self) -> None:
        from engine.slides.ffprobe_util import probe_duration

        with tempfile.TemporaryDirectory() as tmp:
            clip = self._clip(Path(tmp), 60)
            sm._trim_archive_clip(clip)
            dur = probe_duration(clip)
        self.assertLess(dur, 16.0)
        self.assertGreater(dur, 10.0)

    def test_short_clip_untouched(self) -> None:
        from engine.slides.ffprobe_util import probe_duration

        with tempfile.TemporaryDirectory() as tmp:
            clip = self._clip(Path(tmp), 10)
            size = clip.stat().st_size
            sm._trim_archive_clip(clip)
            self.assertEqual(clip.stat().st_size, size)
            self.assertAlmostEqual(probe_duration(clip), 10.0, delta=0.5)


if __name__ == "__main__":
    unittest.main()
