"""Ответы зрителям: нейросеть пачками, пропуск спама, вариант YouTube — в приоритете, память ответов."""

from __future__ import annotations

import _isolate  # noqa: F401  (до импорта engine)
from _human import setUpModule, tearDownModule  # noqa: F401  (простые клики вместо «человеческих»)

import json
import shutil
import unittest
from unittest import mock

from engine.publish import comments
from engine.publish.store import publish_dir


class CommentTests(unittest.TestCase):
    def setUp(self) -> None:
        shutil.rmtree(publish_dir(), ignore_errors=True)
        self.addCleanup(shutil.rmtree, publish_dir(), True)

    def test_replies_parsed_and_spam_skipped(self) -> None:
        cs = [comments.Comment("c1", "v", "@a", "Спасибо, Мурманск"), comments.Comment("c2", "v", "@b", "заработок тут bit.ly/x")]
        answer = json.dumps({"items": [{"id": "c1", "reply": "Большой привет Мурманску!", "skip": False},
                                       {"id": "c2", "reply": "", "skip": True}]}, ensure_ascii=False)
        with mock.patch.object(comments, "_ask", lambda user, llm: answer):
            got = comments.generate_replies(cs, ("k", "u", "m"))
        self.assertEqual(got, {"c1": "Большой привет Мурманску!", "c2": None})

    def test_batches_of_25(self) -> None:
        calls = []

        def ask(user, llm):
            calls.append(user)
            return '{"items": []}'

        with mock.patch.object(comments, "_ask", ask):
            comments.generate_replies([comments.Comment(f"c{i}", "v", "@a", "ок") for i in range(60)], ("k", "u", "m"))
        self.assertEqual(len(calls), 3)

    def test_prompt_asks_question_on_negative_and_no_signature(self) -> None:
        self.assertIn("встречный вопрос", comments._SYSTEM)
        self.assertIn("без подписи", comments._SYSTEM)

    def test_youtube_suggestion_first(self) -> None:
        page, thread = mock.MagicMock(), mock.MagicMock()
        thread.locator.return_value.all_inner_texts.return_value = ["Спасибо, что слушаете из Нарвы!", "Привет Эстонии!"]
        with mock.patch("engine.publish.youtube._act", lambda c: None):
            text, suggested = comments._reply_text(page, thread, "ответ нейросети", None)
        self.assertTrue(suggested)
        self.assertIn(text, ["Спасибо, что слушаете из Нарвы!", "Привет Эстонии!"])
        thread.locator.return_value.all_inner_texts.return_value = []
        with mock.patch("engine.publish.youtube._act", lambda c: None):
            self.assertEqual(comments._reply_text(page, thread, "ответ нейросети", None), ("ответ нейросети", False))

    def _answer(self, todo, send, thread=lambda page, cid: mock.MagicMock()):
        """Прогон answer_comments с подменённой Studio: «Без ответа» отдаёт todo, пока на них не ответили."""
        import contextlib

        channel = mock.MagicMock(id="UC1", handle="@k")
        with mock.patch("engine.publish.youtube.studio_page", lambda url: contextlib.nullcontext(mock.MagicMock())), \
                mock.patch("engine.publish.youtube.switch_to"), mock.patch("engine.publish.youtube.goto"), \
                mock.patch("engine.publish.studio_kit.diagnose", return_value="папка"), \
                mock.patch("engine.publish.youtube._check_dialog_problems"), \
                mock.patch.object(comments, "_read_inbox", lambda page: list(todo)), \
                mock.patch.object(comments, "generate_replies", lambda cs, llm: {c.id: "Спасибо!" for c in cs}), \
                mock.patch.object(comments, "_thread", thread), \
                mock.patch.object(comments, "_heart", return_value=False), \
                mock.patch.object(comments, "_reply_text", lambda page, t, ai, cancel: (ai, False)), \
                mock.patch.object(comments, "_send_reply", send):
            return comments.answer_comments("ws://x", channel, llm=None)

    def test_one_broken_comment_does_not_stop_the_rest(self) -> None:
        sent = []

        def send(page, cid, text, cancel):
            if cid == "c2":
                raise TimeoutError("поле ответа пропало")
            sent.append(cid)
            return True

        lines = self._answer([comments.Comment(f"c{i}", "v", "@a", "ок") for i in (1, 2, 3)], send)
        self.assertEqual(sent, ["c1", "c3"])
        self.assertEqual(comments.answered("UC1"), {"c1", "c3"})  # на c2 попробуем в следующий раз
        self.assertIn("не вышло ответить: 1", lines[0])

    def test_stops_when_every_comment_fails(self) -> None:
        from engine.publish import youtube

        calls = []

        def send(page, cid, text, cancel):
            calls.append(cid)
            raise TimeoutError("поле ответа пропало")

        with self.assertRaises(youtube.StudioError):
            self._answer([comments.Comment(f"c{i}", "v", "@a", "ок") for i in range(10)], send)
        self.assertEqual(len(calls), comments.MAX_FAILS_IN_ROW)

    def test_reply_not_sent_into_another_field(self) -> None:
        from engine.publish import youtube

        page, thread = mock.MagicMock(), mock.MagicMock()
        thread.locator.return_value.first.input_value.return_value = "чужой текст"
        with mock.patch.object(comments, "_thread", return_value=thread), \
                mock.patch.object(comments.human, "click") as click, mock.patch.object(comments.human, "clear_field"), \
                mock.patch.object(comments.human, "type_text"), mock.patch("engine.publish.youtube._act"):
            with self.assertRaises(youtube.StudioError):
                comments._send_reply(page, "c1", "Спасибо!", None)
        self.assertEqual(click.call_count, 1)  # только по полю, «Отправить» не нажата

    def test_answered_remembered(self) -> None:
        comments.remember("UC1", "c1")
        self.assertEqual(comments.answered("UC1"), {"c1"})
        self.assertEqual(comments.answered("UC2"), set())


if __name__ == "__main__":
    unittest.main()
