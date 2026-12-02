import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from engine.publish import nexlev


class NexLevTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = mock.patch.dict(os.environ, {"STORY_VIDEO_PUBLISH_DIR": str(self.root / "publish"),
                                           "STORY_VIDEO_ADSPOWER_DIR": str(self.root / "ads")})
        env.start()
        self.addCleanup(env.stop)

    def profile(self, with_extension: bool) -> None:
        base = self.root / "ads" / "cache" / "p1_x" / "Default" / "Extensions"
        (base / (nexlev.EXTENSION_ID if with_extension else "other")).mkdir(parents=True, exist_ok=True)

    def test_detects_extension_on_disk(self) -> None:
        self.assertIsNone(nexlev.has_extension("p1"))  # профиля на диске нет — не понять
        self.profile(False)
        self.assertIs(nexlev.has_extension("p1"), False)
        self.profile(True)
        self.assertIs(nexlev.has_extension("p1"), True)

    def test_blocks_until_extension_appears(self) -> None:
        self.profile(False)
        nexlev.mark_missing("UC1", "p1", "№1 Канал")
        self.assertTrue(nexlev.blocked("UC1"))
        self.assertEqual([w["label"] for w in nexlev.warnings()], ["№1 Канал"])
        self.profile(True)
        self.assertFalse(nexlev.blocked("UC1"))
        self.assertEqual(nexlev.warnings(), [])

    def test_probes_again_after_a_while(self) -> None:
        nexlev.mark_missing("UC1", "p1", "№1")  # по файлам не понять
        self.assertTrue(nexlev.blocked("UC1"))
        with mock.patch.object(nexlev.time, "time", return_value=time.time() + nexlev.PROBE_SEC + 1):
            self.assertFalse(nexlev.blocked("UC1"))

    def test_warns_in_advance_for_monetized_channel(self) -> None:
        self.profile(True)
        nexlev.mark_ok("UC1", "p1", "№1")
        self.assertEqual(nexlev.warnings(), [])
        for p in (self.root / "ads" / "cache" / "p1_x" / "Default" / "Extensions").iterdir():
            p.rmdir()
        self.assertEqual(len(nexlev.warnings()), 1)
        nexlev.forget("UC1")
        self.assertEqual(nexlev.warnings(), [])


if __name__ == "__main__":
    unittest.main()
