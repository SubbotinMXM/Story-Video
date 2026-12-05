"""Несколько ключей YouTube: кончилась квота у одного — работает следующий."""

from __future__ import annotations

import _isolate  # noqa: F401  (до импорта engine)

import sys
import os
import unittest
from pathlib import Path
from unittest import mock

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine.core.config import _normalize
from engine.slides.media_pipeline import stock_keys_from_config
from engine.research import free_search
from engine.slides.source_youtube import YouTubeClient, reset_free_search

ITEM = {"items": [{"id": {"videoId": "abc"}, "snippet": {"title": "Mongolia steppe", "channelTitle": "Nature"}}]}
# проверка найденного видео (videos.list): CC, без правообладателя в Content ID
CHECKED = {"items": [{"id": "abc", "status": {"license": "creativeCommon"}, "contentDetails": {"licensedContent": False, "duration": "PT2M"}, "snippet": {"description": "Shot by me"}}]}


class YouTubeKeysTests(unittest.TestCase):
    def test_config_keeps_several_keys_and_migrates_old_one(self) -> None:
        self.assertEqual(_normalize({"youtube_api_key": "OLD"})["youtube_api_keys"], "OLD")
        cfg = _normalize({"youtube_api_keys": "K1\nK2, K3", "youtube_api_key": "OLD"})
        self.assertEqual(stock_keys_from_config(cfg).youtube, ["K1", "K2", "K3"])
        self.assertNotIn("youtube_api_key", cfg)

    def test_quota_exhausted_key_switches_to_next(self) -> None:
        used: list[str] = []

        def fake_get(url, params):
            if url.endswith("/videos"):
                return httpx.Response(200, json=CHECKED)
            used.append(params["key"])
            if params["key"] == "K1":
                return httpx.Response(403, json={"error": {"errors": [{"reason": "quotaExceeded"}]}})
            return httpx.Response(200, json=ITEM)

        yt = YouTubeClient(["K1", "K2"])
        with mock.patch.object(yt._http, "get", side_effect=fake_get):
            first = yt.search("mongolia")
            second = yt.search("steppe")
        self.assertTrue(first and second)
        self.assertEqual(used, ["K1", "K2", "K2"], "исчерпанный ключ больше не дёргаем")

    def test_all_keys_exhausted_returns_empty(self) -> None:
        yt = YouTubeClient(["K1", "K2"])
        with mock.patch.object(yt._http, "get", return_value=httpx.Response(429)):
            self.assertEqual(yt.search("x"), [])

    def test_ping_reports_quota(self) -> None:
        from engine.slides import source_ping

        def handler(req: httpx.Request) -> httpx.Response:
            key = req.url.params.get("key")
            return httpx.Response(200, json={"items": []}) if key == "GOOD" else httpx.Response(403, text="quotaExceeded")

        real = httpx.Client
        with mock.patch.object(source_ping.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler))):
            msg = source_ping.ping_stocks(youtube="GOOD\nSPENT")
        self.assertIn("YouTube: 1/2 OK", msg)
        self.assertIn("суточная квота исчерпана", msg)

    def test_classify_quota_vs_denied(self) -> None:
        from engine.slides import youtube_errors as yerr

        quota = httpx.Response(429, json={"error": {"errors": [{"reason": "rateLimitExceeded"}], "message": "Quota exceeded"}})
        denied = httpx.Response(403, json={"error": {"errors": [{"reason": "forbidden"}], "message": "Permission denied on the service."}})
        bad = httpx.Response(400, json={"error": {"errors": [{"reason": "badRequest"}], "message": "API key not valid."}})
        self.assertEqual(yerr.classify(quota)[0], "quota")
        kind, why = yerr.classify(denied)
        self.assertEqual(kind, "denied")
        self.assertIn("не включён YouTube Data API", why)
        self.assertIn("недействителен", yerr.classify(bad)[1])

    def test_channels_api_explains_each_key(self) -> None:
        """Поиск ниш: не «кончились или не подходят», а что с каждым ключом и когда вернётся квота."""
        from engine.rewrite.channels import ChannelError, _Api

        def fake_get(url, params):
            if params["key"] == "AAAA1111":
                return httpx.Response(429, json={"error": {"errors": [{"reason": "rateLimitExceeded"}]}})
            return httpx.Response(403, json={"error": {"errors": [{"reason": "forbidden"}], "message": "Permission denied"}})

        api = _Api(["AAAA1111", "BBBB2222"])
        try:
            with mock.patch.object(api.http, "get", side_effect=fake_get):
                with self.assertRaises(ChannelError) as ctx:
                    api.get("search", {})
        finally:
            api.close()
        msg = str(ctx.exception)
        self.assertIn("…1111: суточная квота исчерпана", msg)
        self.assertIn("…2222: доступ запрещён", msg)
        self.assertIn("Квота обновится", msg)
        self.assertIn("включи YouTube Data API v3", msg)

    def test_ping_remembers_spent_search(self) -> None:
        """Проверка ключа стоит 1 единицу и не видит исчерпанный поиск: приложение помнит, что поиск кончился."""
        from engine.slides import source_ping
        from engine.slides import youtube_errors as yerr

        yerr.note_quota_spent("SEARCHSPENTKEY")
        self.addCleanup(yerr.clear, "SEARCHSPENTKEY")
        real = httpx.Client
        handler = lambda req: httpx.Response(200, json={"items": []})  # noqa: E731
        with mock.patch.object(source_ping.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler))):
            msg = source_ping.ping_stocks(youtube="SEARCHSPENTKEY\nFINEKEY")
        self.assertIn("YouTube: 1/2 OK", msg)
        self.assertIn("поиск на нём исчерпан", msg)

    def test_spent_resets_after_midnight_pacific(self) -> None:
        from engine.slides import youtube_errors as yerr

        yerr.note_quota_spent("RESETKEY")
        self.addCleanup(yerr.clear, "RESETKEY")
        t = yerr.spent_since("RESETKEY")
        self.assertTrue(t)
        self.assertEqual(yerr.spent_since("RESETKEY", now=yerr.reset_at(t) + 1), 0.0)


class FreeFootageSearchTests(unittest.TestCase):
    """Поиск кадров идёт по странице YouTube (без квоты); API — только если она не отвечает."""

    def setUp(self) -> None:
        reset_free_search()
        self.addCleanup(reset_free_search)
        env = mock.patch.dict(os.environ, {"STORY_VIDEO_YT_FREE_OFF": "0"})
        env.start()
        self.addCleanup(env.stop)
        self.calls: list[str] = []
        self.info = {"id": "abcdefghijk", "snippet": {"title": "Steppe aerial", "channelTitle": "Drone"},
                     "status": {"license": "creativeCommon", "embeddable": True},
                     "contentDetails": {"duration": "PT1M", "definition": "hd"}}

    def client(self) -> YouTubeClient:
        def fake_get(url, params):
            self.calls.append(url.rsplit("/", 1)[-1])
            if url.endswith("/videos"):
                return httpx.Response(200, json={"items": [self.info]})
            return httpx.Response(200, json={"items": [{**ITEM["items"][0], "id": {"videoId": "abcdefghijk"}}]})

        yt = YouTubeClient(["K1"])
        p = mock.patch.object(yt._http, "get", side_effect=fake_get)
        p.start()
        self.addCleanup(p.stop)
        return yt

    def test_page_search_spends_no_search_quota(self) -> None:
        with mock.patch.object(free_search, "search_cc", return_value=["abcdefghijk"]):
            got = self.client().search("steppe")
        self.assertEqual([(c.id, c.meta["title"], c.meta["channel"]) for c in got], [("abcdefghijk", "Steppe aerial", "Drone")])
        self.assertEqual(self.calls, ["videos"])

    def test_empty_page_does_not_spend_quota(self) -> None:
        with mock.patch.object(free_search, "search_cc", return_value=[]):
            self.assertEqual(self.client().search("нет такого"), [])
        self.assertEqual(self.calls, [])

    def test_page_results_are_filtered_like_api_ones(self) -> None:
        for change in ({"contentDetails": {"definition": "sd"}}, {"snippet": {"title": "Official trailer", "channelTitle": "x"}},
                       {"status": {"license": "youtube"}}):
            good, self.info = self.info, {**self.info, **change}
            with mock.patch.object(free_search, "search_cc", return_value=["abcdefghijk"]):
                self.assertEqual(self.client().search("steppe"), [], change)
            self.info = good

    def test_failures_fall_back_to_api_and_pause_page(self) -> None:
        with mock.patch.object(free_search, "search_cc", side_effect=RuntimeError("not a bot")) as page:
            yt = self.client()
            for n in range(5):
                self.assertTrue(yt.search(f"steppe {n}"))
        self.assertEqual(page.call_count, 3, "после трёх сбоев подряд страницу не дёргаем")
        self.assertEqual(self.calls.count("search"), 5)

    def test_silently_broken_page_is_noticed(self) -> None:
        with mock.patch.object(free_search, "search_cc", return_value=[]) as page:
            yt = YouTubeClient(["K1"])
            with mock.patch.object(yt, "_api_search", return_value=[1, 2, 3]) as api:
                for n in range(30):
                    yt.search(f"q{n}")
        self.assertEqual(page.call_count, 25, "после сверки страницу на паузу")
        self.assertEqual(api.call_count, 6)

if __name__ == "__main__":
    unittest.main()
