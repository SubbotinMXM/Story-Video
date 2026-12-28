"""Сторож связи: отключился VPN — очередь на паузе без траты попыток, VPN переподключается, связь вернулась — работа идёт."""

from __future__ import annotations

import _isolate  # noqa: F401  (до импорта engine)

import threading
import time
import unittest
from unittest import mock

from engine.core import netguard
from server import jobs as jobs_mod
from test_core_runtime import _ManagerCase, _wait


class _NetCase(unittest.TestCase):
    def setUp(self) -> None:
        netguard._set(True, "")
        self.addCleanup(netguard._set, True, "")
        p = mock.patch.object(netguard, "_notify", lambda *a: None)
        p.start()
        self.addCleanup(p.stop)


class StateTests(_NetCase):
    def test_down_and_back_notifies_listeners_once(self) -> None:
        seen: list[bool] = []
        netguard.on_change(lambda s: seen.append(s["up"]))
        netguard._set(False, "ConnectTimeout")
        netguard._set(False, "ConnectTimeout")  # тот же обрыв — без повторного события
        self.assertTrue(netguard.is_down())
        self.assertEqual(netguard.snapshot()["reason"], "ConnectTimeout")
        self.assertGreater(netguard.snapshot()["down_since"], 0)
        netguard._set(True, "")
        self.assertFalse(netguard.is_down())
        self.assertEqual(seen, [False, True])
        self.assertEqual(netguard.snapshot()["down_since"], 0)

    def test_check_now_is_off_in_tests(self) -> None:
        with mock.patch.object(netguard, "probe", side_effect=AssertionError("в тестах — без сети")):
            self.assertTrue(netguard.check_now())

    def test_check_now_confirms_outage_twice(self) -> None:
        with mock.patch.dict("os.environ", {"STORY_VIDEO_NO_NETGUARD": ""}), \
             mock.patch.object(netguard, "CONFIRM_DELAY", 0), \
             mock.patch.object(netguard, "probe", side_effect=[(False, "x"), (True, "")]) as probe:
            self.assertTrue(netguard.check_now(), "одна неудача — ещё не обрыв")
            self.assertEqual(probe.call_count, 2)
        with mock.patch.dict("os.environ", {"STORY_VIDEO_NO_NETGUARD": ""}), \
             mock.patch.object(netguard, "CONFIRM_DELAY", 0), \
             mock.patch.object(netguard, "probe", return_value=(False, "ERR_FAILED")):
            self.assertFalse(netguard.check_now())
        self.assertTrue(netguard.is_down())


class RepairTests(_NetCase):
    def test_connect_first_then_restart_vpn_app(self) -> None:
        calls: list[str] = []
        app = ("Happ", "/Applications/Happ.app", "happ://connect")
        with mock.patch.object(netguard, "vpn_app", return_value=app), \
             mock.patch.object(netguard, "_connect", lambda *a: calls.append("connect")), \
             mock.patch.object(netguard, "_restart", lambda *a: calls.append("restart")):
            netguard._set(False, "x")
            netguard._state.down_since -= netguard.RESTART_AFTER + 1  # долго не было связи ещё до выкладки
            netguard._repair({}, lambda: True)
            netguard._repair({}, lambda: True)  # минута ещё не прошла — не дёргаем VPN снова
            self.assertEqual(calls, ["connect"])
            netguard._state.repair_since -= netguard.RESTART_AFTER + 1
            netguard._state.last_connect = 0
            netguard._repair({}, lambda: True)
            self.assertEqual(calls, ["connect", "restart"], "«подключиться» не помогло — перезапуск приложения VPN")
            netguard._state.last_connect = 0
            netguard._repair({}, lambda: True)
            self.assertEqual(calls[-1], "connect", "перезапуск — не чаще раза в 15 мин, между ними — «подключиться»")
        self.assertEqual(netguard.snapshot()["restarts"], 1)

    def test_reconnect_can_be_turned_off(self) -> None:
        self.assertIsNone(netguard.vpn_app({"vpn_reconnect": False}))
        self.assertIsNone(netguard.vpn_app({"vpn_app": "НетТакого"}))

    def test_happ_does_not_connect_if_publish_ended_while_app_was_opening(self) -> None:
        with mock.patch.object(netguard, "_running", return_value=False), \
                mock.patch.object(netguard.time, "sleep"), mock.patch.object(netguard.subprocess, "run") as run:
            netguard._connect("Happ", "/Applications/Happ.app", "happ://connect", mock.Mock(side_effect=[True, True, False]))
        self.assertEqual(run.call_args.args[0], ["open", "-g", "-a", "/Applications/Happ.app"])
        self.assertEqual(run.call_count, 1)


class QueueTests(_NetCase, _ManagerCase):
    def setUp(self) -> None:
        _NetCase.setUp(self)
        _ManagerCase.setUp(self)

    def test_outage_failure_waits_for_network_without_spending_retries(self) -> None:
        runs: list[int] = []

        def builder(kind, params, state):
            def run(job, progress, cancel):
                runs.append(1)
                if len(runs) == 1:
                    raise RuntimeError("Page.goto: net::ERR_FAILED")
                return {"summary": "ок"}

            return "Выкладка", run

        m = jobs_mod.JobManager(builder)
        def check(**kw):  # к старту связь есть, пропала во время работы
            netguard._set(not runs, "ERR_FAILED")
            return not runs

        with mock.patch.object(netguard, "check_now", check):
            job = m.add(m.create("publish", {}))
            _wait(lambda: job.state.get("wait_net") and job.status == jobs_mod.QUEUED)
        self.assertNotIn("auto_retries", job.state, "обрыв связи — попытка не засчитана")
        self.assertIn("Нет связи с YouTube", job.message)
        time.sleep(0.3)
        self.assertEqual(len(runs), 1, "пока связи нет — задача не начинается")
        netguard._set(True, "")
        _wait(lambda: job.status == jobs_mod.DONE)
        self.assertEqual(len(runs), 2)
        self.assertNotIn("wait_net", job.state)

    def test_video_assembly_continues_without_youtube(self) -> None:
        ran: list[str] = []

        def builder(kind, params, state):
            def run(job, progress, cancel):
                ran.append(kind)
                return {}

            return kind, run

        m = jobs_mod.JobManager(builder)
        netguard._set(False, "x")
        pub = m.add(m.create("publish", {}))
        video = m.add(m.create("broll", {}))
        _wait(lambda: video.status == jobs_mod.DONE)
        time.sleep(0.2)
        self.assertEqual(ran, ["broll"], "ролик из текста собирается, выкладка ждёт YouTube")
        self.assertEqual(pub.status, jobs_mod.QUEUED)
        netguard._set(True, "")
        _wait(lambda: pub.status == jobs_mod.DONE)

    def test_retry_at_dropped_when_network_returns(self) -> None:
        started = threading.Event()

        def builder(kind, params, state):
            def run(job, progress, cancel):
                started.set()
                return {}

            return "Х", run

        m = jobs_mod.JobManager(builder)
        netguard._set(False, "x")
        job = m.create("publish", {})
        job.state.update(wait_net=True, retry_at=time.time() + 3600)
        m.add(job)
        time.sleep(0.2)
        self.assertFalse(started.is_set())
        netguard._set(True, "")
        self.assertTrue(started.wait(3), "связь вернулась — не ждём часовую паузу")

    def test_profile_task_waits_for_vpn_before_start(self) -> None:
        """28.12.2026: VPN выключен — аналитика началась и три часа открывала профили впустую."""
        runs: list[str] = []

        def builder(kind, params, state):
            return kind, lambda *a: runs.append(kind) or {}

        m = jobs_mod.JobManager(builder)
        down = lambda **kw: (netguard._set(False, "x"), False)[1]  # noqa: E731
        with mock.patch.object(netguard, "check_now", side_effect=down) as check:
            job = m.add(m.create("analytics", {}))
            _wait(lambda: job.state.get("wait_net") and job.status == jobs_mod.QUEUED)
            check.assert_called_with(studio=True)
            self.assertTrue(m.needs_vpn(), "пока задача ждёт связь, сторож поднимает VPN")
        self.assertEqual((runs, job.attempts), ([], 0), "профили не открывались, попытка не потрачена")
        netguard._set(True, "")
        _wait(lambda: job.status == jobs_mod.DONE)
        self.assertEqual((runs, job.attempts), (["analytics"], 1))

    def test_only_active_or_ready_profile_task_needs_vpn(self) -> None:
        m = jobs_mod.JobManager(lambda kind, params, state: (kind, lambda *a: {}))
        with m._lock:
            link = m.create("rewrite", {})
            link.status = jobs_mod.RUNNING
            m._jobs.append(link)
            self.assertTrue(m.needs_net())
            self.assertFalse(m.needs_vpn(), "рерайт по ссылке VPN не включает")
            analytics = m.create("analytics", {})
            analytics.status = jobs_mod.RUNNING
            m._jobs.append(analytics)
            self.assertTrue(m.needs_vpn())
            analytics.status = jobs_mod.DONE
            pub = m.create("publish", {})
            pub.status = jobs_mod.QUEUED
            pub.state["retry_at"] = time.time() + 3600
            m._jobs.append(pub)
            self.assertFalse(m.needs_vpn(), "будущий повтор не должен включать VPN")
            pub.state.pop("retry_at")
            self.assertTrue(m.needs_vpn(), "выкладка может ждать сеть ещё до старта")
            pub.status = jobs_mod.RUNNING
            self.assertTrue(m.needs_vpn())
            pub.cancel.cancel()
            self.assertFalse(m.needs_vpn())
            m._jobs.clear()


class MemoryTests(_ManagerCase):
    def test_second_heavy_video_waits_when_memory_is_tight(self) -> None:
        gate = threading.Event()
        order: list[str] = []

        def builder(kind, params, state):
            def run(job, progress, cancel):
                order.append(params["n"])
                if params["n"] == "1":
                    gate.wait(3)
                return {}

            return params["n"], run

        box: dict = {}

        def tight(need=0):  # память занимает только наш первый ролик: доделался — освободилась
            m = box.get("m")
            return bool(m) and any(j.status == jobs_mod.RUNNING and j.kind in jobs_mod.HEAVY_KINDS for j in m._jobs)

        with mock.patch.object(jobs_mod.memguard, "tight", tight), \
             mock.patch.object(jobs_mod.memguard, "describe", return_value="свободно 2 из 16 ГБ"):
            m = box["m"] = jobs_mod.JobManager(builder)
            a = m.add(m.create("slides_full", {"n": "1"}))
            b = m.add(m.create("slides_full", {"n": "2"}))
            r = m.add(m.create("rewrite", {"n": "r"}))
            _wait(lambda: r.status == jobs_mod.DONE)
            self.assertEqual(b.status, jobs_mod.QUEUED, "второй ролик ждёт, пока освободится память")
            gate.set()
            _wait(lambda: b.status == jobs_mod.DONE, timeout=20)
        self.assertEqual(a.status, jobs_mod.DONE)


class StudioOfflineTests(unittest.TestCase):
    def test_browser_error_page_means_no_connection(self) -> None:
        from engine.publish.studio_kit import no_connection

        page = mock.Mock(url="chrome-error://chromewebdata/")
        self.assertEqual(no_connection(page, TimeoutError("Page.goto: Timeout 30000ms exceeded.")),
                         "страница ошибки браузера")
        self.assertEqual(no_connection(mock.Mock(url="https://studio.youtube.com"),
                                       RuntimeError("Page.goto: net::ERR_TIMED_OUT at https://x")), "ERR_TIMED_OUT")
        self.assertEqual(no_connection(mock.Mock(url="https://studio.youtube.com"), TimeoutError("locator")), "")

    def test_no_connection_is_transient(self) -> None:
        self.assertTrue(jobs_mod.is_transient(RuntimeError("шаг «x»: нет связи с YouTube — браузер не открыл страницу")))


class IdleTests(_NetCase):
    def test_idle_queue_does_not_touch_vpn(self) -> None:
        """Очередь пуста — человек выключил VPN сам: сторож не проверяет связь и не просит Happ подключиться."""
        netguard._set(False, "ConnectTimeout")
        calls = {"probe": 0, "repair": 0}

        def probe(*a, **k):
            calls["probe"] += 1
            return False, "x"

        stop = threading.Event()

        def fake_wait(timeout=None):
            stop.set()
            raise SystemExit  # один оборот цикла

        with mock.patch.object(netguard, "probe", probe), \
                mock.patch.object(netguard, "_repair", lambda *a: calls.__setitem__("repair", calls["repair"] + 1)), \
                mock.patch.object(netguard.time, "sleep", lambda s: None), \
                mock.patch.object(netguard._wake, "wait", fake_wait), \
                mock.patch.dict("os.environ", {}, clear=False), \
                mock.patch.object(netguard, "enabled", lambda: True), \
                mock.patch.object(netguard.sys, "platform", "darwin"):
            import os
            os.environ.pop("STORY_VIDEO_NO_BACKGROUND", None)
            with self.assertRaises(SystemExit):
                netguard.loop(lambda: {}, lambda: False, lambda: False)
        self.assertEqual(calls, {"probe": 0, "repair": 0})
        self.assertFalse(netguard.is_down(), "без задач плашка «нет доступа» не висит")

    def test_rewrite_checks_network_without_opening_happ(self) -> None:
        with mock.patch.dict("os.environ", {"STORY_VIDEO_NO_BACKGROUND": ""}), \
                mock.patch.object(netguard.sys, "platform", "darwin"), \
                mock.patch.object(netguard, "enabled", return_value=True), \
                mock.patch.object(netguard.time, "sleep"), \
                mock.patch.object(netguard._wake, "wait", side_effect=SystemExit), \
                mock.patch.object(netguard, "probe", return_value=(False, "x")) as probe, \
                mock.patch.object(netguard, "_repair") as repair, mock.patch.object(netguard, "_connect") as connect:
            with self.assertRaises(SystemExit):
                netguard.loop(lambda: {}, lambda: True, lambda: False)
        self.assertEqual(probe.call_args_list, [mock.call(studio=False)] * 2)
        repair.assert_not_called()
        connect.assert_not_called()
        self.assertIn("жду восстановления", netguard.snapshot()["action"])

    def test_publish_checks_studio_and_keeps_happ_connected_even_when_reachable(self) -> None:
        app = ("Happ", "/Applications/Happ.app", "happ://connect")
        allowed = lambda: True
        with mock.patch.dict("os.environ", {"STORY_VIDEO_NO_BACKGROUND": ""}), \
                mock.patch.object(netguard.sys, "platform", "darwin"), \
                mock.patch.object(netguard, "enabled", return_value=True), \
                mock.patch.object(netguard.time, "sleep"), \
                mock.patch.object(netguard._wake, "wait", side_effect=SystemExit), \
                mock.patch.object(netguard, "probe", return_value=(True, "")) as probe, \
                mock.patch.object(netguard, "vpn_app", return_value=app), mock.patch.object(netguard, "_connect") as connect:
            with self.assertRaises(SystemExit):
                netguard.loop(lambda: {}, lambda: True, allowed)
        probe.assert_called_once_with(studio=True)
        connect.assert_called_once_with(*app, allowed)


if __name__ == "__main__":
    unittest.main()
