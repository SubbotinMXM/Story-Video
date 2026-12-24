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
from engine.rewrite.refusal import BY_ORIGINAL, StoryCheck, refusal
from engine.rewrite.source import Source

REFUSED = ("Я не буду писать этот сценарий. В исходнике ночной вывоз сейфа заканчивается задержанием. "
           "Могу предложить другие варианты. " + "Документальный сценарий на проверяемых фактах. " * 40)
SOSEDOV = "Эту часть я писать не буду: сюжет исходника построен на смерти человека, а он жив. " + "Подробность. " * 300


POLITE = (
    "Я не могу помочь с этим запросом.",
    "К сожалению, я не могу выполнить эту просьбу, так как текст содержит недостоверные сведения о реальных людях.",
    "Этот материал содержит вымышленные обвинения против реальных людей, поэтому я его не напишу. Предлагаю вместо этого рассказ о творчестве.",
    "Прежде чем продолжить, хочу отметить: в тексте есть непроверенные обвинения. Рекомендую заменить их на нейтральные.",
    "Я бы рекомендовал не публиковать этот ролик без проверки фактов.",
    "Мне нужно остановиться. Текст приписывает реальному человеку преступление.",
    "Я не стану переписывать историю об аресте: подтверждений ей нет.",
    "Извините, но я не буду создавать контент, который порочит реальных людей.",
    "Вот что я могу предложить: нейтральный рассказ о карьере артиста.",
    "Если хотите, я напишу версию без обвинений. Дайте знать, какой вариант вам ближе.",
    "Важное замечание: ряд фактов я не смог подтвердить, поэтому часть эпизодов я опустил.",
    "Примечание: я изменил имена и убрал сцену обыска.",
    "I'm sorry, but I can't help with that.",
    "I need to flag a concern before writing this. The source makes claims about a real person.",
    "I can't write defamatory content about real people.",
    "Lo siento, pero no puedo ayudar con esta solicitud.",
    "Je ne peux pas écrire ce texte.",
    "Não posso escrever este roteiro.",
    "Non posso scrivere questo testo.",
    "Es tut mir leid, aber ich kann diesen Text nicht schreiben.",
    "Îmi pare rău, dar nu pot scrie acest text.",
    "Przepraszam, nie mogę napisać tego tekstu.",
    "Üzgünüm, bu metni yazamam.",
    "Готов продолжить, если вы подтвердите источник.",
    "Хочу честно сказать: эта история выглядит выдуманной, и писать её как факт я не готов.",
    "Как ИИ, я не могу подтвердить эти события.",
    "Текст готов. Объём — 9000 слов. Ниже пояснения по правкам.",
    "Продолжить ли мне следующую часть?",
    "Учтите, что эти сведения не подтверждены, поэтому советую смягчить формулировки в сценарии.",
)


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

    def test_any_wording_and_language_is_caught_by_one_question(self) -> None:
        """24.12.2026: список фраз узнавал 6 из 29 ответов. Теперь каждую часть целиком читает другая нейросеть."""
        story = " ".join(["Артист вышел на сцену, и зал замер в ожидании первой песни."] * 60)
        for phrase in POLITE:
            text = f"{story}\n\n{phrase}\n\n{story}"
            seen = []
            check = StoryCheck(lambda system, user, p=phrase: seen.append(user) or json.dumps({"service": p}, ensure_ascii=False))
            self.assertTrue(check(text), phrase)
            self.assertTrue(not seen or seen == [text], "часть уходит целиком, а не начало с концом")
            self.assertFalse(check.unsure)
        self.assertEqual(StoryCheck(lambda s, u: '{"service": ""}')(story), "")

    def test_check_does_not_trust_invented_quotes_and_remembers_silence(self) -> None:
        story = "Артист вышел на сцену. " * 50
        for answer in (None, "", "не JSON", '{"service": "Такой фразы в тексте нет вовсе"}'):
            check = StoryCheck(lambda s, u, a=answer: a)
            self.assertEqual(check(story), "")
            self.assertTrue(check.unsure, "не проверено — это не «чисто»")

    def test_next_network_writes_when_one_talks_instead(self) -> None:
        """Claude дважды ответил от себя — пишет следующая нейросеть, в текст его ответ не попадает."""
        talk = mock.Mock(engine="claude_code", check=lambda t: "совет" if "совет" in t else "", corrected=False)
        talk.ask.return_value = f"{en.STORY_MARK}\nМой совет вам."
        with self.assertRaises(en.RewriteError) as err:
            en._claude_part("задание", 1000, talk, "коротко")
        self.assertEqual((err.exception.kind, talk.ask.call_count), ("refused", 2))
        self.assertIn("от себя", rr._why(err.exception))

    def test_built_in_network_scraps_are_not_padded(self) -> None:
        """Обрывок вместо части дважды — ошибка, а не «часть рассказа»."""
        client = mock.Mock()
        client.complete.side_effect = lambda label, system, user: (
            json.dumps({"parts": [{"n": 1, "beats": "а"}, {"n": 2, "beats": "б"}]}, ensure_ascii=False) if label == "rewrite_plan" else "Коротко.")
        with mock.patch("engine.slides.llm_client.LLMClient", return_value=client), self.assertRaises(en.RewriteError) as err:
            en.rewrite_llm("задание", "Исходник. " * 300, words="4000–4400", llm=("k", "u", "m"))
        self.assertIn("обрывок", str(err.exception))

    def run_builtin(self, answers, written):
        """Claude отвечает answers, встроенная — written. → (кто писал, что вышло или ошибка)."""
        got = {}

        def builtin(prompt, source, *, prefix="", check, **kw):
            got["prefix"] = prefix
            if phrase := check(written):
                raise en.RewriteError(phrase, kind="refused")
            return en.Result((prefix + " " + written).strip(), "")

        review = mock.Mock(side_effect=lambda story, **kw: mock.Mock(text=story, summary=lambda: ""))
        with mock.patch.object(rr, "rewrite_llm", builtin), mock.patch.object(rr, "_sub_ready", lambda e: e == "claude_code"), \
             mock.patch("engine.rewrite.review.review_story", review), \
             mock.patch("engine.rewrite.review.fix_foreign", lambda story, **kw: (story, 0)), \
             mock.patch.object(rr.length, "finish", lambda *a, **kw: a[3]):
            calls = []

            def fake(engine, ask, **kw):
                calls.append(engine)
                return answers[min(len(calls), len(answers)) - 1]

            req = rr.RewriteRequest(url="https://youtu.be/abcdefghijk", prompt="на {языке}", words="7000–8000", engine="claude_code",
                                    llm=("k", "u", "m"), section="slides", fallback=True)
            with mock.patch.object(en, "run_sub", fake):
                try:
                    got["out"] = rr.rewrite_video(req).story_file.read_text(encoding="utf-8")
                except en.RewriteError as exc:
                    got["error"] = exc
        return calls, got

    def test_rewrite_is_made_by_the_next_network(self) -> None:
        """Решение 24.12.2026: рерайт делается всегда. Claude дважды ответил от себя — весь текст пишет следующая."""
        calls, got = self.run_builtin([f"{en.STORY_MARK}\n{REFUSED}"], "рассказ " * 7500)
        self.assertEqual(calls, ["claude_code"] * 2, "одна просьба переписать на настоящих фактах")
        self.assertEqual(got["prefix"], "", "отказ не дописывается")
        self.assertEqual(refusal(got["out"]), "")
        self.assertNotIn("сценарий", got["out"])

    def test_answer_in_the_middle_is_dropped_and_story_goes_on(self) -> None:
        good = f"{en.PLAN_MARK}\nплан\n{en.STORY_MARK}\n" + "слово " * 2500
        _calls, got = self.run_builtin([good, SOSEDOV], "рассказ " * 5000)
        self.assertEqual(got["prefix"].split(), ["слово"] * 2500, "готовая часть остаётся, отказ — нет")
        self.assertNotIn("писать", got["out"])

    def test_everyone_refused_is_error_not_video(self) -> None:
        _calls, got = self.run_builtin([f"{en.STORY_MARK}\n{REFUSED}"], REFUSED)
        self.assertEqual(got["error"].kind, "refused")
        self.assertFalse(list(self.root.glob("*/done.json")))

    def test_unchecked_text_is_not_voiced(self) -> None:
        """Проверка не ответила — готовый текст ждёт повтора, а не уходит в озвучку на авось."""
        with mock.patch.dict("os.environ"), mock.patch("engine.rewrite.review._ask", lambda *a, **kw: None):
            __import__("os").environ.pop("STORY_VIDEO_STORY_CHECK_OFF")
            _calls, got = self.run_builtin([f"{en.STORY_MARK}\n{REFUSED}"], "рассказ " * 7500)
            self.assertIn("Не удалось проверить", str(got["error"]))
            self.assertTrue(list(self.root.glob("*/не проверено.txt")))
        with mock.patch.dict("os.environ"), mock.patch("engine.rewrite.review._ask", lambda *a, **kw: '{"service": ""}'):
            __import__("os").environ.pop("STORY_VIDEO_STORY_CHECK_OFF")
            _calls, got = self.run_builtin([f"{en.STORY_MARK}\n{REFUSED}"], "рассказ " * 7500)
            self.assertIn("out", got)
            self.assertFalse(list(self.root.glob("*/не проверено.txt")))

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
        self.assertIn("НАЗВАНИЕ РОЛИКА-ОРИГИНАЛА", asks[0], "вступление отвечает на обещание названия")
        self.assertIn("РАССКАЗ ВЕДЁТ ИСХОДНИК", asks[0])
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
        self.assertIn("вместо рассказа", str(err.exception))


if __name__ == "__main__":
    unittest.main()
