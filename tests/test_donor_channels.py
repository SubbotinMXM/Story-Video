"""Доноры по нашим каналам: общий рейтинг, повторы только для тех же каналов, предупреждение «ролики кончаются»."""

from __future__ import annotations

import _isolate  # noqa: F401  (до импорта engine)

import time
import unittest
from pathlib import Path
import tempfile
from unittest import mock

from engine.publish.store import read_json, write_json
from engine.rewrite import channels as ch
from server import donors

DAY = 86400.0
A, B = "p1/UCaaa", "p2/UCbbb"
URL, URL2 = "https://youtube.com/@big", "https://youtube.com/@small"


def vid(i: str, views: int, days: float = 5) -> ch.Video:
    return ch.Video(id=i.ljust(11, "x"), title=f"ролик {i}", views=views, published=time.time() - days * DAY,
                    duration=1200)


def cache(url: str, title: str, videos: list[ch.Video]) -> None:
    ch._remember(ch._cache_key(url), "UC" + title, title, videos, api=True, full_at=time.time())


class Base(unittest.TestCase):
    def setUp(self) -> None:
        for name in (ch.FILE, ch.CACHE_FILE):
            write_json(name, {})


class RankTogetherTest(Base):
    def test_donors_compete_as_one_channel(self) -> None:
        """У маленького канала ролик «выстрелил» относительно своих, но у большого просмотров больше — берём большой."""
        cache(URL, "big", [vid("b1", 500_000), vid("b2", 480_000), vid("b3", 450_000)])
        cache(URL2, "small", [vid("s1", 100_000), vid("s2", 1_000), vid("s3", 900)])
        entries = [{**ch.pick(u, 2, section="broll", keys=[]), "url": u} for u in (URL, URL2)]
        taken = [v.title for _e, v in ch.spread(entries, 2)]
        self.assertEqual(taken, ["ролик b1", "ролик b2"])


class PerChannelTest(Base):
    def setUp(self) -> None:
        super().setUp()
        cache(URL, "big", [vid("v1", 90_000), vid("v2", 50_000)])

    def first(self, targets, jobs=None) -> str:
        return ch.pick(URL, 1, section="broll", keys=[], jobs=jobs, targets=targets)["videos"][0].title

    def take(self, targets, job="j1", done=True) -> None:
        v = ch.pick(URL, 1, section="broll", keys=[], targets=targets)["videos"][0]
        ch.reserve(v.id, title=v.title, channel="big", section="broll", job=job, targets=targets)
        if done:
            ch.mark_done(v.id, job=job)

    def test_same_video_goes_to_another_channel_but_not_twice_to_the_same(self) -> None:
        self.take([A])
        self.assertEqual(self.first([A]), "ролик v2")
        self.assertEqual(self.first([B]), "ролик v1", "другому нашему каналу — тот же лучший ролик")
        self.assertEqual(self.first(["other-profile/UCaaa"]), "ролик v2", "тот же канал в другом профиле")
        self.assertEqual(self.first([A, B]), "ролик v2", "в запуске есть канал, где ролик уже был")
        self.assertEqual(self.first(None), "ролик v2", "каналы неизвестны — не повторяем")

    def test_both_channels_remembered(self) -> None:
        self.take([A], "j1")
        self.take([B], "j2")
        self.assertEqual(self.first([A]), "ролик v2")
        self.assertEqual(self.first([B]), "ролик v2")

    def test_cancelled_second_use_frees_only_its_channel(self) -> None:
        self.take([A], "j1")
        self.take([B], "j2", done=False)
        states = {"j2": "cancelled"}
        self.assertEqual(self.first([B], states), "ролик v1")
        self.assertEqual(self.first([A], states), "ролик v2")

    def test_done_of_one_job_does_not_finish_the_other(self) -> None:
        v = vid("v1", 90_000)
        for job, target in (("j1", A), ("j2", B)):
            ch.reserve(v.id, title="t", channel="big", section="broll", job=job, targets=[target])
        ch.mark_done(v.id, job="j1")
        self.assertIn(v.id, ch.taken({}, [A]))
        self.assertNotIn(v.id, ch.taken({}, [B]), "задача второго канала удалена до конца рерайта")

    def test_without_publishing_holds_for_everyone(self) -> None:
        self.take(None)
        self.assertEqual(self.first([A]), "ролик v2")

    def test_blacklist_is_for_everyone(self) -> None:
        ch.block(vid("v1", 1).id, reason="нет речи")
        self.assertEqual(self.first([B]), "ролик v2")

    def test_duplicate_link_warns_only_for_the_same_channel(self) -> None:
        self.take([A])
        link = [f"https://www.youtube.com/watch?v={vid('v1', 1).id}"]
        self.assertTrue(ch.duplicates(link, {}, [A]))
        self.assertFalse(ch.duplicates(link, {}, [B]))


class BackfillTest(Base):
    def test_old_records_get_channels_once(self) -> None:
        write_json(ch.FILE, {"videos": {
            "exact______": {"status": "done", "job": "j1", "section": "broll", "channel": "big"},
            "bytemplate_": {"status": "done", "job": "gone", "section": "broll", "channel": "big"},
            "unknown____": {"status": "done", "job": "gone", "section": "broll", "channel": "чужой"},
        }})
        cache(URL, "big", [vid("v1", 1000)])
        jobs = [{"kind": "publish", "params": {"channels": [B], "donor_url": "https://youtu.be/exact______"}}]
        setups = [{"name": "T", "section": "broll", "targets": [A], "donors": [URL]}]
        with mock.patch.object(donors, "setups", lambda: setups):
            donors.backfill(jobs)
            donors.backfill([])  # второй раз ничего не меняет
        rows = read_json(ch.FILE, {})["videos"]
        self.assertEqual(rows["exact______"]["targets"], ["UCbbb"])
        self.assertEqual(rows["bytemplate_"]["targets"], ["UCaaa"])
        self.assertNotIn("targets", rows["unknown____"])
        self.assertIn("unknown____", ch.taken({}, [A]), "неизвестно для кого — не повторяем нигде")
        self.assertNotIn("bytemplate_", ch.taken({}, [B]))
        self.assertTrue(read_json("rewrite_ledger.before-channels.json", {}).get("videos"), "прежний журнал сохранён")


class LowWarningTest(Base):
    def low(self, urls: list[str]) -> list[dict]:
        setups = [{"name": "Шаблон", "section": "broll", "targets": [A], "donors": urls}]
        with mock.patch.object(donors, "setups", lambda: setups):
            return donors.low({})

    def test_five_or_less_warns_six_does_not(self) -> None:
        cache(URL, "big", [vid(f"v{i}", 1000 + i) for i in range(6)])
        self.assertEqual(self.low([URL]), [])
        ch.reserve(vid("v0", 1).id, title="t", channel="big", section="broll", job="j", targets=[A])
        ch.mark_done(vid("v0", 1).id, job="j")
        row = self.low([URL])[0]
        self.assertEqual((row["left"], row["name"]), (5, "Шаблон"))
        self.assertIn("осталось всего 5", donors.warning(row))

    def test_second_donor_with_many_removes_warning(self) -> None:
        cache(URL, "big", [vid("v1", 1000)])
        cache(URL2, "small", [vid(f"s{i}", 1000) for i in range(20)])
        self.assertTrue(self.low([URL]))
        self.assertFalse(self.low([URL, URL2]))

    def test_not_read_yet_donor_is_not_guessed(self) -> None:
        cache(URL, "big", [vid("v1", 1000)])
        self.assertFalse(self.low([URL, URL2]))


class VariantFolderTest(unittest.TestCase):
    def test_each_set_of_channels_writes_its_own_text(self) -> None:
        from server.runners import _donor_variant

        cfg = {"broll_publish": True, "broll_publish_channels": [A]}
        other = {"broll_publish": True, "broll_publish_channels": [B]}
        self.assertTrue(_donor_variant(cfg, "broll"))
        self.assertNotEqual(_donor_variant(cfg, "broll"), _donor_variant(other, "broll"))
        self.assertEqual(_donor_variant({"broll_publish": False}, "broll"), "")


class ReuseAnalysisTests(unittest.TestCase):
    """Второй набор каналов берёт готовые разбор и каркас того же ролика донора — без нового запроса к нейросети."""

    def test_copies_from_sibling_and_keeps_own(self) -> None:
        from engine.rewrite.run import _reuse_analysis

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base, other, new = root / "vid", root / "vid~aaaa", root / "vid~bbbb"
            for folder in (base, other, new):
                folder.mkdir()
            (base / "разбор.txt").write_text("разбор", encoding="utf-8")
            (other / "каркас.txt").write_text("каркас", encoding="utf-8")
            (root / "vid2").mkdir()
            _reuse_analysis(new)
            self.assertEqual((new / "разбор.txt").read_text(encoding="utf-8"), "разбор")
            self.assertEqual((new / "каркас.txt").read_text(encoding="utf-8"), "каркас")
            (new / "разбор.txt").write_text("свой", encoding="utf-8")
            _reuse_analysis(new)
            self.assertEqual((new / "разбор.txt").read_text(encoding="utf-8"), "свой")

if __name__ == "__main__":
    unittest.main()
