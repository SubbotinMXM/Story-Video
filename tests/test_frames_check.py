"""Итоговый взгляд на видеоряд ролика о звезде: один запрос, виды вместо героя — стоп."""

from __future__ import annotations

import _isolate  # noqa: F401  (до импорта engine)

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

from engine.slides import frames_check as fc


class FramesCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.run = Path(tmp.name)
        for i in range(30):
            Image.new("RGB", (640, 360), (i * 8, 0, 0)).save(self.run / f"{i}.jpg")
        self.slots = [{"kind": "image", "path": f"{i}.jpg"} for i in range(30)]
        (self.run / "timeline.json").write_text(json.dumps({"slots": self.slots}))

    def ask(self, answer):
        client = mock.MagicMock()
        client.complete_vision.side_effect = [answer] if not isinstance(answer, Exception) else answer
        return fc.problem(self.run, ["Никас Сафронов"], lambda: client), client

    def test_city_instead_of_hero_stops(self) -> None:
        why, _ = self.ask('{"no_people": [1, 2, 5, 9, 12]}')
        self.assertIn("5 кадрах из 12", why)

    def test_few_views_are_fine_and_second_look_is_free(self) -> None:
        why, client = self.ask('{"no_people": [7]}')
        self.assertEqual(why, "")
        self.assertEqual(client.complete_vision.call_count, 1, "один запрос на ролик")
        why, client = self.ask("{}")
        self.assertEqual((why, client.complete_vision.call_count), ("", 0), "тот же монтаж второй раз не спрашиваем")

    def test_silent_model_does_not_block(self) -> None:
        self.assertEqual(self.ask(RuntimeError("503"))[0], "")
        self.assertEqual(self.ask("не знаю")[0], "")

    def test_start_is_always_looked_at_and_sheet_is_small(self) -> None:
        picked = [s["path"] for s in fc.pick(self.slots)]
        self.assertEqual(picked[:4], ["0.jpg", "1.jpg", "2.jpg", "3.jpg"])
        self.assertEqual((len(picked), len(set(picked))), (12, 12))
        self.assertLess(len(fc.sheet(self.run, fc.pick(self.slots))), 120_000)


if __name__ == "__main__":
    unittest.main()
