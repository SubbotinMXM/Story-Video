"""Язык по названиям роликов канала (поиск ниш): уверенно — код, иначе None (тогда решает нейросеть)."""

from __future__ import annotations

import _isolate  # noqa: F401

import unittest

from engine.core.langdetect import title_language


class TitleLanguageTests(unittest.TestCase):
    CASES = {
        "ru": "Судьба актрисы Нонны Мордюковой. Как она жила и умерла . Последние годы жизни актёра: почему он ушёл",
        "uk": "Доля акторки: як вона жила і чому пішла . Українські зірки: що з ними сталося",
        "en": "The Tragic Final Days of Marilyn Monroe . How Elvis Presley Really Died | The True Story",
        "pl": "Tragiczny los polskiej aktorki. Co się z nią stało? . Gwiazdy PRL: jak żyją dziś",
        "ro": "Cum trăiesc astăzi vedetele din România și ce fac . Destinul tragic al actriței românce",
        "es": "La trágica vida de la actriz española que murió sola . ¿Qué fue de los actores? Así viven hoy",
        "pt": "A vida trágica da atriz brasileira que morreu sozinha . Não foi só uma história: como eles vivem hoje",
        "de": "Das tragische Leben der Schauspielerin, die allein starb . Was ist aus den Stars geworden?",
        "tr": "Ünlü oyuncunun hayatı: acı bir son ve çok şey değişti . Bir sanatçının hikayesi ve gerçekler",
        "other": "بحياة الممثلة المأساوية التي ماتت وحيدة هذا . 这位演员的悲惨一生她孤独地去世了之后",
    }

    def test_languages_are_recognised(self) -> None:
        for lang, text in self.CASES.items():
            self.assertEqual(title_language(text), lang, lang)

    def test_unclear_text_is_none(self) -> None:
        self.assertIsNone(title_language(""))
        self.assertIsNone(title_language("12345 !!! 678"))
        self.assertIsNone(title_language("Ролик UC123"))  # мало букв и нет примет языка

    def test_russian_and_ukrainian_are_told_apart_by_letters(self) -> None:
        self.assertEqual(title_language("Мы ыы эхо объём кино судьба"), "ru")
        self.assertEqual(title_language("Їжак і єнот в гості ґанок"), "uk")


if __name__ == "__main__":
    unittest.main()
