"""Пожелание автора к обложке и названию + голосовой ввод."""

from __future__ import annotations

import _isolate  # noqa: F401  (до импорта engine)

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
from fastapi import HTTPException

from engine.core import dictation
from engine.publish import cover as cv
from server import runners, templates

WISH = "Вместо 4 ноября поставь 25 декабря 2026 года"


class WishTests(unittest.TestCase):
    def test_title_gets_wish_in_every_step(self) -> None:
        seen = []

        def ask(llm, label, system, user):
            seen.append((label, system + user))
            if label == "cover_title":
                return {"titles": [{"title": "Умоляю: 4 ноября не спите"}, {"title": "Ночь, когда спать нельзя"}]}
            if label == "cover_title_pick":
                return {"best": 1}
            old = "4 ноября" in user
            return {"ok": not old, "text": ["Умоляю: 25 декабря не спите"]}

        with mock.patch.object(cv, "_ask_text", ask):
            title = cv.rewrite_title(("k", "u", "m"), "Не спать 4 ноября", "ru", wish=WISH)
        self.assertEqual(title, "Умоляю: 25 декабря не спите", "старая дата исправлена последней сверкой")
        self.assertEqual({x for x, _ in seen}, {"cover_title", "cover_title_pick", "cover_wish"})
        self.assertTrue(all(WISH in text for _, text in seen))

    def test_replaced_facts_title_is_about_our_text(self) -> None:
        """23.12.2026: в тексте потоп вместо обыска, нейросеть не ответила — вышло название донора про обыск."""
        donor = "Обыск в мастерской Никаса Сафронова, нашли страшное!"
        story = "Мастерскую Никаса Сафронова затопило ночью. " * 40
        ours = "Никас Сафронов: мастерскую затопило, картины погибли!"
        for first in ({"titles": []}, {"titles": [{"title": "Обыск у Сафронова: полиция вошла ночью"}]}, {"titles": [{"title": ours}]}):
            asked = []

            def ask(llm, label, system, user):
                if label == "cover_title":
                    asked.append(user)
                    return first if len(asked) == 1 else {"titles": [{"title": ours}]}
                return {"ok": True}

            with mock.patch.object(cv, "_ask_text", ask):
                title = cv.rewrite_title(("k", "u", "m"), donor, "ru", story=story, variants=1, wish=cv.BY_TEXT_WISH)
            self.assertEqual(title, ours)
            self.assertIn("затопило", asked[0], "нейросеть видит наш текст")

    def test_replaced_facts_never_fall_back_to_donor_title(self) -> None:
        donor, story = "Обыск в мастерской Сафронова", "Мастерскую Сафронова затопило. " * 40
        for answer in ({}, {"titles": [{"title": "Обыск у художника Сафронова"}]}):
            with mock.patch.object(cv, "_ask_text", lambda llm, label, system, user: answer if label == "cover_title" else {"ok": True}):
                with self.assertRaises(cv.CoverError):
                    cv.rewrite_title(("k", "u", "m"), donor, "ru", story=story, variants=1, wish=cv.BY_TEXT_WISH)

    def test_without_wish_nothing_changes(self) -> None:
        seen = []

        def ask(llm, label, system, user):
            seen.append((label, system + user))
            return {"titles": [{"title": "Ночь без сна"}]}

        with mock.patch.object(cv, "_ask_text", ask):
            cv.rewrite_title(("k", "u", "m"), "Не спать 4 ноября", "ru")
        self.assertEqual([x for x, _ in seen], ["cover_title"])
        self.assertNotIn("ПОЖЕЛАНИЕ", seen[0][1])

    def test_broken_check_keeps_text(self) -> None:
        for answer in ({"ok": False, "text": ["одна", "лишняя"]}, {"ok": False, "text": []}, {}):
            with mock.patch.object(cv, "_ask_text", return_value=answer):
                self.assertEqual(cv.keep_wish(None, "x", ["СТРОКА"], WISH, "ru"), ["СТРОКА"])
        with mock.patch.object(cv, "_ask_text", side_effect=RuntimeError("сеть")):
            self.assertEqual(cv.keep_wish(None, "x", ["СТРОКА"], WISH, "ru"), ["СТРОКА"])

    def test_cover_analysis_gets_wish_and_scene_change(self) -> None:
        answer = {"prompt": 'A calendar page and a man, big bold text "НЕ СПИ 4 НОЯБРЯ" on the left side, dramatic light, dark sky',
                  "text": ["НЕ СПИ 4 НОЯБРЯ"], "original_text": ["НЕ ЛОЖИСЬ 4 НОЯБРЯ"], "wish_en": "calendar shows December 25"}
        same = lambda llm, text, *a, **k: text
        with mock.patch.object(cv, "_ask_image", return_value=answer) as image, \
             mock.patch.object(cv, "strong_text", same), mock.patch.object(cv, "natural_text", same), \
             mock.patch.object(cv, "_ask_text", return_value={"ok": False, "text": ["НЕ СПИ 25 ДЕКАБРЯ"]}):
            a = cv.analyze_full(None, b"", "ru", wish=WISH)
        self.assertIn(WISH, image.call_args.args[3])
        self.assertEqual(a["text"], ["НЕ СПИ 25 ДЕКАБРЯ"])
        self.assertIn("НЕ СПИ 25 ДЕКАБРЯ", a["prompt"])
        self.assertNotIn("4 НОЯБРЯ", a["prompt"])
        self.assertEqual(a["wish_en"], "calendar shows December 25")

    def test_wish_reaches_fix_job(self) -> None:
        params = {"section": "slides", "source_url": "https://youtu.be/x", "folder": "/f", "language": "ru", "wish": WISH}
        results = {"p/UC1": {"status": "done", "url": "https://youtu.be/y", "notes": ["без обложки — поставишь сам"]}}
        fix = runners.fixes_for(params, results, done=[])
        self.assertEqual(fix[0]["cover"]["wish"], WISH, "доделка обложки помнит пожелание")

    def test_old_template_does_not_take_common_wish(self) -> None:
        cfg = {"slides_publish_wish": WISH, "broll_publish_wish": ""}
        old = {"section": "slides", "settings": {}}
        self.assertEqual(templates.merged(cfg, old)["slides_publish_wish"], "")
        own = {"section": "slides", "settings": {"slides_publish_wish": "своё"}}
        self.assertEqual(templates.merged(cfg, own)["slides_publish_wish"], "своё")
        self.assertIn("slides_publish_wish", templates.keys_for("slides"))
        self.assertNotIn("broll_publish_wish", templates.keys_for("slides"))


class DictationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())

    def test_records_and_removes_file(self) -> None:
        tone = ["-re", "-f", "lavfi", "-i", "sine=frequency=300"]
        with mock.patch.object(dictation, "_source", lambda: tone), \
             mock.patch.object(dictation, "_recognize", lambda audio, lang: f"звук {len(audio) > 1000}"):
            dictation.start()
            path = dictation._file
            self.assertEqual(dictation.stop(), "звук True")
        self.assertFalse(path.exists(), "запись голоса на диске не остаётся")
        with self.assertRaisesRegex(dictation.DictationError, "не идёт"):
            dictation.stop()

    def test_no_access_is_explained(self) -> None:
        with mock.patch.object(dictation, "_source", lambda: ["-f", "lavfi", "-i", "нет_такого"]), \
             self.assertRaisesRegex(dictation.DictationError, "Микрофон → Терминал"):
            dictation.start()
        with mock.patch("engine.slides.whisper_timings._load_audio_16k", return_value=np.zeros(16000, np.float32)), \
             self.assertRaisesRegex(dictation.DictationError, "Микрофон → Терминал"):
            dictation._transcribe(self.tmp / "x.wav", "ru")

    def test_foreign_site_cannot_record(self) -> None:
        from server.app import _own_page

        page = lambda origin: mock.Mock(headers={"host": "127.0.0.1:5000", **({"origin": origin} if origin else {})})
        _own_page(page("http://127.0.0.1:5000"))
        _own_page(page(""))
        with self.assertRaises(HTTPException):
            _own_page(page("https://evil.example"))


if __name__ == "__main__":
    unittest.main()
