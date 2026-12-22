"""Длина рерайта: своя у каждого ролика, внутри разброса, не похожа на последние — ни по словам, ни по звуку."""

from __future__ import annotations

import _isolate  # noqa: F401  (до импорта engine)

import json
import random
import re
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from engine.rewrite import length
from engine.rewrite.prompts import word_range

CHARS_PER_SEC = 15.25  # замер по роликам 21.12.2026


def story(words: int, chars: int | None = None) -> str:
    """Текст из предложений по 10 слов; chars — подогнать число знаков."""
    out = [("слово" + ("." if i % 10 == 9 else "")) for i in range(words)]
    text = " ".join(out).rstrip(".") + "."
    if chars and chars > len(text):
        text = text.replace("слово", "с" + "л" * 0 + "лово", 1)
        extra, parts = chars - len(text), text.split(" ")
        for k in range(extra):
            parts[k % len(parts)] = "о" + parts[k % len(parts)]
        text = " ".join(parts)
    return text


def editor(system: str, passage: str) -> str:
    """Послушная нейросеть: ровно столько слов, сколько просят."""
    want = int(re.search(r"около (\d+) слов", system).group(1))
    return json.dumps({"text": story(want)}, ensure_ascii=False)


class Base(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)


class PickTests(Base):
    def middle(self, key: str, asked: str) -> int:
        length.pick(self.dir, key, asked)
        return length._load(self.dir)[-1]["target"]

    def test_every_new_video_gets_its_own_random_target_across_the_whole_range(self) -> None:
        got = [self.middle(f"ролик {n}", "6000–12000") for n in range(150)]
        self.assertTrue(all(6000 <= t <= 12000 for t in got))
        self.assertLess(min(got), 6500, "доходит до нижней границы")
        self.assertGreater(max(got), 11500, "и до верхней")
        thirds = [sum(lo <= t < lo + 2000 for t in got) for lo in (6000, 8000, 10000)]
        self.assertGreater(min(thirds), 25, "равномерно, а не вокруг середины")

    def test_neighbours_differ_strongly(self) -> None:
        """Не «5000 и 5005», а «6300 и 8500»: с предыдущим — от 30% разброса, с тремя последними — от 3,5 минут."""
        for asked, jump, minutes in (("5000–10000", 1500, 3.49), ("6000–12000", 1800, 3.49), ("5300–8100", 840, 3.1), ("7500-11000", 1050, 3.49)):
            jumps = []
            for run in range(15):
                folder, got = self.dir / f"{asked}{run}", []
                for n in range(12):
                    length.pick(folder, f"{n}", asked)
                    t = length._load(folder)[-1]["target"]
                    if got:
                        jumps.append(abs(t - got[-1]) >= jump)
                        self.assertGreaterEqual(min(abs(t - g) for g in got[-3:]) / 145, minutes, (asked, got, t))
                    got.append(t)
            self.assertGreater(sum(jumps) / len(jumps), 0.8, f"{asked}: почти всегда — большой скачок")

    def test_same_channel_matters_more_than_others(self) -> None:
        for n in range(30):
            length.pick(self.dir, f"а{n}", "5000–10000", "канал А")
        first = length._load(self.dir)[-1]["target"]
        for n in range(20):  # между роликами канала прошло много чужих
            length.pick(self.dir, f"б{n}", "5000–10000", "канал Б")
        length.pick(self.dir, "а-новый", "5000–10000", "канал А")
        self.assertGreaterEqual(abs(length._load(self.dir)[-1]["target"] - first), 750)

    def test_narrow_range_still_spreads_as_far_as_it_can(self) -> None:
        got = []
        for n in range(20):
            length.pick(self.dir, f"{n}", "4500–5500")
            got.append(length._load(self.dir)[-1]["target"])
        self.assertTrue(all(abs(a - b) >= 160 for a, b in zip(got, got[1:])), got)

    def test_window_stays_inside_the_asked_range(self) -> None:
        for asked in ("5000–9000", "7000–7500", "4500–5500"):
            lo, hi = word_range(asked)
            for n in range(60):
                a, b = word_range(length.pick(self.dir, f"{asked}{n}", asked))
                self.assertTrue(lo <= a < b <= hi, (asked, a, b))

    def test_retry_keeps_target_new_rewrite_gets_new_one(self) -> None:
        first = length.pick(self.dir, "ролик", "5000–9000")
        self.assertEqual(length.pick(self.dir, "ролик", "5000–9000"), first, "повтор после сбоя — та же цель")
        length.finish(self.dir, "ролик", "5000–9000", story(6000), editor)
        again = [length.pick(self.dir, "ролик", "5000–9000")]
        self.assertNotEqual(again[0], first, "переписать ещё раз — новое случайное число")

    def test_one_number_is_left_as_is(self) -> None:
        self.assertEqual(length.pick(self.dir, "а", "5000"), "5000")
        self.assertEqual(length.pick(self.dir, "а", ""), "")

    def test_parallel_rewrites_do_not_get_the_same_target(self) -> None:
        with ThreadPoolExecutor(8) as ex:
            list(ex.map(lambda n: length.pick(self.dir, f"{n}", "5000–9000"), range(8)))
        got = sorted(x["target"] for x in length._load(self.dir))
        self.assertEqual(len(got), 8, "ни одна запись не потерялась")
        self.assertGreater(got[-1] - got[0], 2000, got)
        self.assertEqual(len(set(got)), 8)


class FinishTests(Base):
    def test_real_case_different_words_same_sound(self) -> None:
        """Янковский 6674 слова / 42 277 знаков и Раневская 6500 / 42 348: слова разные, а длина 46:12 и 46:13."""
        a = length.finish(self.dir, "Янковский", "5300–8100", story(6674, 42277), editor)
        b = length.finish(self.dir, "Раневская", "5300–8100", story(6500, 42348), editor)
        self.assertEqual(len(a), 42277, "первый ни на кого не похож — не трогаем")
        self.assertGreater(abs(len(a) - len(b)) / CHARS_PER_SEC, 180, "разница по звуку — больше трёх минут")
        # копия для второго канала медленнее на 1% — и она не должна совпасть с соседним роликом
        self.assertGreater(min(abs(len(a) / x - len(b) / y) for x in (1, 0.99) for y in (1, 0.99)) / CHARS_PER_SEC, 120)

    def test_ready_videos_really_differ_even_when_the_writer_misses(self) -> None:
        """Нейросеть промахивается мимо цели до 10% — готовые ролики всё равно расходятся с тремя предыдущими."""
        rng = random.Random(5)
        patch = mock.patch.object(length.random, "SystemRandom", lambda: rng)  # повторяемо: сбой не зависит от удачи
        patch.start()
        self.addCleanup(patch.stop)
        for asked in ("5000–9000", "5000–10000", "6000–12000"):
            for run in range(4):
                folder, sizes = self.dir / f"{asked}{run}", []
                for n in range(10):
                    lo, hi = word_range(length.pick(folder, f"{n}", asked, "канал"))
                    text = length.finish(folder, f"{n}", asked, story(round((lo + hi) / 2 * rng.uniform(0.9, 1.1))), editor, "канал")
                    self.assertTrue(word_range(asked)[0] <= len(text.split()) <= word_range(asked)[1], len(text.split()))
                    minutes = len(text) / CHARS_PER_SEC / 60
                    if sizes:
                        self.assertGreater(min(abs(minutes - m) for m in sizes[-3:]), 2.9, (asked, sizes, minutes))
                    sizes.append(minutes)

    def test_goal_is_kept_until_the_text_gets_there(self) -> None:
        """22.12: дойдя до цели, программа выбирала новую, дальнюю, и бросала текст на полпути — рядом с чужой длиной."""
        old = [43.0, 49.7, 58.4, 35.0, 62.0, 38.6, 65.6, 54.8, 45.9]
        length._save(self.dir, [{"key": f"с{n}", "asked": "", "group": "к", "target": 1, "words": 1,
                                 "chars": round(m * 60 * CHARS_PER_SEC)} for n, m in enumerate(old)])
        for words in range(5100, 9900, 97):
            before = (self.dir / length.FILE).read_text(encoding="utf-8")
            text = length.finish(self.dir, "новый", "5000–10000", story(words), editor, "к")
            minutes = len(text) / CHARS_PER_SEC / 60
            self.assertGreater(min(abs(minutes - m) for m in old[-3:]), 3.2, (words, minutes))
            (self.dir / length.FILE).write_text(before, encoding="utf-8")

    def test_text_outside_the_range_is_brought_back(self) -> None:
        """21.12 при разбросе 4500–5500 вышло 4108 слов."""
        self.assertGreaterEqual(len(length.finish(self.dir, "а", "4500–5500", story(4108), editor).split()), 4500)
        self.assertLessEqual(len(length.finish(self.dir, "б", "4500–5500", story(6200), editor).split()), 5500)

    def test_hook_and_ending_are_not_touched(self) -> None:
        text = "Начало истории. " + story(6000) + " Конец истории."
        got = length.finish(self.dir, "а", "7000–9000", text, editor)
        self.assertNotEqual(got, text)
        self.assertEqual(got[:3000], text[:3000])
        self.assertTrue(got.endswith("Конец истории."))

    def test_bad_or_missing_answer_keeps_the_text(self) -> None:
        for n, answer in enumerate((None, "", "не json", '{"text": ""}', '{"text": "Коротко."}', '{"text": "обрыв без точки"}')):
            text = story(4000)
            self.assertEqual(length.finish(self.dir / str(n), "а", "5000–9000", text, lambda s, u, a=answer: a), text)

    def test_broken_rewrite_and_own_number_are_not_padded(self) -> None:
        calls = []
        text = story(300)
        self.assertEqual(length.finish(self.dir, "а", "5000–9000", text, lambda s, u: calls.append(1)), text)
        self.assertEqual(length.finish(self.dir, "б", "", text, lambda s, u: calls.append(1)), text)
        self.assertEqual(calls, [])

    def test_damaged_history_does_not_stop_the_rewrite(self) -> None:
        (self.dir / length.FILE).write_text("{обрыв", encoding="utf-8")
        self.assertTrue(length.pick(self.dir, "а", "5000–9000"))


if __name__ == "__main__":
    unittest.main()
