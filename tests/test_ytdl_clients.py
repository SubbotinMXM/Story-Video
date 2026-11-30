"""Скачивание с YouTube: при 403 пробуются другие клиенты; 403 загрузчика — не «неверный ключ»."""

from __future__ import annotations

import _isolate  # noqa: F401  (до импорта engine)

import sys
import types
import unittest
from unittest import mock

from engine.slides import source_youtube as sy
from server import report, retry_policy

RAW_403 = "DownloadError: \x1b[0;31mERROR:\x1b[0m unable to download video data: HTTP Error 403: Forbidden"


class _FakeYDL:
    plan: list = []  # что вернёт каждая попытка: None = успех, строка = ошибка
    seen: list = []

    def __init__(self, opts):
        self.opts = opts

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def download(self, urls):
        _FakeYDL.seen.append(self.opts.get("extractor_args"))
        r = _FakeYDL.plan.pop(0)
        if r:
            raise RuntimeError(r)


class ClientFallbackTests(unittest.TestCase):
    def _run(self, plan, **kw):
        _FakeYDL.plan, _FakeYDL.seen = list(plan), []
        fake = types.SimpleNamespace(YoutubeDL=_FakeYDL)
        with mock.patch.dict(sys.modules, {"yt_dlp": fake}):
            return sy.ydl_download({"format": "x"}, "https://youtu.be/x", **kw)

    def test_403_then_other_client_works(self) -> None:
        cleaned: list[int] = []
        got = self._run(["unable to download video data: HTTP Error 403: Forbidden", None], cleanup=lambda: cleaned.append(1))
        self.assertEqual(got, "tv_embedded")
        self.assertEqual(_FakeYDL.seen, [None, {"youtube": {"player_client": ["tv_embedded"]}}])
        self.assertEqual(cleaned, [1])

    def test_all_clients_refused_raises_first_error(self) -> None:
        msg = "HTTP Error 403: Forbidden"
        with self.assertRaises(RuntimeError) as cm:
            self._run([msg] * len(sy.DOWNLOAD_CLIENTS))
        self.assertIn("403", str(cm.exception))
        self.assertEqual(len(_FakeYDL.seen), len(sy.DOWNLOAD_CLIENTS))

    def test_other_error_is_not_retried(self) -> None:
        with self.assertRaises(RuntimeError):
            self._run(["Requested format is not available"])
        self.assertEqual(len(_FakeYDL.seen), 1)

    def test_client_failure_marks(self) -> None:
        self.assertTrue(sy.client_failure("Sign in to confirm you're not a bot"))
        self.assertFalse(sy.client_failure("Video unavailable"))


class DiagnoseTests(unittest.TestCase):
    def test_ytdlp_403_is_not_a_key_problem(self) -> None:
        d = report.diagnose(RAW_403)
        self.assertEqual(d["tag"], "ytdl")
        self.assertEqual(d["mode"], "wait")

    def test_real_api_key_403_stays_key(self) -> None:
        self.assertEqual(report.diagnose("ElevenLabs 403 unauthorized")["tag"], "key")

    def test_ytdl_retries_soon_not_every_3_hours(self) -> None:
        wait, _ = retry_policy.plan(RAW_403, n=0, kind="rewrite", first_failure=0, now=1.0, early=(3, 10, 20))
        self.assertEqual(wait, 3.0)


if __name__ == "__main__":
    unittest.main()
