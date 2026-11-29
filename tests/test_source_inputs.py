"""Поля «Исходник» не путаются: текст в поле ссылок, ссылки в поле текста, ролик в поле каналов."""

from __future__ import annotations

import _isolate  # noqa: F401  (до импорта engine)

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from engine.rewrite.inputs import check_links, classify, links_only

VID = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
CH = "https://www.youtube.com/@channel"
STORY = "Однажды в маленьком городе жил старик, который каждое утро ходил к реке и разговаривал с водой."


class InputsTests(unittest.TestCase):
    def test_classify(self) -> None:
        for tok, kind in [(VID, "video"), ("https://youtu.be/dQw4w9WgXcQ", "video"), ("youtube.com/shorts/dQw4w9WgXcQ", "video"),
                          (CH, "channel"), ("@имя", "channel"), ("https://www.youtube.com/channel/UCabc123", "channel"),
                          ("https://www.youtube.com/playlist?list=PL1", "playlist"), ("слово", "other"),
                          ("https://example.com/watch?v=dQw4w9WgXcQ", "other")]:
            self.assertEqual(classify(tok), kind, tok)

    def test_story_in_links_field_is_rejected(self) -> None:
        good, why = check_links(STORY, "video")
        self.assertTrue(why)
        good, why = check_links(f"{VID}\n{STORY}", "channel")
        self.assertTrue(why)

    def test_wrong_kind_of_link(self) -> None:
        self.assertIn("Ссылки на каналы", check_links(CH, "video")[1])
        self.assertIn("Ссылки на ролики", check_links(VID, "channel")[1])
        self.assertIn("плейлист", check_links("https://www.youtube.com/playlist?list=PL1", "video")[1])

    def test_valid(self) -> None:
        self.assertEqual(check_links(f"{VID}, {VID}\n", "video"), ([VID, VID], ""))
        self.assertEqual(check_links(f"{CH}\n@other", "channel"), ([CH, "@other"], ""))

    def test_links_only(self) -> None:
        self.assertTrue(links_only(f"{VID}\n{CH}"))
        self.assertFalse(links_only(STORY))
        self.assertFalse(links_only(f"{STORY} {VID}"))


class ApiTests(unittest.TestCase):
    def setUp(self) -> None:
        from fastapi.testclient import TestClient
        from server import app as app_mod

        self.client = TestClient(app_mod.app)

    def _post(self, items):
        return self.client.post("/api/jobs", json=items)

    def test_text_that_is_only_links_is_rejected(self) -> None:
        r = self._post([{"kind": "rewrite", "params": {"text": f"{VID}\n{CH}", "name": "x"}}])
        self.assertEqual(r.status_code, 400)

    def test_story_text_in_url_field_is_rejected(self) -> None:
        r = self._post([{"kind": "rewrite", "params": {"url": STORY}}])
        self.assertEqual(r.status_code, 400)

    def test_channel_link_as_video_is_rejected(self) -> None:
        r = self._post([{"kind": "rewrite", "params": {"url": CH}}])
        self.assertEqual(r.status_code, 400)
        self.assertIn("Ссылки на каналы", r.json()["detail"])

    def test_url_and_text_together_rejected(self) -> None:
        r = self._post([{"kind": "rewrite", "params": {"url": VID, "text": STORY}}])
        self.assertEqual(r.status_code, 400)

    def test_channels_endpoint_rejects_story_and_videos(self) -> None:
        for chans in ([STORY], [VID]):
            r = self.client.post("/api/rewrite/channels", json={"channels": chans, "count": 3, "params": {"section": "slides"}})
            self.assertEqual(r.status_code, 400, chans)


if __name__ == "__main__":
    unittest.main()


class PlanCheckTests(unittest.TestCase):
    """Бесплатный тариф нейросети — рерайт останавливается заранее, с понятным предупреждением."""

    def setUp(self) -> None:
        from unittest import mock
        from engine.rewrite import engines as en

        self.en = en
        en._plan_cache.clear()
        self.env = mock.patch.dict("os.environ", {"STORY_VIDEO_SUBS_OFF": ""}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(en._plan_cache.clear)
        self.bin_c = mock.patch.object(en, "claude_binary", lambda: "/x/claude")
        self.bin_x = mock.patch.object(en, "codex_binary", lambda: "/x/codex")
        self.bin_c.start(); self.bin_x.start()
        self.addCleanup(self.bin_c.stop); self.addCleanup(self.bin_x.stop)

    def test_claude_free_is_blocked_paid_is_fine(self) -> None:
        from unittest import mock
        with mock.patch.object(self.en, "claude_account", lambda: {"logged_in": True, "plan": "free", "email": "a@b.c"}):
            self.assertIn("бесплатном тарифе", self.en.plan_problem("claude_code", force=True))
        with mock.patch.object(self.en, "claude_account", lambda: {"logged_in": True, "plan": "max"}):
            self.assertEqual(self.en.plan_problem("claude_code", force=True), "")

    def test_codex_free_is_rechecked_with_real_ping_and_token_refresh_clears_it(self) -> None:
        from unittest import mock
        plans = iter([{"plan": "free", "email": "a@b.c"}, {"plan": "plus", "email": "a@b.c"}])
        ping = mock.Mock(return_value="ok")
        with mock.patch.object(self.en, "codex_account", lambda: next(plans)), mock.patch.object(self.en, "run_codex", ping):
            self.assertEqual(self.en.plan_problem("codex", force=True), "")
        ping.assert_called_once()

    def test_codex_still_free_after_ping_is_blocked_and_cached(self) -> None:
        from unittest import mock
        acct = mock.Mock(return_value={"plan": "free", "email": "a@b.c"})
        ping = mock.Mock(side_effect=RuntimeError("лимит"))
        with mock.patch.object(self.en, "codex_account", acct), mock.patch.object(self.en, "run_codex", ping):
            self.assertIn("ChatGPT", self.en.plan_problem("codex", force=True))
            self.en.plan_problem("codex")
        self.assertEqual(ping.call_count, 1, "ответ помнится — запрос не повторяется")

    def test_unknown_plan_or_no_binary_does_not_block(self) -> None:
        from unittest import mock
        with mock.patch.object(self.en, "claude_account", lambda: {"logged_in": True, "plan": ""}):
            self.assertEqual(self.en.plan_problem("claude_code", force=True), "")
        with mock.patch.object(self.en, "claude_account", side_effect=OSError("x")):
            self.assertEqual(self.en.plan_problem("claude_code", force=True), "")
        self.assertEqual(self.en.plan_problem("llm"), "")

    def test_free_fallback_engine_is_skipped(self) -> None:
        from unittest import mock
        with mock.patch.object(self.en, "claude_account", lambda: {"logged_in": True, "plan": "free"}):
            self.assertFalse(self.en.sub_ready("claude_code"))

    def test_diagnose_and_no_retry(self) -> None:
        from server import retry_policy
        from server.report import diagnose
        text = "Codex через подписку ChatGPT: аккаунт на бесплатном тарифе — лимитов не хватит"
        self.assertEqual(diagnose(text)["tag"], "plan")
        self.assertIsNone(retry_policy.plan(text, n=0, kind="rewrite", first_failure=0, now=1, early=(3, 10))[0])
