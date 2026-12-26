"""Автор скрыл ролик-донор: без бесконечных повторов — следующий ролик, а нет роликов — понятное сообщение."""

from __future__ import annotations

import _isolate  # noqa: F401  (до импорта engine)

import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from engine.publish import cover as cv, donor_store
from engine.publish import slides_materials as sm
from engine.publish.store import write_json
from engine.rewrite import channels as ch
from engine.rewrite import source as src
from server import donors, report, retry_policy, runners

PRIVATE = ("ERROR: [youtube] xuHhEPPZYD0: Private video. If the owner of this video has granted you access, please "
           "sign in. Use --cookies-from-browser or --cookies for the authentication.")
VID = "xuHhEPPZYD0"
URL = f"https://www.youtube.com/watch?v={VID}"
DONOR = "https://www.youtube.com/channel/UCaaaaaaaaaaaaaaaaaaaaaa"
OTHER = "https://www.youtube.com/channel/UCbbbbbbbbbbbbbbbbbbbbbb"


def video(i: str, views: int = 1000) -> ch.Video:
    return ch.Video(id=i.ljust(11, "_"), title=f"ролик {i}", views=views, published=time.time() - 10 * 86400, duration=1800)


def cached(url: str, title: str, videos: list) -> None:
    ch._remember(ch._cache_key(url), url.rsplit("/", 1)[-1], title, videos, api=True, full_at=time.time())


class Base(unittest.TestCase):
    def setUp(self) -> None:
        write_json(ch.FILE, {})
        write_json(ch.CACHE_FILE, {})
        for p in donor_store._dir().glob("*") if donor_store._dir().is_dir() else []:
            p.unlink()


class GoneTest(unittest.TestCase):
    def _info(self, message: str) -> list:
        seen = []

        class Ydl:
            def __init__(self, opts): seen.append(opts)
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def extract_info(self, url, download=False): raise RuntimeError(message)

        with mock.patch.dict(sys.modules, {"yt_dlp": mock.Mock(YoutubeDL=Ydl)}):
            try:
                src.video_info(URL)
            except src.SourceError as exc:
                return [type(exc), len(seen)]

    def test_private_and_removed_are_gone_at_once(self) -> None:
        for msg in (PRIVATE, "ERROR: This video has been removed by the uploader",
                    "ERROR: Video unavailable. This video is no longer available because the YouTube account associated "
                    "with this video has been terminated."):
            self.assertEqual(self._info(msg), [src.VideoGone, 1], msg)

    def test_temporary_trouble_is_not_gone(self) -> None:
        for msg in ("Sign in to confirm you’re not a bot.", "Read timed out", "Video unavailable. The uploader has not "
                    "made this video available in your country", "This content isn't available, try again later."):
            self.assertIs(self._info(msg)[0], src.SourceError, msg)


class ChannelTest(Base):
    def _api(self, answers: dict):
        class Api:
            def __init__(self, keys): pass
            def close(self): pass
            def get(self, path, params):
                a = answers[path]
                if isinstance(a, Exception):
                    raise a
                return a
        return mock.patch.object(ch, "_Api", Api)

    CHANNEL = {"items": [{"id": "UCaaaaaaaaaaaaaaaaaaaaaa", "snippet": {"title": "Донор"},
                          "contentDetails": {"relatedPlaylists": {"uploads": "UU"}}}]}

    def test_all_hidden_means_empty_even_with_old_cache(self) -> None:
        old = {"full_at": time.time(), "videos": [vars(v) for v in [video("a"), video("b")]]}
        for feed in (ch.ChannelError("YouTube API 404: playlist cannot be found"), {"items": []}):
            with self._api({"channels": self.CHANNEL, "playlistItems": feed}):
                self.assertEqual(ch._list_api(DONOR, ["k"], old)[2], [])

    def test_other_api_error_is_not_empty_channel(self) -> None:
        with self._api({"channels": self.CHANNEL, "playlistItems": ch.ChannelError("YouTube API 500: x")}):
            with self.assertRaises(ch.ChannelError):
                ch._list_api(DONOR, ["k"])

    def test_recheck_marks_donor_empty_and_banner_says_so(self) -> None:
        cached(DONOR, "Донор", [ch.Video(id=VID, title="t", views=5, duration=1800)])
        with mock.patch.object(ch, "_list_api", lambda *a: ("UCaaaaaaaaaaaaaaaaaaaaaa", "Донор", [])) as _:
            self.assertEqual(ch.recheck(VID, ["k"]), "Донор")
        with mock.patch.object(ch, "_list_api", side_effect=AssertionError("второй раз не читаем")):
            ch.reserve(VID, title="t", channel="Донор", section="slides", job="j")
            self.assertEqual(ch.recheck(VID, ["k"]), "Донор")
        setups = [{"name": "Шаблон", "section": "slides", "targets": ["p/UCx"], "donors": [DONOR]}]
        with mock.patch.object(donors, "setups", lambda: setups):
            row = donors.low({})[0]
        self.assertTrue(row["donors"][0]["empty"])
        self.assertIn("автор скрыл или удалил все ролики", donors.warning(row))

    def test_replacement_takes_best_of_all_donors(self) -> None:
        cached(OTHER, "Второй", [video("weak", 10), video("top", 90_000)])
        with mock.patch.object(ch, "_list_api", lambda *a: ("UCaaaaaaaaaaaaaaaaaaaaaa", "Донор", [video("mine", 500)])):
            donor, v, _ = ch.replacement([DONOR, OTHER, DONOR], section="slides", keys=["k"], fresh=True)
        self.assertEqual((donor["channel"], v.title), ("Второй", "ролик top"))


class RewriteSwapTest(Base):
    def _run(self, params: dict, rewrite):
        cfg = {"rewrite_channels": {"slides": f"{DONOR} {OTHER}"}, "rewrite_review": True, "youtube_api_keys": "k"}
        with mock.patch.object(runners, "_llm", lambda c: None), mock.patch.object(runners, "_publish_opts", lambda *a: None), \
                mock.patch.object(runners, "_need_tts", lambda *a: None), \
                mock.patch.object(runners, "_llm_opt", lambda c: ("k", "", "")), \
                mock.patch.object(runners, "_rewrite_llm", lambda c: ("k", "", "")), \
                mock.patch("engine.rewrite.engines.plan_problem", lambda e: ""), \
                mock.patch("engine.rewrite.run.rewrite_video", rewrite), \
                mock.patch("server.jobs.get_manager", lambda: types.SimpleNamespace(list=lambda: [])):
            _title, run = runners._rewrite_job(cfg, params, {})
            return run(None, lambda p, m: None, None)

    def test_hidden_video_is_replaced_and_queue_goes_on(self) -> None:
        cached(OTHER, "Второй", [video("next")])
        urls = []

        class Stop(Exception):
            pass

        def rewrite(req, **kw):
            urls.append(req.url)
            if VID in req.url:
                raise src.VideoGone("скрыт")
            raise Stop

        params = {"section": "slides", "url": URL, "channel_url": DONOR, "video_title": "Старый"}
        with mock.patch.object(ch, "_list_api", lambda *a: ("UCaaaaaaaaaaaaaaaaaaaaaa", "Донор", [])), self.assertRaises(Stop):
            self._run(params, rewrite)
        self.assertIn(video("next").id, urls[1])
        self.assertEqual((params["channel_title"], params["channel_url"]), ("Второй", OTHER))
        self.assertIn(VID, [b["id"] for b in ch.blocked()], "скрытый больше не берётся")

    def test_no_videos_left_is_clear_and_final(self) -> None:
        cached(OTHER, "Второй", [])
        params = {"section": "slides", "url": URL, "channel_url": DONOR, "video_title": "Старый"}
        with mock.patch.object(ch, "_list_api", lambda *a: ("UCaaaaaaaaaaaaaaaaaaaaaa", "Донор", [])), \
                self.assertRaises(ValueError) as e:
            self._run(params, mock.Mock(side_effect=src.VideoGone("скрыт")))
        self.assertIn("у донора «Донор» не осталось открытых роликов", str(e.exception))
        self.assertEqual(report.diagnose(str(e.exception))["tag"], "donor")


class CoverTest(Base):
    def test_saved_cover_is_used_when_video_is_hidden(self) -> None:
        donor_store.save(VID, "Название", b"img")
        with mock.patch("engine.rewrite.source.video_info", side_effect=src.VideoGone("x")), \
                mock.patch.object(donor_store, "download", lambda *a: None):
            self.assertEqual(cv.youtube_original(URL)[:2], ("Название", b"img"))
            self.assertEqual(cv.youtube_original(URL, with_image=False)[0], "Название")

    def test_finish_job_without_cover_stops_with_clear_message(self) -> None:
        with tempfile.TemporaryDirectory() as d, \
                mock.patch("engine.rewrite.source.video_info", side_effect=src.VideoGone("x")), \
                mock.patch.object(donor_store, "download", lambda *a: None), \
                mock.patch.object(ch, "recheck", lambda *a: "Донор"), self.assertRaises(ValueError) as e:
            runners._fix_cover(None, {"folder": d, "source_url": URL}, None, lambda p, m: None)
        text = str(e.exception)
        self.assertIn("Сам не повторяю", text)
        self.assertIn("«Донор» не осталось", text)
        from server.jobs import is_transient

        self.assertFalse(is_transient(e.exception))
        self.assertIsNone(retry_policy.plan(text, n=0, kind="fixvideo", first_failure=0, now=1, early=(3,))[0])

    def test_portraits_failure_is_not_repeated(self) -> None:
        with tempfile.TemporaryDirectory() as d, mock.patch.object(cv, "youtube_original", lambda u: ("t", b"i", "ru")), \
                mock.patch.object(cv, "make_cover", side_effect=cv.PortraitsFailed("обложка не прошла проверку портретов: x")), \
                self.assertRaises(ValueError) as e:
            runners._fix_cover(None, {"folder": d, "source_url": URL}, None, lambda p, m: None)
        self.assertEqual(report.diagnose(str(e.exception))["tag"], "portraits")

    def test_publish_keeps_title_and_does_not_queue_useless_fix(self) -> None:
        ch.reserve(VID, title="Из журнала", channel="Донор", section="slides", job="j")
        with tempfile.TemporaryDirectory() as d, \
                mock.patch("engine.rewrite.source.video_info", side_effect=src.VideoGone("x")), \
                mock.patch.object(donor_store, "download", lambda *a: None), \
                mock.patch.object(cv, "rewrite_title", lambda llm, t, *a, **k: "Наше: " + t):
            title, thumb, _, lines = sm.title_and_cover(
                folder=Path(d), source_url=URL, language="ru", story="текст",
                cover=types.SimpleNamespace(llm=None, title_variants=1, prompts=None, wish=""))
        self.assertEqual((title, thumb), ("Наше: Из журнала", ""))
        notes = sm.warnings_of(lines)
        self.assertIn(sm.DONOR_GONE, notes[0])
        done = {"p/UCx": {"status": "done", "url": "https://youtu.be/x", "notes": notes}}
        self.assertEqual(runners.fixes_for({"section": "slides", "source_url": URL, "folder": "/x"}, done, []), [])


if __name__ == "__main__":
    unittest.main()
