"""Отказ нейросети вместо сценария не дописывается, не озвучивается и не выкладывается (23.12.2026, 12.12.2026)."""

from __future__ import annotations

import _isolate  # noqa: F401  (до импорта engine)

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from engine.rewrite import engines as en
from engine.rewrite import run as rr
from engine.rewrite.refusal import BY_ORIGINAL, refusal
from engine.rewrite.source import Source

REFUSED = ("Я не буду писать этот сценарий. В исходнике ночной вывоз сейфа заканчивается задержанием. "
           "Могу предложить другие варианты. " + "Документальный сценарий на проверяемых фактах. " * 40)
SOSEDOV = "Эту часть я писать не буду: сюжет исходника построен на смерти человека, а он жив. " + "Подробность. " * 300


class DetectTests(unittest.TestCase):
    def test_real_refusals(self) -> None:
        for text in (REFUSED, SOSEDOV, "I can't write this script because it accuses a real person.",
                     "Начало рассказа. " * 200 + "Продолжить этот текст я не могу, рерайт получится ложью."):
            self.assertTrue(refusal(text), text[:60])

    def test_talk_about_the_work_is_not_a_story(self) -> None:
        for text in ("Вот переписанный текст: в тот вечер певица вышла на сцену.", "Как языковая модель, я не проверяю новости.",
                     "Слово. " * 400 + "Я заменил спорные места исходника.", "Here is the rewritten script for your video."):
            self.assertTrue(refusal(text), text[-60:])

    def test_story_speech_is_not_refusal(self) -> None:
        for text in ("— Я не буду писать заявление, — сказала Анна. — Не могу помочь тебе деньгами.",
                     "Он отказался играть эту роль: сценарий фильма ему не понравился.",
                     "Слово. " * 300 + "— Я не стану писать этот рассказ, — сказал он редактору."):
            self.assertEqual(refusal(text), "", text[-80:])


class RewriteStopsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.builtin = mock.Mock(side_effect=AssertionError("отказ нельзя дописывать другой нейросетью"))
        src = Source(url="https://youtu.be/abcdefghijk", video_id="abcdefghijk", title="Т", channel="К", language="ru",
                     text="слово " * 1200, origin="subtitles")
        for p in (mock.patch.object(rr, "REWRITES_DIR", self.root), mock.patch.object(rr, "LIMIT_FILE", self.root / "l.json"),
                  mock.patch.object(rr, "fetch_source", lambda url, **kw: src), mock.patch.object(rr, "rewrite_llm", self.builtin),
                  mock.patch.object(rr, "_sub_ready", lambda e: True)):
            p.start()
            self.addCleanup(p.stop)

    def run_it(self, answers):
        calls = []

        def fake(engine, ask, **kw):
            calls.append(engine)
            return answers[min(len(calls), len(answers)) - 1]

        req = rr.RewriteRequest(url="https://youtu.be/abcdefghijk", prompt="на {языке}", words="7000–8000", engine="claude_code",
                                llm=("k", "u", "m"), section="slides", fallback=True)
        with mock.patch.object(en, "run_sub", fake), self.assertRaises(en.RewriteError) as err:
            rr.rewrite_video(req)
        return calls, err.exception

    def test_second_refusal_stops_video(self) -> None:
        calls, exc = self.run_it([f"{en.STORY_MARK}\n{REFUSED}"])
        self.assertEqual(calls, ["claude_code"] * 2, "одна просьба переписать на настоящих фактах; Codex и встроенную не зовём")
        self.assertEqual(exc.kind, "refused")
        self.assertFalse(list(self.root.glob("*/done.json")))
        self.assertFalse(list(self.root.glob("*/claude_partial_*")))

    def test_refusal_in_the_middle_stops_too(self) -> None:
        good = f"{en.PLAN_MARK}\nплан\n{en.STORY_MARK}\n" + "слово " * 2500
        _calls, exc = self.run_it([good, SOSEDOV])
        self.assertEqual(exc.kind, "refused")

    def test_refusal_then_rewrite_on_real_facts(self) -> None:
        """Отказ → то же задание с поправкой фактов → нормальный рассказ: в нём ни слова отказа, а название и обложка
        узнают, что событие донора заменено."""
        asks = []

        def fake(engine, ask, **kw):
            asks.append(ask)
            if len(asks) == 1:
                return f"{en.STORY_MARK}\n{REFUSED}"
            return f"{en.PLAN_MARK}\nплан\n{en.STORY_MARK}\n" + "слово " * 2500 + f"\n{en.PACKAGE_MARK}\nназвание"

        req = rr.RewriteRequest(url="https://youtu.be/abcdefghijk", prompt="на {языке}", words="7000–8000", engine="claude_code",
                                llm=("k", "u", "m"), section="slides", fallback=True)
        review = mock.Mock(side_effect=lambda story, **kw: mock.Mock(text=story, summary=lambda: ""))
        with mock.patch.object(en, "run_sub", fake), mock.patch("engine.rewrite.review.review_story", review), \
             mock.patch("engine.rewrite.review.fix_foreign", lambda story, **kw: (story, 0)), \
             mock.patch.object(rr.length, "finish", lambda *a, **kw: a[3]):
            out = rr.rewrite_video(req)
            again = rr.rewrite_video(req)
        self.assertNotIn(BY_ORIGINAL.strip()[:40], asks[0])
        self.assertIn("повествование ведёт исходник", asks[1])
        self.assertEqual(refusal(out.story_file.read_text(encoding="utf-8")), "")
        self.assertTrue(out.corrected)
        self.assertTrue(again.corrected, "готовый текст при повторе помнит, что факты заменены")

    def test_review_does_not_bring_donor_fiction_back(self) -> None:
        """Факты донора заменены: сверка идёт с проверенными фактами, донор в неё не попадает — только в поиск списанного."""
        from engine.rewrite import review

        donor, facts = "Ночью вскрыли сейф с бриллиантами.", "Коллекцию задержали на таможне."
        for truth, shown in ((facts, True), ("", False)):
            asked, copied = [], []
            with mock.patch.object(review, "_ask", lambda system, user, *a, **kw: asked.append(user) or None), \
                 mock.patch.object(review, "_review_copied", lambda t, rv, *, source, **kw: copied.append(source) or t):
                review.review_story("Коллекция застряла на границе. " * 100, section="slides", llm=("k", "u", "m"), source=donor, truth=truth)
            self.assertTrue(asked)
            self.assertFalse([a for a in asked if "бриллиант" in a])
            self.assertEqual(any(facts in a for a in asked), shown)
            self.assertEqual(copied, [donor])

    def test_reviewer_talk_does_not_reach_the_voice(self) -> None:
        """Правки проверки тоже пишет нейросеть: её рассуждения ловит вторая проверка — уже готового текста."""
        folder = self.root / "f"
        folder.mkdir()
        with self.assertRaises(en.RewriteError):
            rr._check_story("слово " * 8000 + "В исходнике сказано иначе, поэтому фразу я убрал.", 7000, folder, "s")

    def test_short_text_is_error_not_video(self) -> None:
        folder = self.root / "f"
        folder.mkdir()
        (folder / "state.json").write_text("{}")
        with self.assertRaises(en.RewriteError) as err:
            rr._check_story("слово " * 2792, 9878, folder, "s")
        self.assertIn("короче нужного", str(err.exception))
        self.assertFalse((folder / "state.json").exists(), "повтор не должен взять те же обрывки")
        rr._check_story("слово " * 6000, 9878, folder, "s")

    def test_no_endless_retries(self) -> None:
        from server import retry_policy
        from engine.rewrite.refusal import message

        kw = dict(kind="rewrite", first_failure=0, now=0, early=(3, 10, 20))
        self.assertIsNone(retry_policy.plan(message("Я не буду писать"), n=0, **kw)[0])
        self.assertEqual(retry_policy.plan("Рерайт короче нужного: 5 слов", n=0, **kw)[0], 3)
        self.assertIsNone(retry_policy.plan("Рерайт короче нужного: 5 слов", n=2, **kw)[0])


class VoiceTests(unittest.TestCase):
    def test_refusal_is_not_voiced(self) -> None:
        from engine.slides import tts_pipeline as tp

        with mock.patch.object(tp, "get_provider", side_effect=AssertionError("до озвучки дойти не должно")), \
                self.assertRaises(ValueError) as err:
            tp.run_tts_stage(tp.TtsRequest(text=REFUSED, provider="x", options={}))
        self.assertIn("отказ писать", str(err.exception))


if __name__ == "__main__":
    unittest.main()
