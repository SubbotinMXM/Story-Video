"""Выбор модели LLM: самая дешёвая по прайсу, точным задачам — самая дешёвая полная, запасные по цене."""

from __future__ import annotations

import _isolate  # noqa: F401  (до импорта engine)

import os
import time
import unittest
from pathlib import Path
from unittest import mock

import httpx
import openai

from engine.slides import llm_client, llm_models

PRICES = {"items": [
    {"model": "gpt-6-sol", "input_credits": 400, "output_credits": 2000},
    {"model": "gpt-6-luna", "input_credits": 80, "output_credits": 400},
    {"model": "gpt-image-2", "input_credits": None, "output_credits": None, "per_call_credits": 100},
    {"model": "gpt-6-astra", "input_credits": 2000, "output_credits": 10000},
]}


class ChainTests(unittest.TestCase):
    def test_cover_editors_use_full_model(self):
        for label in ("cover_title", "cover_title_pick", "cover_strength", "cover_natural", "cover_fresh_text"):
            self.assertEqual(llm_models.tier_of(label), "smart")
        for label in ("cover_analyze", "cover_pick", "cover_portraits"):
            self.assertEqual(llm_models.vision_tier(label), "smart")


    def setUp(self) -> None:
        env = mock.patch.dict(os.environ, {"STORY_VIDEO_LLM_OFFLINE": ""})
        env.start()
        self.addCleanup(env.stop)
        llm_models._memory.clear()
        self.addCleanup(llm_models._memory.clear)

    def _serve(self, handler):
        real = httpx.Client

        def client(*a, **kw):
            kw["transport"] = httpx.MockTransport(handler)
            return real(*a, **kw)

        p = mock.patch.object(llm_models.httpx, "Client", client)
        p.start()
        self.addCleanup(p.stop)
        w = mock.patch.object(llm_models, "_write_file", lambda *a: None)
        w.start()
        self.addCleanup(w.stop)
        r = mock.patch.object(llm_models, "_read_file", lambda *a: None)
        r.start()
        self.addCleanup(r.stop)

    def test_live_pricing_sorted_and_tiers(self) -> None:
        self._serve(lambda req: httpx.Response(200, json=PRICES) if req.url.path == "/api/pricing" else httpx.Response(404))
        self.assertEqual(llm_models.chain("https://svc.example/v1", "k", "light"), ["gpt-6-luna", "gpt-6-sol", "gpt-6-astra"])
        self.assertEqual(llm_models.chain("https://svc.example/v1", "k", "smart"), ["gpt-6-sol", "gpt-6-astra", "gpt-6-luna"])

    def test_no_pricing_endpoint_uses_model_list(self) -> None:
        def handler(req):
            if req.url.path == "/v1/models":
                return httpx.Response(200, json={"data": [{"id": "gpt-6-astra"}, {"id": "new-model"}, {"id": "gpt-6-luna"}]})
            return httpx.Response(404)

        self._serve(handler)
        self.assertEqual(llm_models.chain("https://svc.example/v1", "k", "light"), ["gpt-6-luna", "gpt-6-astra", "new-model"])

    def test_service_down_uses_builtin_prices(self) -> None:
        self._serve(lambda req: httpx.Response(500))
        self.assertEqual(llm_models.chain("https://svc.example/v1", "k", "light")[0], "gpt-6-luna")
        self.assertEqual(llm_models.chain("https://svc.example/v1", "k", "smart")[0], "gpt-6.1-sol")

    def test_tiers_by_task(self) -> None:
        self.assertEqual(llm_models.tier_of("judge_pool"), "smart")
        self.assertEqual(llm_models.tier_of("rewrite_review"), "smart")
        self.assertEqual(llm_models.tier_of("beat_queries_32"), "light")
        self.assertEqual(llm_models.tier_of("chapters"), "light")


class RealCostTests(unittest.TestCase):
    """Дешёвая по прайсу, но многословная модель на деле дороже — берём ту, что обходится дешевле."""

    ITEMS = [{"model": "glm-5.4", "input": 350, "output": 1100}, {"model": "gpt-6.1-sol", "input": 400, "output": 2000}]

    def setUp(self) -> None:
        import pathlib
        import tempfile

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.file = pathlib.Path(folder.name) / "spent.json"
        for p in (mock.patch.object(llm_models, "SPENT_FILE", self.file), mock.patch.object(llm_models, "_spent", None),
                  mock.patch.object(llm_models, "pricing", lambda *_a, **_k: list(self.ITEMS)),
                  mock.patch.dict(os.environ, {"STORY_VIDEO_LLM_OFFLINE": ""})):
            p.start()
            self.addCleanup(p.stop)

    def test_talkative_model_goes_last(self) -> None:
        self.assertEqual(llm_models.chain("u", "k", "smart")[0], "glm-5.4", "расход неизвестен — по прайсу")
        llm_models.note_spent("glm-5.4", 1000, 5000)
        self.assertEqual(llm_models.chain("u", "k", "smart")[0], "glm-5.4", "одного ответа мало, чтобы судить")
        llm_models.note_spent("glm-5.4", 100_000, 77_000)
        self.assertEqual(llm_models.chain("u", "k", "smart"), ["gpt-6.1-sol", "glm-5.4"])

    def test_remembered_after_restart_and_old_fades(self) -> None:
        llm_models.note_spent("glm-5.4", 100_000, 77_000)
        with mock.patch.object(llm_models, "_spent", None):
            self.assertEqual(llm_models.chain("u", "k", "smart")[0], "gpt-6.1-sol")
        llm_models.note_spent("m", llm_models.SPENT_KEEP + 2, 10)
        self.assertLess(llm_models._spent_all()["m"][0], llm_models.SPENT_KEEP)


class ClientFallbackTests(unittest.TestCase):
    def setUp(self) -> None:
        # отказавшие модели программа помнит до перезапуска — каждый тест с чистого листа
        llm_client._rejected.clear()
        self.addCleanup(llm_client._rejected.clear)
        llm_client._busy_until.clear()
        self.addCleanup(llm_client._busy_until.clear)

    def _client(self, handler, model=""):
        c = llm_client.LLMClient("k", model, "https://svc.example/v1")
        c._http = httpx.Client(transport=httpx.MockTransport(handler))
        c.client = openai.OpenAI(api_key="k", base_url="https://svc.example/v1", http_client=c._http, max_retries=0)
        c._sleep = lambda sec: None
        return c

    def _ok(self, text="ok"):
        return httpx.Response(200, json={"id": "x", "object": "chat.completion", "created": 0, "model": "m",
                                         "choices": [{"index": 0, "finish_reason": "stop",
                                                      "message": {"role": "assistant", "content": text}}]})

    def test_long_answer_comes_as_stream(self) -> None:
        """Ответ потоком (длинная генерация не обрывается прокси): куски склеиваются, расход токенов виден."""
        import json as _json

        sent = []

        def handler(request):
            body = _json.loads(request.content)
            sent.append(body)
            chunks = [{"id": "x", "object": "chat.completion.chunk", "created": 0, "model": "m",
                       "choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}]}
                      for piece in ("Первый ", "кусок, ", "второй.")]
            chunks.append({"id": "x", "object": "chat.completion.chunk", "created": 0, "model": "m", "choices": [],
                           "usage": {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13}})
            data = "".join(f"data: {_json.dumps(c, ensure_ascii=False)}\n\n" for c in chunks) + "data: [DONE]\n\n"
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=data.encode())

        out = self._client(handler, model="gpt-6-luna").complete(label="rewrite_part_1", system="s", user="u")
        self.assertEqual(out, "Первый кусок, второй.")
        self.assertTrue(sent[0]["stream"])

    def test_cheapest_first_and_next_on_missing_model(self) -> None:
        seen = []

        def handler(req):
            m = __import__("json").loads(req.content)["model"]
            seen.append(m)
            if m == "gpt-6-luna":
                return httpx.Response(404, json={"error": {"message": "The model gpt-6-luna does not exist"}})
            return self._ok(m)

        out = self._client(handler).complete(label="chapters", system="s", user="u")
        self.assertEqual(seen, ["gpt-6-luna", "gpt-5.6-luna"])
        self.assertEqual(out, "gpt-5.6-luna")

    def test_access_denied_model_goes_to_next(self) -> None:
        """19.12: сервис закрыл ключу одну модель (403 «Access denied») — следующая по цене, выкладка не падает."""
        seen = []

        def handler(req):
            m = __import__("json").loads(req.content)["model"]
            seen.append(m)
            if m == "gpt-6-luna":
                return httpx.Response(403, json={"error": {"message": "Access denied", "type": "invalid_request_error",
                                                           "code": "http_403"}})
            return self._ok(m)

        out = self._client(handler).complete(label="chapters", system="s", user="u")
        self.assertEqual(seen, ["gpt-6-luna", "gpt-5.6-luna"])
        self.assertEqual(out, "gpt-5.6-luna")

    def test_all_models_denied_is_said_plainly_and_forgotten(self) -> None:
        """28.12: сервис отказал всем моделям — понятная ошибка, а следующий запрос снова начинает с первой."""
        up, seen = [], []

        def handler(req):
            m = __import__("json").loads(req.content)["model"]
            seen.append(m)
            if up:
                return self._ok(m)
            return httpx.Response(403, json={"error": {"message": "Access denied", "code": "http_403"}})

        c = self._client(handler)
        with self.assertRaises(llm_client.LLMAccessError) as e:
            c.complete(label="chapters", system="s", user="u")
        self.assertIn("отказал во всех моделях", str(e.exception))
        self.assertGreater(len(seen), 1)
        up.append(1)
        self.assertEqual(c.complete(label="chapters", system="s", user="u"), "gpt-6-luna")

    def test_refused_key_is_said_plainly(self) -> None:
        c = self._client(lambda req: httpx.Response(401, json={"error": {"message": "Invalid API key"}}))
        with self.assertRaisesRegex(llm_client.LLMAccessError, "не принимает ключ") as e:
            c.complete(label="chapters", system="s", user="u")
        from server.report import diagnose

        self.assertEqual(diagnose(str(e.exception))["tag"], "key", "в итогах — про ключ, а не про деньги")

    def _subs(self, answers, ready=("claude_code", "codex")):
        """Подписки понарошку: answers — {engine: ответ или исключение}; → список вызовов."""
        from engine.rewrite import engines

        calls = []

        def run(engine, prompt, *, model="", cancel=None, timeout=None, images=None, talk=None, effort="", on_usage=None):
            calls.append((engine, model, prompt, images))
            if isinstance(answers[engine], Exception):
                raise answers[engine]
            return answers[engine]

        llm_client._no_access.clear()
        self.addCleanup(llm_client._no_access.clear)
        for p in (mock.patch.object(engines, "run_sub", run), mock.patch.object(engines, "note_limit", lambda e, x: None),
                  mock.patch.object(engines, "sub_available", lambda e: e in ready)):
            p.start()
            self.addCleanup(p.stop)
        return calls

    def test_no_money_goes_to_claude_and_back(self) -> None:
        """28.12: на dindindon кончились кредиты — выкладка не встаёт, запросы идут в Claude; пополнили — обратно."""
        calls, asked, up = self._subs({"claude_code": "от Claude", "codex": "от Codex"}), [], []

        def handler(req):
            asked.append(1)
            return self._ok("свой") if up else httpx.Response(401, json={"error": {"message": "Invalid API key"}})

        c = self._client(handler)
        for _ in range(2):
            self.assertEqual(c.complete(label="chapters", system="s", user="u"), "от Claude")
        self.assertEqual(len(asked), 1, "в сервис без денег каждый раз не стучимся")
        self.assertEqual(calls[0][:3], ("claude_code", "haiku", "s\n\n=====\n\nu"))
        up.append(1)
        key = (c.base_url, c.api_key)
        llm_client._no_access[key] = (llm_client.time.monotonic() - 1, "")
        self.assertEqual(c.complete(label="chapters", system="s", user="u"), "свой")

    def _codex_client(self):
        c = llm_client.LLMClient(*[llm_client.SUBS_LLM[i] for i in (0, 2, 1)])
        self.addCleanup(c.close)
        return c

    def test_service_work_goes_to_codex(self) -> None:
        """29.12: всё, что делал dindindon, делает Codex; сервис по ключу не трогаем."""
        calls = self._subs({"claude_code": "от Claude", "codex": "от Codex"})
        c = self._codex_client()
        with mock.patch.object(llm_client.LLMClient, "_chat_llm", side_effect=AssertionError("запрос в сервис по ключу")):
            for label in ("chapters", "rewrite_check", "rewrite_plan", "cover_title"):
                self.assertEqual(c.complete(label=label, system="s", user="u"), "от Codex")
            route = []
            self.assertEqual(c.complete_vision(label="judge", system="s", user_text="u", image_b64="aGk=",
                                               on_route=route.append), "от Codex")
        self.assertEqual({x[0] for x in calls}, {"codex"})
        self.assertEqual(calls[0][1], llm_models.CODEX_LIGHT)
        self.assertNotEqual(calls[1][1], llm_models.CODEX_LIGHT, "проверка текста — точной моделью")
        self.assertEqual(calls[-1][3], [(b"hi", "jpg")])
        models, effort = c.vision_route("judge", None)
        self.assertEqual(route, [(models[0], effort)], "по этому ответу проверка кадров помнит лист")

    def test_codex_frames_model_and_sheet(self) -> None:
        from engine.slides import judge_audit
        from engine.slides.judge import Judge
        from engine.slides.theme_plan import ThemePlan

        c = self._codex_client()
        with mock.patch.object(judge_audit, "use_light", lambda: True):
            self.assertEqual(c.chain("judge_pool", vision=True)[0], llm_models.CODEX_FRAMES)
        self.assertEqual(Judge(c, ThemePlan()).pool().size, llm_models.CODEX_SHEET)

    def test_codex_runs_lean_and_survives_other_version(self) -> None:
        """Служебный запрос — без инструментов Codex; версия не знает настроек — обычный запуск, работа не встаёт."""
        from engine.rewrite import engines

        cmds, spent = [], {}

        class Proc:
            def __init__(self, cmd, **_kw):
                self.cmd, self.returncode = cmd, 0
                cmds.append(cmd)

            def communicate(self, _text, timeout=None):
                if any("features." in x for x in self.cmd):
                    self.returncode = 1
                    return "", "Error: unknown configuration field `features.goals`"
                Path(self.cmd[self.cmd.index("-o") + 1]).write_text("ответ", encoding="utf-8")
                return '{"type":"turn.completed","usage":{"input_tokens":7}}', ""

        with (mock.patch.object(engines, "codex_binary", lambda: "codex"), mock.patch.object(engines, "_lean_ok", True),
              mock.patch.object(engines, "codex_status", lambda: {"logged_in": True}),
              mock.patch.object(engines.subprocess, "Popen", Proc)):
            out = engines.run_codex("з", model="m", effort="low", on_usage=spent.update)
            engines.run_codex("з", model="m", effort="low")
        self.assertEqual((out, spent), ("ответ", {"input_tokens": 7}))
        self.assertEqual(len(cmds), 3, "второй раз экономные настройки не пробуем")
        self.assertEqual(engines._codex_errors('{"type":"thread.started","thread_id":"a429b"}'), "")

    def test_codex_out_claude_helps_then_queue_waits(self) -> None:
        self._subs({"claude_code": "от Claude", "codex": "от Codex"}, ready=("claude_code",))
        c = self._codex_client()
        self.assertEqual(c.complete(label="cover_title", system="s", user="u"), "от Claude")
        self._subs({"claude_code": "", "codex": ""}, ready=())
        with self.assertRaisesRegex(llm_client.LLMUnavailable, "временно недоступны") as e:
            c.complete(label="cover_title", system="s", user="u")
        from server.jobs import is_transient

        self.assertTrue(is_transient(e.exception), "очередь повторит сама")

    def test_provider_setting(self) -> None:
        from engine.core.config import _normalize
        from server.runners import _llm, _rewrite_llm

        cfg = _normalize({})
        self.assertEqual(_llm(cfg), llm_client.SUBS_LLM, "ключ не нужен")
        self.assertEqual(_rewrite_llm({**cfg, "rewrite_llm_model": "glm-5.4"}), llm_client.SUBS_LLM)
        self.assertEqual(_llm({**cfg, "llm_provider": "service", "llm_api_key": "k"})[0], "k")

    def test_every_kind_of_refusal_switches(self) -> None:
        for resp in (httpx.Response(403, json={"error": {"message": "Access denied"}}),
                     httpx.Response(402, json={"error": {"message": "insufficient balance"}}),
                     httpx.Response(429, json={"error": {"message": "Rate limit exceeded"}})):
            self._subs({"claude_code": "ок", "codex": ""})
            llm_client._rejected.clear()
            self.assertEqual(self._client(lambda req, r=resp: httpx.Response(r.status_code, content=r.content))
                             .complete(label="cover_title", system="s", user="u"), "ок", resp.status_code)

    def test_claude_limit_goes_to_codex_with_picture(self) -> None:
        from engine.rewrite.engines import RewriteError

        calls = self._subs({"claude_code": RewriteError("лимит", kind="limit"), "codex": "от Codex"})
        c = self._client(lambda req: httpx.Response(401, json={"error": {"message": "Invalid API key"}}))
        out = c.complete_vision(label="cover_safety", system="s", user_text="u", image_b64="AAAA")
        self.assertEqual(out, "от Codex")
        self.assertEqual([x[0] for x in calls], ["claude_code", "codex"])
        self.assertEqual(calls[1][3], [(b"\x00\x00\x00", "jpg")])

    def test_nobody_answers(self) -> None:
        self._subs({}, ready=())
        c = self._client(lambda req: httpx.Response(401, json={"error": {"message": "Invalid API key"}}))
        with self.assertRaises(llm_client.LLMAccessError):
            c.complete(label="cover_title", system="s", user="u")
        with self.assertRaises(llm_client.LLMUnavailable):
            c.complete_vision(label="judge_pool", system="s", user_text="u", image_b64="AAAA")

    def test_story_parts_do_not_go_round_in_circles(self) -> None:
        calls = self._subs({"claude_code": "x", "codex": "x"})
        c = self._client(lambda req: httpx.Response(401, json={"error": {"message": "Invalid API key"}}))
        with self.assertRaises(llm_client.LLMAccessError):
            c.complete(label="rewrite_part_1", system="s", user="u")
        self.assertEqual(calls, [])

    def test_denied_model_comes_back_later(self) -> None:
        c = self._client(lambda req: self._ok("ok"))
        now = llm_client.time.monotonic()
        llm_client._rejected[(c.base_url, "gpt-6-luna")] = now + 60
        self.assertNotEqual(c.chain("chapters")[0], "gpt-6-luna")
        llm_client._rejected[(c.base_url, "gpt-6-luna")] = now - 1
        self.assertEqual(c.chain("chapters")[0], "gpt-6-luna")

    def test_speech_models_never_write_text(self) -> None:
        for name in ("mai-transcribe-2.5", "voxtral-mini-transcribe-3-1", "gpt-4o-mini-transcribe", "eleven_v4_turbo"):
            self.assertTrue(any(x in name for x in llm_models._NOT_TEXT), name)

    def test_vision_uses_full_model_and_skips_no_image_models(self) -> None:
        seen = []

        def handler(req):
            m = __import__("json").loads(req.content)["model"]
            seen.append(m)
            if m == "gpt-6.1-sol":
                return httpx.Response(400, json={"error": {"message": "image input is not supported"}})
            return self._ok(m)

        out = self._client(handler).complete_vision(label="judge", system="s", user_text="u", image_b64="AAAA")
        self.assertEqual(seen, ["gpt-6.1-sol", "gpt-6-sol"])
        self.assertEqual(out, "gpt-6-sol")

    def test_overloaded_goes_to_next_by_price(self) -> None:
        seen = []

        def handler(req):
            m = __import__("json").loads(req.content)["model"]
            seen.append(m)
            if len(seen) == 1:
                return httpx.Response(503, json={"error": {"message": "no upstream accounts"}})
            return self._ok(m)

        out = self._client(handler).complete(label="beat_queries_0", system="s", user="u")
        self.assertEqual(seen, ["gpt-6-luna", "gpt-5.6-luna"])
        self.assertEqual(out, "gpt-5.6-luna")

    def test_locked_model_goes_to_next_too(self) -> None:
        """23.12.2026: Haiku — 503, Terra — 423 Locked. На 423 программа сдавалась, хотя следующие модели работали."""
        seen = []

        def handler(req):
            m = __import__("json").loads(req.content)["model"]
            seen.append(m)
            if len(seen) <= 2:
                return httpx.Response((503, 423)[len(seen) - 1], json={"error": {"message": "Request failed", "code": "http_423"}})
            return self._ok(m)

        out = self._client(handler).complete(label="beat_queries_0", system="s", user="u")
        self.assertEqual(len(set(seen)), 3, "три разные модели подряд")
        self.assertEqual(out, seen[2])

    def test_overloaded_model_skipped_for_15_minutes(self) -> None:
        """21.12.2026: Haiku отвечала «перегружена» на каждом кадре — 15 минут её не спрашиваем."""
        from engine.slides import llm_client as lc

        seen = []

        def handler(req):
            m = __import__("json").loads(req.content)["model"]
            seen.append(m)
            if m == "gpt-6-luna":
                return httpx.Response(503, json={"error": {"message": "no upstream accounts"}})
            return self._ok(m)

        client = self._client(handler)
        client.complete(label="beat_queries_0", system="s", user="u")
        client.complete(label="beat_queries_1", system="s", user="u")
        self.assertEqual(seen, ["gpt-6-luna", "gpt-5.6-luna", "gpt-5.6-luna"], "второй запрос — сразу к свободной")
        seen.clear()
        with mock.patch.object(lc.time, "monotonic", return_value=time.monotonic() + lc.BUSY_SKIP_SEC + 1):
            client.complete(label="beat_queries_2", system="s", user="u")
        self.assertEqual(seen[0], "gpt-6-luna", "через 15 минут — снова самая дешёвая")

    def test_cut_off_and_stream_503_are_transient(self) -> None:
        from engine.slides import llm_client as lc

        cut = RuntimeError("Ответ модели оборвался раньше времени. Повторите запрос")
        busy = RuntimeError("Источник модели временно недоступен (статус 503). Попробуйте позже.")
        self.assertTrue(lc._is_transient(cut))
        self.assertTrue(lc._is_transient(busy) and lc._overloaded(busy), "перегрузка — пробуем другую модель")

    def test_explicit_model_from_settings_first(self) -> None:
        seen = []

        def handler(req):
            seen.append(__import__("json").loads(req.content)["model"])
            return self._ok()

        self._client(handler, model="gpt-6-astra").complete(label="chapters", system="s", user="u")
        self.assertEqual(seen, ["gpt-6-astra"])


if __name__ == "__main__":
    unittest.main()


class ReasoningTests(ClientFallbackTests):
    def test_light_tasks_ask_low_reasoning_smart_do_not(self) -> None:
        bodies = []

        def handler(req):
            bodies.append(__import__("json").loads(req.content))
            return self._ok()

        c = self._client(handler)
        c.complete(label="chapters", system="s", user="u")
        c.complete(label="rewrite_review", system="s", user="u")
        c.complete_vision(label="judge", system="s", user_text="u", image_b64="AAAA")
        c.complete(label="rewrite_plan", system="s", user="u")
        self.assertEqual(bodies[0].get("reasoning_effort"), "low")
        self.assertNotIn("reasoning_effort", bodies[1], "проверка рерайта думает в полную силу (решение владельца 10.12)")
        self.assertNotIn("reasoning_effort", bodies[2])
        self.assertNotIn("reasoning_effort", bodies[3], "план рерайта думает в полную силу")

    def test_pool_judging_of_photos_uses_low_reasoning_other_vision_does_not(self) -> None:
        """Лист кадров (коллаж/надпись/водяной знак) — короткий JSON: замер 18 из 18 подделок найдено и при «low»
        (полное размышление давало 2 ложных срабатывания на 24 чистых и на 24% больше токенов ответа)."""
        bodies = []

        def handler(req):
            bodies.append(__import__("json").loads(req.content))
            return self._ok()

        c = self._client(handler)
        c.complete_vision(label="judge_pool", system="s", user_text="u", image_b64="AAAA")
        c.complete_vision(label="judge", system="s", user_text="u", image_b64="AAAA")
        self.assertEqual(bodies[0].get("reasoning_effort"), "low")
        self.assertNotIn("reasoning_effort", bodies[1], "прочие оценки кадров — как раньше")
        from engine.slides import llm_models

        self.assertEqual(llm_models.reasoning_for("judge_pool", vision=True), "low")
        self.assertEqual(llm_models.reasoning_for("judge_7", vision=True), "low")
        for label in ("judge_7_hook", "judge_ai"):  # начало ролика и проверка AI-кадров — думаем как раньше
            self.assertEqual(llm_models.reasoning_for(label, vision=True), "", label)
        self.assertEqual(llm_models.reasoning_for("judge_pool"), "low" if llm_models.tier_of("judge_pool") == "light" else "")

    def test_unsupported_reasoning_param_dropped(self) -> None:
        bodies = []

        def handler(req):
            body = __import__("json").loads(req.content)
            bodies.append(body)
            if "reasoning_effort" in body:
                return httpx.Response(400, json={"error": {"message": "Unsupported parameter: reasoning_effort"}})
            return self._ok("fine")

        c = self._client(handler)
        self.assertEqual(c.complete(label="chapters", system="s", user="u"), "fine")
        self.assertEqual(len(bodies), 2)
        c.complete(label="chapters", system="s", user="u")
        self.assertNotIn("reasoning_effort", bodies[-1], "в этом клиенте больше не шлём")
