"""Встроенный клиент выполняет служебные задачи без обращения к подпискам."""

from __future__ import annotations

import _isolate  # noqa: F401  (до импорта engine)

import unittest
from unittest import mock

from engine.rewrite import engines
from engine.slides import llm_client as lc


class SubPriorityTest(unittest.TestCase):
    def test_auxiliary_text_and_images_never_start_subscription(self) -> None:
        client = lc.LLMClient("k", "m", "http://localhost:1")
        self.addCleanup(client.close)
        with mock.patch.object(engines, "run_sub") as subscription, \
             mock.patch.object(engines, "sub_available", return_value=True) as ready, \
             mock.patch.object(client, "_chat", return_value="встроенная") as api:
            for label in ("theme_context", "stars_cast", "chapters", "desc_cta", "rewrite_review", "comment_replies"):
                self.assertEqual(client.complete(label=label, system="s", user="u"), "встроенная")
            for label in ("cover_pick", "judge_pool", "stars_cover"):
                self.assertEqual(client.complete_vision(label=label, system="s", user_text="u", image_b64="AAAA"),
                                 "встроенная")
        subscription.assert_not_called()
        ready.assert_not_called()
        self.assertEqual(api.call_count, 9)
