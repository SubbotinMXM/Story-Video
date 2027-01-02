"""«Требует внимания»: записи открываются и закрываются сами, пока они не исправлены, новую генерацию не запустить."""

from __future__ import annotations

import _isolate  # noqa: F401  (до импорта engine)

import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

from server import attention as at

CH, CH2 = "p1/UC1", "p1/UC2"
NOW = time.time()


def names(keys):
    return [f"@{k}" for k in keys]


def publish(job="j1", status="done", channels=None, when=NOW, **params):
    return {"id": job, "kind": "publish", "status": status, "finished": when, "title": "Выкладка", "error": "",
            "params": {"section": "slides", "channels": list(channels or {}), **params},
            "state": {"channels": channels or {}, "materials": {"title": "Ролик"}}}


def done(url, *notes, hours=72):
    at_ = (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()
    return {"status": "done", "url": url, "publish_at": at_, "notes": list(notes)}


def fix(url, status="done", when=NOW + 1, job="f1", error=""):
    return {"id": job, "kind": "fixvideo", "status": status, "finished": when, "title": "Доделать", "error": error,
            "params": {"channel": CH, "url": url, "cover": {"file": "x"}}, "state": {}}


class AttentionTests(unittest.TestCase):
    def setUp(self) -> None:
        at._FILE.unlink(missing_ok=True)

    def items(self, jobs=()):
        return at.snapshot(list(jobs), names)["items"]

    def test_missing_cover_stays_until_fixed(self) -> None:
        at.observe(publish(channels={CH: done("u1", "без обложки — поставишь сам в Studio")}))
        self.assertEqual([i["kind"] for i in self.items()], ["cover"])
        at.observe(fix("u1", "failed", error="обложка не прошла проверку портретов"))
        self.assertEqual(len(self.items()), 1)
        at.observe(fix("u1", when=NOW + 5))
        self.assertEqual(self.items(), [])

    def test_cover_fixed_while_upload_still_running_is_not_reopened(self) -> None:
        at.observe(fix("u1", when=NOW - 100))
        at.observe(publish(channels={CH: done("u1", "без обложки — поставишь сам в Studio")}))
        self.assertEqual(self.items(), [])

    def test_cover_switched_off_by_user_is_not_a_problem(self) -> None:
        at.observe(publish(channels={CH: done("u1", "без обложки — поставишь сам в Studio")}, make_cover=False))
        self.assertEqual(self.items(), [])

    def test_failed_upload_closes_after_resume(self) -> None:
        bad = {CH: {"status": "failed", "error": "что-то странное"}, CH2: done("u2")}
        at.observe(publish(status="failed", channels=bad))
        self.assertEqual([i["channels"] for i in self.items()], [[CH]])
        at.observe(publish(channels={CH: done("u1"), CH2: done("u2")}, when=NOW + 9))
        self.assertEqual(self.items(), [])

    def test_retry_in_progress_is_not_recorded(self) -> None:
        at.observe(publish(status="queued", channels={CH: {"status": "failed", "error": "timeout"}}))
        self.assertEqual(self.items(), [])

    def test_three_problems_on_any_channels_stop_new_videos(self) -> None:
        for n in range(3):
            self.assertEqual(at.blocked_text([]), "")
            at.observe(publish(f"j{n}", channels={f"p{n}/UC{n}": done(f"u{n}", "без обложки")}))
        self.assertIn("(3)", at.blocked_text([]))
        self.assertTrue(at.resolve("cover:u0"))
        self.assertEqual(at.blocked_text([]), "")

    def test_problem_being_fixed_blocks_until_it_is_fixed(self) -> None:
        for n in range(3):
            at.observe(publish(f"j{n}", channels={CH: done(f"u{n}", "без обложки")}))
        jobs = [{"id": "f", "kind": "fixvideo", "status": "running", "retry_at": None, "params": {"url": "u1"}}]
        self.assertIn("(3)", at.blocked_text(jobs))
        at.observe(fix("u1"))
        self.assertEqual(at.blocked_text([]), "")

    def test_network_failures_are_listed_but_do_not_block(self) -> None:
        for n, err in enumerate(("net::ERR_CONNECTION_RESET timeout", "AdsPower: connect ETIMEDOUT 1.2.3.4:443",
                                 "HTTP Error 403: Forbidden", "достигнут лимит загрузок", "Connection error.")):
            at.observe(publish(f"n{n}", "failed", {CH: {"status": "failed", "error": err}}))
        self.assertEqual((len(self.items()), at.blocked_text([])), (5, ""))

    def test_broken_profiles_are_listed_but_do_not_block(self) -> None:
        data = at._load()
        for n in range(6):
            at._open(data["items"], f"account:{n}", NOW, kind="account", tag="x", cause="", text="", steps=[], channels=[],
                     title="", url="", publish_at="", job_id="")
        at._save(data)
        self.assertEqual((len(self.items()), at.blocked_text([])), (6, ""))

    def test_urgent_when_video_goes_out_soon(self) -> None:
        at.observe(publish("a", channels={CH: done("far", "без обложки", hours=72)}))
        at.observe(publish("b", channels={CH: done("soon", "без обложки", hours=5)}))
        self.assertEqual([(i["url"], i["urgent"]) for i in self.items()], [("soon", True), ("far", False)])

    def test_manual_resolve_is_signed_and_not_reopened_by_old_result(self) -> None:
        snap = publish("j1", "failed", {CH: {"status": "failed", "error": "странное"}})
        at.observe(snap)
        self.assertTrue(at.resolve(f"upload:j1:{CH}"))
        self.assertFalse(at.resolve(f"upload:j1:{CH}"))
        at.observe(snap)
        self.assertEqual(self.items(), [])
        self.assertTrue(at._load()["items"][f"upload:j1:{CH}"]["closed_by"])

    def test_failed_rewrite_counts_for_its_channels_and_goes_with_the_job(self) -> None:
        at.observe({"id": "r", "kind": "rewrite", "status": "failed", "finished": NOW, "title": "Рерайт", "error": "сбой",
                    "params": {"section": "slides", "_settings": {"slides_publish": True, "slides_publish_channels": [CH]}}})
        self.assertEqual(self.items()[0]["channels"], [CH])
        at.forget_job("r")
        self.assertEqual(self.items(), [])

    def test_accounts_login_at_once_but_proxy_only_when_it_lasts(self) -> None:
        def run(error, synced):
            entry = SimpleNamespace(id="p1", missing=False, channels=[SimpleNamespace(id="UC1")], label=lambda: "№1")
            stats = {"UC1": SimpleNamespace(profile_id="p1", error=error, synced_at=synced)}
            with mock.patch("engine.publish.registry.load", return_value={"p1": entry}), \
                    mock.patch("engine.publish.analytics.load", return_value=stats):
                at.observe({"id": "a", "kind": "analytics", "status": "done", "finished": time.time(), "params": {}, "state": {}})
            return [i["kind"] for i in self.items()]

        self.assertEqual(run("youtube.com не открылся", NOW - 3600), [])
        self.assertEqual(run("youtube.com не открылся", NOW - 3 * 86400), ["account"])
        self.assertEqual(run("", NOW), [])
        self.assertEqual(run("в профиле не выполнен вход в Google", NOW), ["account"])


class BlockApiTests(unittest.TestCase):
    def setUp(self) -> None:
        from fastapi.testclient import TestClient

        from server.app import app

        at._FILE.unlink(missing_ok=True)
        self.client = TestClient(app)
        for n in range(3):
            at.observe(publish(f"j{n}", channels={CH: done(f"u{n}", "без обложки")}))

    def post(self):
        item = {"kind": "rewrite", "params": {"section": "slides", "text": "рассказ " * 50}}
        with mock.patch("server.app._enqueue", return_value=[]) as enqueue:
            return self.client.post("/api/jobs", json=[item]).status_code, enqueue.called

    def test_every_way_to_start_new_videos_is_refused(self) -> None:
        self.assertEqual(self.post(), (423, False))
        r = self.client.post("/api/rewrite/channels", json={"channels": ["https://youtube.com/@a"], "params": {"section": "slides"}})
        self.assertEqual(r.status_code, 423)
        tpl = {"id": "x", "name": "x", "section": "slides",
               "settings": {"slides_source_kind": "channels", "slides_rewrite_channels": "https://youtube.com/@a"}}
        with mock.patch("server.templates.get", return_value=tpl):
            r = self.client.post("/api/templates/x/launch", json={"count": 1})
        self.assertEqual(r.status_code, 423, r.text)

    def test_started_work_can_be_finished_while_stopped(self) -> None:
        with mock.patch("server.app._enqueue", return_value=[]):
            for kind in ("cover", "publish", "fixvideo", "slides_resume", "slides_render"):
                self.assertEqual(self.client.post("/api/jobs", json=[{"kind": kind, "params": {}}]).status_code, 200, kind)

    def test_list_and_resolve(self) -> None:
        data = self.client.get("/api/attention").json()
        self.assertEqual((data["count"], data["blocked"]), (3, True))
        self.assertTrue(self.client.post("/api/attention/resolve", json={"id": data["items"][0]["id"]}).json()["ok"])
        self.assertEqual(self.post(), (200, True))


if __name__ == "__main__":
    unittest.main()
