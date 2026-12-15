from __future__ import annotations

import _isolate  # noqa: F401  (до импорта engine)

import tempfile
import unittest
from pathlib import Path

from engine.tts import stress

A = "́"
LEADS = {
    "Константин Хабенский": f"Константи{A}н Ю{A}рьевич Хабе{A}нский (род. 11 января 1972) — актёр.",
    "Игоря Николаева": f"И{A}горь Ю{A}рьевич Никола{A}ев (род. 1960) — композитор.",
    "Веры Меньшовой": f"Ю{A}лия Влади{A}мировна Меньшо{A}ва (род. 1969) — телеведущая.",
}
BODY = "Он долго молчал, а потом сказал всё, что думал о шоу и о своих коллегах по сцене. " * 3


class StressTests(unittest.TestCase):
    def mark(self, text: str, calls: list | None = None) -> str:
        cache = Path(tempfile.mkdtemp()) / "stress.json"

        def lookup(phrase: str) -> str:
            if calls is not None:
                calls.append(phrase)
            return LEADS.get(phrase, "")

        return stress.mark(text, lookup=lookup, cache_file=cache)

    def test_names_get_stress_in_all_forms(self) -> None:
        text = "Константин Хабенский пришёл. " + BODY + "Хабенского не пустили, Хабенскому отказали. Игоря Николаева увезли."
        out = self.mark(text)
        for need in (f"Константи{A}н", f"Хабе{A}нский", f"Хабе{A}нского", f"Хабе{A}нскому", f"И{A}горя", f"Никола{A}ева"):
            self.assertIn(need, out)
        self.assertEqual(out.replace(A, ""), text, "кроме знаков ударения текст не меняется")

    def test_other_person_first_name_not_taken(self) -> None:
        """Поиск «Веры Меньшовой» даёт статью о Юлии Меньшовой: фамилию берём, имя «Вера» — нет."""
        out = self.mark("Веры Меньшовой не было. " + BODY)
        self.assertIn(f"Меньшо{A}вой", out)
        self.assertNotIn(f"Ве{A}ры", out)
        self.assertIn("Веры", out)

    def test_lowercase_and_one_vowel_words_untouched(self) -> None:
        out = self.mark("Константин Хабенский пришёл. " + BODY + "константин и Эрнст.")
        self.assertIn("константин и Эрнст.", out)

    def test_cache_and_offline(self) -> None:
        cache = Path(tempfile.mkdtemp()) / "stress.json"
        calls: list = []
        text = "Константин Хабенский пришёл. " + BODY

        def lookup(phrase):
            calls.append(phrase)
            return LEADS.get(phrase, "")

        stress.mark(text, lookup=lookup, cache_file=cache)
        stress.mark(text, lookup=lookup, cache_file=cache)
        self.assertEqual(calls.count("Константин Хабенский"), 1, "второй раз — из кэша")

        def down(phrase):
            raise RuntimeError("нет сети")

        other = Path(tempfile.mkdtemp()) / "stress.json"
        self.assertEqual(stress.mark(text, lookup=down, cache_file=other), text, "без сети — текст как был")

    def test_grafa_with_preposition(self) -> None:
        """10.12: «в графе» диктор прочёл «в грАфе». С предлогом смысл один — строка документа."""
        out = self.mark("В графе стояла фамилия. Вписали в графу имя. Убрали из графы строку. Граф и графе. " + BODY)
        for need in (f"В графе{A}", f"в графу{A}", f"из графы{A}"):
            self.assertIn(need, out)
        self.assertIn("Граф и графе.", out, "без предлога не трогаем")

    def test_hard_words_get_stress(self) -> None:
        """15.12: «варежку» диктор прочёл с ударением не на тот слог. Однозначные «трудные» слова — со знаком."""
        text = ("Она вынимает серую варежку. Варежек больше нет. ВАРЕЖКА лежит. Каталог и договоры, кухонный стол. "
                "Он звонит, они звонят. ") + BODY
        out = self.mark(text)
        for need in (f"ва{A}режку", f"Ва{A}режек", f"ВА{A}РЕЖКА", f"Катало{A}г", f"догово{A}ры", f"ку{A}хонный",
                     f"звони{A}т", f"звоня{A}т"):
            self.assertIn(need, out)
        self.assertEqual(out.replace(A, ""), text, "кроме знаков ударения текст не меняется")

    def test_hard_words_only_whole_words(self) -> None:
        out = self.mark("Варежковый узор, тортик, кранчик. " + BODY)
        self.assertNotIn(A, out, "другие слова с той же основой не трогаем")

    def test_hard_words_dictionary_is_sane(self) -> None:
        for stem, _end in stress.HARD_WORDS:
            self.assertEqual(stem.count(A), 1, stem)
            self.assertIn(stem[stem.index(A) - 1].lower(), stress.VOWELS.lower(), f"знак после гласной: {stem}")

    def test_not_russian_untouched(self) -> None:
        text = "Konstantin Khabensky came home. " * 20
        self.assertEqual(self.mark(text), text)


if __name__ == "__main__":
    unittest.main()
