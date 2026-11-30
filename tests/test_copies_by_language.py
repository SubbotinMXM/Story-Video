"""Копии под выкладку: с переводами — по каналам одного языка, а не по всем каналам сразу."""

from __future__ import annotations

import _isolate  # noqa: F401  (до импорта engine)

import types
import unittest
from unittest import mock

from engine.publish import run as pub


def _t(lang: str):
    return types.SimpleNamespace(channel=types.SimpleNamespace(language=lang))


class CopiesByLanguageTests(unittest.TestCase):
    def _copies(self, langs, **kw):
        with mock.patch.object(pub.registry, "resolve", return_value=[_t(x) for x in langs]):
            return pub.copies_for(["x"] * len(langs), **kw)

    def test_old_behaviour_without_languages(self) -> None:
        self.assertEqual(self._copies(["ru", "ru", "en", "en", "es", "es"]), 5)

    def test_three_languages_two_channels_each_needs_one_copy(self) -> None:
        self.assertEqual(self._copies(["ru", "ru", "en", "en", "es", "es"], by_language=True), 1)

    def test_uneven_channels_take_the_largest_group(self) -> None:
        self.assertEqual(self._copies(["ru", "ru", "ru", "en", "es"], by_language=True), 2)

    def test_one_channel_per_language_needs_no_copies(self) -> None:
        self.assertEqual(self._copies(["ru", "en", "es"], by_language=True), 0)

    def test_unknown_channel_language_falls_back_to_all_channels(self) -> None:
        self.assertEqual(self._copies(["ru", "ru", "", "en"], by_language=True), 3)

    def test_language_codes_are_normalized(self) -> None:
        self.assertEqual(self._copies(["ru-RU", "RU", "en_US", "en"], by_language=True), 1)


if __name__ == "__main__":
    unittest.main()
