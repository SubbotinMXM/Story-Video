"""Слова-оговорки («слухи», «домыслы», «якобы») не попадают ни в название, ни в надписи обложки."""
import unittest
from unittest import mock

from engine.publish import cover as cv
from engine.publish import cover_prompts as cp
from engine.publish import hedging


class FoundTest(unittest.TestCase):
    def test_finds_hedging_words(self) -> None:
        for text in ("СЛУХИ ОБ ОРГИЯХ В ОСТАНКИНО", "Ходят слухи: что скрывают звёзды", "Домыслы и сплетни",
                     "Якобы правда", "По слухам, он ушёл", "Rumors about Elena", "Allegedly guilty", "Zvonuri despre ea"):
            self.assertTrue(hedging.found(text), text)

    def test_ordinary_words_are_fine(self) -> None:
        for text in ("ОРГИИ В ОСТАНКИНО", "Он потерял слух", "Дорогие слушатели", "Что скрывают Якубович и Малышева?",
                     "ГРЯЗНЫЕ ТАЙНЫ ОСТАНКИНО"):
            self.assertEqual(hedging.found(text), [], text)

    def test_strip_removes_word_and_preposition(self) -> None:
        self.assertEqual(hedging.strip("СЛУХИ ОБ ОРГИЯХ В ОСТАНКИНО"), "ОРГИЯХ В ОСТАНКИНО")
        self.assertEqual(hedging.found(hedging.strip("Домыслы и сплетни о звёздах")), [])


class PromptsTest(unittest.TestCase):
    def test_ban_is_in_every_text_role_even_custom_prompts(self) -> None:
        for role in cp.NO_HEDGE_ROLES:
            self.assertIn("ТОЛЬКО УТВЕРДИТЕЛЬНО", cp.render({role: "свой промпт"}, role, язык="ru", вариантов="1",
                                                            надписи="[]", лист=""))


class CleanLinesTest(unittest.TestCase):
    def test_clean_lines_untouched(self) -> None:
        with mock.patch.object(cv, "_ask_text", side_effect=AssertionError("не должна спрашивать")):
            self.assertEqual(cv.clean_hedging(("k", "u", "m"), ["ОРГИИ В ОСТАНКИНО"], "ru"), ["ОРГИИ В ОСТАНКИНО"])

    def test_hedged_line_is_rewritten_and_prompt_updated(self) -> None:
        ask = mock.Mock(return_value={"text": ["ГРЯЗНЫЕ ТАЙНЫ ОСТАНКИНО"]})
        with mock.patch.object(cv, "_ask_text", ask):
            new = cv.clean_hedging(("k", "u", "m"), ["СЛУХИ ОБ ОРГИЯХ В ОСТАНКИНО"], "ru")
        self.assertEqual(new, ["ГРЯЗНЫЕ ТАЙНЫ ОСТАНКИНО"])
        prompt = cv._apply_text('Set "СЛУХИ ОБ ОРГИЯХ В ОСТАНКИНО" in yellow.', ["СЛУХИ ОБ ОРГИЯХ В ОСТАНКИНО"], new)
        self.assertIn("ГРЯЗНЫЕ ТАЙНЫ ОСТАНКИНО", prompt)
        self.assertFalse(hedging.found(prompt))

    def test_stubborn_model_gets_words_cut(self) -> None:
        ask = mock.Mock(return_value={"text": ["ДОМЫСЛЫ ОБ ОСТАНКИНО"]})
        with mock.patch.object(cv, "_ask_text", ask):
            new = cv.clean_hedging(("k", "u", "m"), ["СЛУХИ ОБ ОРГИЯХ В ОСТАНКИНО"], "ru")
        self.assertEqual(ask.call_count, 2)
        self.assertEqual(hedging.found(new), [])

    def test_analyze_full_cleans_text_and_prompt(self) -> None:
        data = {"prompt": "x" * 90 + ' Text: "СЛУХИ ОБ ОРГИЯХ"', "text": ["СЛУХИ ОБ ОРГИЯХ"], "original_text": ["ОРГИИ"],
                "people": []}
        with mock.patch.object(cv, "_ask_image", lambda *a, **k: dict(data)), \
                mock.patch.object(cv, "_ask_text", lambda *a, **k: {"text": ["ТАЙНА ОСТАНКИНО"]}):
            res = cv.analyze_full(("k", "u", "m"), b"img", "ru")
        self.assertEqual(res["text"], ["ТАЙНА ОСТАНКИНО"])
        self.assertIn("ТАЙНА ОСТАНКИНО", res["prompt"])
        self.assertFalse(hedging.found(res["prompt"]))


class TitlesTest(unittest.TestCase):
    def test_hedged_variants_dropped(self) -> None:
        data = {"titles": [{"title": "СЛУХИ О ЗВЁЗДАХ ЭФИРА", "keywords": []},
                           {"title": "ЧТО СКРЫВАЮТ ЗВЁЗДЫ ЭФИРА", "keywords": []}]}
        with mock.patch.object(cv, "_ask_text", lambda *a, **k: data):
            out = cv.rewrite_title(("k", "u", "m"), "Донор", "ru", variants=1)
        self.assertEqual(out, "ЧТО СКРЫВАЮТ ЗВЁЗДЫ ЭФИРА")

    def test_all_hedged_asks_again_then_cuts(self) -> None:
        bad = {"titles": [{"title": "Слухи: что скрывают звёзды", "keywords": []}]}
        ask = mock.Mock(return_value=bad)
        with mock.patch.object(cv, "_ask_text", ask):
            out = cv.rewrite_title(("k", "u", "m"), "Донор", "ru", variants=1)
        self.assertEqual(ask.call_count, 2)
        self.assertEqual(hedging.found(out), [])
        self.assertTrue(out)


if __name__ == "__main__":
    unittest.main()
