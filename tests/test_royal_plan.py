"""Подписка RoyalTechno: остаток генераций, подсветка, понятная ошибка «лимит кончился»."""

from __future__ import annotations

import _isolate  # noqa: F401  (до импорта engine)

import sys
import unittest
from pathlib import Path
from unittest import mock

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine.slides import ai_gen, royal_plan as rp
from engine.slides.ai_fill import reason_of

# настоящий ответ /v1/account после покупки «Nano Banana 500» (15.12.2026), без ключа
ACCOUNT = {
    "balance_usd_cents": 0, "balance_usd": "$0.00",
    "plans": [{"plan_id": "nano_500", "name": "Nano Banana 500", "family": "nano_banana",
               "expires_at": "2027-01-14T11:12:29Z", "days_left": 30}],
    "paused_plans": [], "unlimited": [],
    "daily": [{"kind": "nano_banana", "label": "Nano Banana 3 / 2.1", "limit": 500, "used_today": 0,
               "remaining_today": 500, "reset_at": "2026-12-15T22:00:00Z"}],
    "allowances": [],
}


def account(**daily) -> dict:
    d = {**ACCOUNT["daily"][0], **daily}
    return {**ACCOUNT, "daily": [d]}


class ParseTest(unittest.TestCase):
    def test_real_account(self) -> None:
        st = rp.parse(ACCOUNT)
        q = st.quota()
        self.assertEqual((q.limit, q.remaining, q.period), (500, 500, "day"))
        self.assertEqual(rp.level(st), "ok")
        self.assertEqual(rp.summary(st), "Nano Banana 500: осталось 500 из 500 на сегодня, подписка ещё 30 дн.")
        self.assertEqual(rp.warnings(st), [])
        out = st.to_dict()
        self.assertEqual(out["image"]["remaining"], 500)
        self.assertEqual(out["image"]["plan"], "Nano Banana 500")
        self.assertEqual(out["level"], "ok")

    def test_levels(self) -> None:
        self.assertEqual(rp.level(rp.parse(account(used_today=480, remaining_today=20))), "low")
        st = rp.parse(account(used_today=500, remaining_today=0))
        self.assertEqual(rp.level(st), "out")
        self.assertIn("исчерпан: 500 из 500", rp.warnings(st)[0])
        self.assertIn("$0.00", rp.warnings(st)[0])
        self.assertEqual(rp.level(rp.parse({"balance_usd_cents": 500})), "none", "без подписки — значка нет")
        self.assertEqual(rp.level(rp.PlanStatus(error="нет связи")), "error")

    def test_plan_ending_soon_is_highlighted(self) -> None:
        acc = {**ACCOUNT, "plans": [{**ACCOUNT["plans"][0], "days_left": 2}]}
        st = rp.parse(acc)
        self.assertEqual(rp.level(st), "low")
        self.assertIn("кончается через 2 дн.", " ".join(rp.warnings(st)))

    def test_monthly_allowance_is_tighter(self) -> None:
        acc = {**ACCOUNT, "allowances": [{"kind": "nano_banana", "label": "Nano Banana", "limit": 15000,
                                          "remaining": 12, "reset_at": "2027-01-14T11:12:29Z"}]}
        q = rp.parse(acc).quota()
        self.assertEqual((q.period, q.remaining), ("month", 12))
        self.assertIn("до конца периода", q.phrase())

    def test_unknown_fields_do_not_break(self) -> None:
        st = rp.parse({"daily": [None, {"kind": "veo"}], "allowances": ["x", {}], "plans": [1]})
        self.assertTrue(st.ok)
        self.assertIsNone(st.quota())


class LimitErrorTest(unittest.TestCase):
    """Генерацию не приняли из-за кончившегося лимита — понятная причина, и отправка останавливается (« 402»)."""

    def _client(self, account_json: dict, status: int = 402) -> ai_gen.RoyalClient:
        def fake(req: httpx.Request) -> httpx.Response:
            if req.url.path == "/v1/account":
                return httpx.Response(200, json=account_json)
            return httpx.Response(status, json={"error": {"code": "daily_limit", "message": "limit reached"}})

        p = mock.patch.object(ai_gen, "_TRANSPORT", httpx.MockTransport(fake))
        p.start()
        self.addCleanup(p.stop)
        s = mock.patch.object(ai_gen.time, "sleep", lambda *_: None)
        s.start()
        self.addCleanup(s.stop)
        return ai_gen.RoyalClient("k")

    def test_exhausted_limit_explained(self) -> None:
        c = self._client(account(used_today=500, remaining_today=0))
        with self.assertRaises(ai_gen.AiGenError) as err:
            c.submit("nano-banana-2", {"prompt": "x"}, "id1")
        msg = str(err.exception)
        self.assertIn("лимит подписки RoyalTechno", msg)
        self.assertIn("500 из 500", msg)
        self.assertIn(" 402", msg, "по « 402» генерация дальше не отправляется")
        self.assertEqual(reason_of(msg), "кончился лимит подписки RoyalTechno")

    def test_429_limit_is_not_endless_queue_wait(self) -> None:
        c = self._client(account(used_today=500, remaining_today=0), status=429)
        with self.assertRaises(ai_gen.AiGenError) as err:
            c.submit("nano-banana-2", {"prompt": "x"}, "id1")
        self.assertNotEqual(str(err.exception), "queue_full")

    def test_money_402_with_limit_left_stays_money(self) -> None:
        c = self._client(account())
        with self.assertRaises(ai_gen.AiGenError) as err:
            c.submit("veo-3.1", {"prompt": "x"}, "id1")
        self.assertNotIn("лимит подписки", str(err.exception))
        self.assertIn(" 402", str(err.exception))

    def test_ping_shows_remaining(self) -> None:
        self._client(account(used_today=20, remaining_today=480))
        self.assertIn("осталось 480 из 500 на сегодня", ai_gen.ping("k"))


class StatusTest(unittest.TestCase):
    def test_offline_and_no_key(self) -> None:
        self.assertEqual(rp.status("").error, "нет ключа")
        with mock.patch.dict("os.environ", {"STORY_VIDEO_ROYAL_OFFLINE": "1"}):
            self.assertFalse(rp.status("k").ok)

    def test_cached(self) -> None:
        calls = []

        def fake(req: httpx.Request) -> httpx.Response:
            calls.append(req.url.path)
            return httpx.Response(200, json=ACCOUNT)

        rp.forget()
        with mock.patch.object(ai_gen, "_TRANSPORT", httpx.MockTransport(fake)), \
                mock.patch.dict("os.environ", {"STORY_VIDEO_ROYAL_OFFLINE": ""}):
            self.assertTrue(rp.status("k").ok)
            rp.status("k")
            self.assertEqual(len(calls), 1, "второй раз — из кэша")
            rp.status("k", fresh=True)
            self.assertEqual(len(calls), 2)
        rp.forget()


if __name__ == "__main__":
    unittest.main()


class FloorWaitsForLimitTest(unittest.TestCase):
    """Мало кадров при исчерпанном дневном лимите картинок — ждём сброса (retry_at), а не тратим попытки."""

    def _req(self, model: str = "nano-banana-2.1"):
        from types import SimpleNamespace

        return SimpleNamespace(ai=ai_gen.AiConfig(api_key="k", image_model=model))

    def _status(self, remaining: int, reset: str = "2099-01-01T22:00:00Z"):
        st = rp.PlanStatus(ok=True)
        st.quotas = [rp.Quota("nano_banana", "Nano Banana", "day", 500, 500 - remaining, remaining, reset)]
        return st

    def test_exhausted_limit_waits_until_reset(self) -> None:
        from datetime import datetime

        from engine.slides import media_pipeline as mp

        with mock.patch.object(rp, "status", lambda *a, **k: self._status(0)):
            with self.assertRaises(mp.MediaWait) as caught:
                mp._wait_for_ai_limit(self._req(), mp.MediaError("Разных кадров в ролике 51 — нужно не меньше 80."))
        reset = datetime.fromisoformat("2099-01-01T22:00:00+00:00").timestamp()
        self.assertEqual(caught.exception.retry_at, reset + mp.LIMIT_RESET_PAD_SEC)
        self.assertIn("Разных кадров", str(caught.exception))

    def test_limit_left_or_no_ai_keeps_usual_error(self) -> None:
        from engine.slides import media_pipeline as mp

        err = mp.MediaError("мало кадров")
        with mock.patch.object(rp, "status", lambda *a, **k: self._status(5)):
            self.assertIsNone(mp._wait_for_ai_limit(self._req(), err))
        with mock.patch.object(rp, "status", lambda *a, **k: self.fail("AI выключен — лимит не спрашиваем")):
            self.assertIsNone(mp._wait_for_ai_limit(self._req(model=""), err))
        with mock.patch.object(rp, "status", lambda *a, **k: self._status(0, "2000-01-01T00:00:00Z")):
            self.assertIsNone(mp._wait_for_ai_limit(self._req(), err))
