"""Полоса прогресса задачи с переводами и сообщение «жду очереди»."""

from __future__ import annotations

import _isolate  # noqa: F401  (до импорта engine)

import threading
import unittest

from engine.core import throttle


class WaitMessageTests(unittest.TestCase):
    def test_waiting_job_tells_why(self) -> None:
        msgs: list[str] = []
        started = threading.Event()
        release = threading.Event()

        def holder() -> None:
            with throttle.heavy_stage("Первый"):
                started.set()
                release.wait(5)

        t = threading.Thread(target=holder)
        t.start()
        started.wait(5)
        threading.Timer(0.3, release.set).start()
        with throttle.heavy_stage("Ролик ES", on_wait=msgs.append):
            pass
        t.join()
        self.assertEqual(len(msgs), 1)
        self.assertIn("жду очереди", msgs[0])
        self.assertIn("Ролик ES", msgs[0])

    def test_no_message_when_free(self) -> None:
        msgs: list[str] = []
        with throttle.heavy_stage("Ролик EN", on_wait=msgs.append):
            pass
        self.assertEqual(msgs, [])


if __name__ == "__main__":
    unittest.main()
