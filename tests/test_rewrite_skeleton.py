"""Рерайт «Рассказы»: каркас оригинала, сверка плана, чужие слова, новый промпт (случай 30.11: мелодрама → расследование)."""

from __future__ import annotations

import _isolate  # noqa: F401

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from engine.rewrite import engines as en
from engine.rewrite import prompts, review, skeleton
from test_rewrite import FakeLLM

SKEL = "1. ЖАНР: мелодрама, расследования нет\n5. ПОВОРОТЫ: 1. подслушала 2. расстались 3. свадьба"


class PromptTests(unittest.TestCase):
    def test_broll_prompt_keeps_skeleton_and_changes_surface(self) -> None:
        text = prompts._BROLL
        self.assertIn("СОХРАНИ (это основа рассказа)", text)
        self.assertIn("ИЗМЕНИ (из-за этого рассказ не будет копией)", text)
        self.assertIn("Не превращай рассказ в расследование", text)
        self.assertIn("каждый поворот исходника остаётся в рассказе, в том же порядке", text)
        # старые требования «полностью поменять сюжет и финал» ушли
        for old in ("последовательность событий;", "механизм обнаружения правды;", "кульминационные сцены;", "— финал.\n"):
            self.assertNotIn(old, text)
        # схема детектива — только когда она есть в исходнике
        self.assertIn("пункты, которых в нём нет", text)
        self.assertIn("только если в исходнике есть обман", text)
        self.assertEqual(prompts.missing_variables(text), [])

    def test_slides_prompt_untouched(self) -> None:
        self.assertIn("Не меняй тему суть и нарратив рассказа", prompts._SLIDES)


class SkeletonTests(unittest.TestCase):
    def test_with_skeleton_adds_block(self) -> None:
        out = skeleton.with_skeleton("ЗАДАНИЕ", SKEL)
        self.assertTrue(out.startswith("ЗАДАНИЕ"))
        self.assertIn("КАРКАС ИСХОДНИКА", out)
        self.assertIn("подслушала", out)
        self.assertEqual(skeleton.with_skeleton("ЗАДАНИЕ", "  "), "ЗАДАНИЕ")

    def test_check_plan_ok_and_off(self) -> None:
        asked: list[str] = []

        def ok(system, user, llm, subs, cancel):
            asked.append(user)
            return json.dumps({"ok": True, "problem": ""})

        def off(system, user, llm, subs, cancel):
            return json.dumps({"ok": False, "problem": "жанр стал расследованием, нет поворота «расстались»"})

        plan = "Часть 1. Героиня подслушивает. " * 10
        with mock.patch.object(review, "_ask", ok):
            self.assertEqual(skeleton.check_plan(SKEL, plan, llm=("k", "u", "m"), subs=[]), (True, ""))
        self.assertIn("КАРКАС ИСХОДНИКА", asked[0])
        self.assertIn("ПЛАН РЕРАЙТА", asked[0])
        with mock.patch.object(review, "_ask", off):
            good, why = skeleton.check_plan(SKEL, plan, llm=("k", "u", "m"), subs=[])
        self.assertFalse(good)
        self.assertIn("расследованием", why)

    def test_check_failure_never_blocks(self) -> None:
        with mock.patch.object(review, "_ask", lambda *a, **k: None):
            self.assertTrue(skeleton.check_plan(SKEL, "план " * 30, llm=("k", "u", "m"), subs=[])[0])

        def boom(*a, **k):
            raise RuntimeError("сеть")

        with mock.patch.object(review, "_ask", boom):
            self.assertTrue(skeleton.check_plan(SKEL, "план " * 30, llm=("k", "u", "m"), subs=[])[0])
        self.assertTrue(skeleton.check_plan("", "план " * 30, llm=None, subs=[])[0])  # нет каркаса — нечего сверять


class PlanCheckInClaudeTests(unittest.TestCase):
    def _fake(self, calls):
        def fake(ask, **kw):
            calls.append(ask)
            plan = f"{en.PLAN_MARK}\n1. Завязка\n" if len(calls) <= 2 and ("ИСХОДНИК:" in ask) else ""
            pkg = f"\n{en.PACKAGE_MARK}\nНазвания" if "последняя часть" in ask else ""
            return f"{plan}{en.STORY_MARK}\n" + "слово " * 2500 + pkg
        return fake

    def test_off_plan_is_redone_once_with_remark(self) -> None:
        calls: list[str] = []
        seen: list[str] = []

        def check(plan: str) -> str:
            seen.append(plan)
            return "жанр ушёл в расследование" if len(seen) == 1 else ""

        with mock.patch.object(en, "run_claude", self._fake(calls)):
            res = en.rewrite_claude("ЗАДАНИЕ", "исходник", words="7000–8000", plan_check=check)
        self.assertTrue(res.complete)
        self.assertEqual(len(seen), 1, "переделанный план повторно не проверяем — одна переделка")
        self.assertIn("ОТКЛОНИЛИСЬ ОТ КАРКАСА", calls[1])
        self.assertIn("жанр ушёл в расследование", calls[1])
        self.assertNotIn("ОТКЛОНИЛИСЬ", calls[0])

    def test_good_plan_costs_no_extra_call(self) -> None:
        calls: list[str] = []
        with mock.patch.object(en, "run_claude", self._fake(calls)):
            en.rewrite_claude("ЗАДАНИЕ", "исходник", words="7000–8000", plan_check=lambda plan: "")
        self.assertTrue(all("ОТКЛОНИЛИСЬ" not in c for c in calls))


class PlanCheckInBuiltinTests(unittest.TestCase):
    def test_off_plan_asked_again(self) -> None:
        fake = FakeLLM()
        asked: list[str] = []

        def check(plan: str) -> str:
            asked.append(plan)
            return "потеряны повороты" if len(asked) == 1 else ""

        with tempfile.TemporaryDirectory() as tmp, mock.patch("engine.slides.llm_client.LLMClient", return_value=fake):
            en.rewrite_llm("ЗАДАНИЕ", "Мария вернулась. " * 200, words="7000–8000", llm=("k", "u", "m"),
                           state_file=Path(tmp) / "s.json", plan_check=check)
        plans = [c for c in fake.calls if c[0] == "rewrite_plan"]
        self.assertEqual(len(plans), 2)
        self.assertIn("ОТКЛОНИЛСЯ ОТ КАРКАСА: потеряны повороты", plans[1][2])
        self.assertEqual(len(asked), 1)


class ForeignWordsTests(unittest.TestCase):
    def test_finds_latin_in_russian_and_glued(self) -> None:
        got = review.foreign_tokens("Лариса dala ему, она Онаdala и knewчто. Всё хорошо.", "ru")
        self.assertEqual(sorted(got), sorted(["dala", "Онаdala", "knewчто"]))
        self.assertEqual(review.foreign_tokens("Ona powiedziała tak", "pl"), [])
        self.assertEqual(review.foreign_tokens("Ona сказала tak", "pl"), ["сказала"])

    def test_fixed_by_targeted_replacements(self) -> None:
        text = "Лариса вынула фотографию и dala Валентине рассмотреть край. Потом ушла."

        def ask(system, user, llm, subs, cancel):
            self.assertIn("dala", user)
            self.assertIn("русском языке", system)
            return json.dumps({"fixes": [{"find": "Лариса вынула фотографию и dala Валентине рассмотреть край",
                                          "replace": "Лариса вынула фотографию и дала Валентине рассмотреть край"}]})

        with mock.patch.object(review, "_ask", ask):
            out, n = review.fix_foreign(text, language="ru", llm=("k", "u", "m"))
        self.assertEqual(n, 1)
        self.assertNotIn("dala", out)
        self.assertEqual(out.count("Потом ушла"), 1)

    def test_clean_text_makes_no_request(self) -> None:
        with mock.patch.object(review, "_ask", side_effect=AssertionError("запрос не нужен")):
            self.assertEqual(review.fix_foreign("Чистый русский текст.", language="ru", llm=("k", "u", "m")),
                             ("Чистый русский текст.", 0))

    def test_unavailable_check_keeps_text(self) -> None:
        with mock.patch.object(review, "_ask", lambda *a, **k: None):
            text = "Она dala ему."
            self.assertEqual(review.fix_foreign(text, language="ru", llm=("k", "u", "m")), (text, 0))


if __name__ == "__main__":
    unittest.main()
