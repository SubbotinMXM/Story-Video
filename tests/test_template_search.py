"""Поиск шаблона по названию канала на странице «Шаблоны». Логика — web/src/lib/templateSearch.ts, прогоняется в Node."""

from __future__ import annotations

import _isolate  # noqa: F401  (до импорта engine)

import json
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(shutil.which("node"), "Node.js не найден")
class TemplateSearchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        run = subprocess.run(["node", "--experimental-strip-types", "--no-warnings",
                              str(ROOT / "tests" / "js" / "template_search_check.mts")],
                             capture_output=True, text=True, cwd=ROOT, timeout=60)
        if run.returncode != 0:
            raise AssertionError(run.stderr[-800:])
        cls.r = json.loads(run.stdout)

    def test_empty_query_shows_all(self) -> None:
        self.assertEqual(self.r["empty"], ["Звёзды 1", "Рассказы", "Пустой"])

    def test_case_does_not_matter(self) -> None:
        self.assertEqual(self.r["lower"], ["Звёзды 1"])
        self.assertEqual(self.r["upper"], ["Рассказы"])
        self.assertEqual(self.r["handle"], ["Рассказы"])

    def test_part_and_word_order(self) -> None:
        self.assertEqual(self.r["part"], ["Рассказы"])
        self.assertEqual(self.r["order"], ["Рассказы"])

    def test_competitor_yo_and_url(self) -> None:
        self.assertEqual(self.r["competitor"], ["Звёзды 1"])
        self.assertEqual(self.r["yo"], ["Звёзды 1"])
        self.assertEqual(self.r["decomposed"], ["Звёзды 1"])
        self.assertEqual(self.r["url"], ["Рассказы"])
        self.assertEqual(self.r["handleOf"], "@Тайны")

    def test_nothing_found_and_matched_channel(self) -> None:
        self.assertEqual(self.r["none"], [])
        self.assertEqual(self.r["matched"], {"channels": ["Кумиры СССР @КумирыСССР-г1з"], "competitors": []})


if __name__ == "__main__":
    unittest.main()
