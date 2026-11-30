"""Копии скорости: по две разом, цветовые подачи без RGB-фильтров (они втрое замедляли кодирование)."""

from __future__ import annotations

import _isolate  # noqa: F401  (до импорта engine)

import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from engine.core.cancel import CancelledError
from engine.slides import look_presets as lp
from engine.slides import speed_copies as sc


def _src(tmp: str) -> Path:
    p = Path(tmp) / "final.mp4"
    p.write_bytes(b"x")
    return p


class ParallelCopiesTests(unittest.TestCase):
    def _run(self, fake, count=5, cancel=None, on_progress=None):
        with tempfile.TemporaryDirectory() as tmp:
            src = _src(tmp)
            with mock.patch.object(sc, "probe_duration", return_value=100.0), \
                 mock.patch.object(sc, "has_audio_stream", return_value=True), \
                 mock.patch.object(sc, "probe_video_size", return_value=(1920, 1080)), \
                 mock.patch.object(sc, "_write_one", side_effect=fake):
                return sc.write_speed_copies(src, Path(tmp) / "out", count, cancel=cancel, on_progress=on_progress)

    def test_two_at_a_time_and_order_kept(self) -> None:
        live = {"now": 0, "max": 0}
        lock = threading.Lock()

        def fake(source, dest, pct, **kw):
            with lock:
                live["now"] += 1
                live["max"] = max(live["max"], live["now"])
            time.sleep(0.05)
            dest.write_bytes(b"v")
            with lock:
                live["now"] -= 1

        got = self._run(fake)
        self.assertEqual(live["max"], 2)
        self.assertEqual([p.name.split(" ")[0] for p in got], ["99", "101", "98", "102", "97"])

    def test_one_failure_stops_the_rest_and_raises(self) -> None:
        def fake(source, dest, pct, **kw):
            if pct == 101:
                raise RuntimeError("ffmpeg упал")
            for _ in range(100):
                if kw["cancel"].is_cancelled():
                    raise CancelledError("стоп")
                time.sleep(0.01)
            dest.write_bytes(b"v")

        with self.assertRaises(RuntimeError):
            self._run(fake)

    def test_progress_is_monotonic_and_ends_at_one(self) -> None:
        seen: list[float] = []

        def fake(source, dest, pct, **kw):
            for k in (0.3, 0.7, 1.0):
                kw["on_progress"](k, f"speed {pct}: {int(k * 100)}%")
            dest.write_bytes(b"v")

        self._run(fake, count=3, on_progress=lambda p, m: seen.append(p))
        self.assertEqual(seen[-1], 1.0)
        self.assertEqual(seen, sorted(seen))


class GradesTests(unittest.TestCase):
    def test_no_rgb_only_filters(self) -> None:
        for name, flt in lp.GRADES:
            self.assertNotIn("colorbalance", flt, name)

    def test_copy_looks_still_different(self) -> None:
        looks = [lp.copy_look("ролик", i, (1920, 1080)) for i in range(5)]
        self.assertEqual(len(set(looks)), 5)


if __name__ == "__main__":
    unittest.main()
