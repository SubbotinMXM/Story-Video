"""«Этот донор уже кормит другой наш канал»: сверка шаблонов — только предупреждение, без запрета."""

from __future__ import annotations

import _isolate  # noqa: F401  (до импорта engine)

import unittest
from types import SimpleNamespace as NS
from unittest import mock
from urllib.parse import quote

from engine.publish.store import write_json
from engine.rewrite import channels as ch
from server import donors

CID = "UC" + "d" * 22
OTHER = "UC" + "e" * 22
BY_ID = f"https://www.youtube.com/channel/{CID}"
BY_NAME = "https://www.youtube.com/@ТайныЗвёзд"


def tpl(tid: str, links: str, channels: list[str], section: str = "slides", publish: bool = True) -> dict:
    return {"id": tid, "name": f"Шаблон {tid}", "section": section,
            "settings": {"rewrite_channels": {section: links}, f"{section}_publish": publish,
                         f"{section}_publish_channels": channels}}


class UsedTest(unittest.TestCase):
    def setUp(self) -> None:
        write_json(ch.IDS_FILE, {})
        write_json(ch.CACHE_FILE, {})
        ch._NO_ANSWER.clear()
        ch._remember(ch._cache_key(BY_NAME), CID, "Тайны Звёзд", [], api=True, full_at=0)
        self.asked: list[dict] = []
        self.answer: dict = {"items": []}
        profile = NS(channels=[NS(id="UCa", name="Кумиры", handle="@k1"), NS(id="UCb", name="Кумиры", handle="@k2"),
                               NS(id="UCc", name="Live", handle="@live")])

        def get(_api, _path, params):
            self.asked.append(params)
            return self.answer

        for p in (mock.patch("engine.publish.registry.load", return_value={"p": profile}),
                  mock.patch.object(donors, "load_config", return_value={"youtube_api_keys": "k" * 39}),
                  mock.patch.object(ch._Api, "get", get)):
            p.start()
            self.addCleanup(p.stop)

    def used(self, urls, targets=(), skip="", templates=()):
        with mock.patch("server.templates.listing", return_value=list(templates)):
            return donors.used(list(urls), list(targets), skip=skip)

    def test_other_channel_is_named(self) -> None:
        got = self.used([BY_NAME], ["p/UCc"], templates=[tpl("1", BY_NAME, ["p/UCa", "p/UCb"])])
        self.assertEqual(got["items"], [{"url": BY_NAME, "title": "Тайны Звёзд", "uses": [
            {"template": "Шаблон 1", "channels": ["Кумиры @k1", "Кумиры @k2"]}]}])

    def test_any_spelling_of_the_same_channel(self) -> None:
        saved = [tpl("1", BY_ID, ["p/UCa"], section="broll")]
        for url in (BY_NAME, BY_NAME + "/videos", "https://youtube.com/" + quote("@тайнызвёзд", safe="@") + "?view=0", BY_ID + "/"):
            self.assertEqual(len(self.used([url], ["p/UCc"], templates=saved)["items"]), 1, url)
        self.assertEqual(self.asked, [], "знакомые каналы — без запросов")

    def test_itself_and_same_target_are_silent(self) -> None:
        mine = tpl("1", BY_NAME, ["p/UCa"])
        self.assertEqual(self.used([BY_NAME], ["p/UCc"], skip="1", templates=[mine])["items"], [])
        self.assertEqual(self.used([BY_NAME], ["p2/UCa"], templates=[mine])["items"], [], "тот же канал в другом профиле")
        self.assertEqual(self.used([f"https://www.youtube.com/channel/{OTHER}"], templates=[mine])["items"], [])

    def test_only_other_channels_are_listed(self) -> None:
        got = self.used([BY_NAME], ["p/UCa"], templates=[tpl("1", BY_NAME, ["p/UCa", "p/UCc"])])
        self.assertEqual(got["items"][0]["uses"][0]["channels"], ["Live"])

    def test_template_without_publish_is_shown_by_name(self) -> None:
        got = self.used([BY_NAME], ["p/UCa"], templates=[tpl("1", BY_NAME, [], publish=False)])
        self.assertEqual(got["items"][0]["uses"], [{"template": "Шаблон 1", "channels": []}])

    def test_unknown_link_is_asked_once(self) -> None:
        self.answer = {"items": [{"id": CID, "snippet": {"title": "Тайны"}}]}
        new = "https://www.youtube.com/@renamed"
        for _ in range(2):
            self.assertEqual(len(self.used([new], ["p/UCc"], templates=[tpl("1", BY_ID, ["p/UCa"])])["items"]), 1)
        self.assertEqual(len(self.asked), 1)

    def test_no_answer_is_said_not_hidden(self) -> None:
        got = self.used(["https://www.youtube.com/@nobody"], templates=[tpl("1", BY_ID, ["p/UCa"])])
        self.assertEqual(got, {"items": [], "unchecked": ["https://www.youtube.com/@nobody"]})

    def test_cards(self) -> None:
        saved = [tpl("1", BY_NAME, ["p/UCa"]), tpl("2", BY_ID, ["p/UCc"]), tpl("3", "", ["p/UCb"])]
        with mock.patch("server.templates.listing", return_value=saved):
            got = donors.used_by_templates()
        self.assertEqual({k: v[0]["uses"][0]["template"] for k, v in got.items()}, {"1": "Шаблон 2", "2": "Шаблон 1"})


if __name__ == "__main__":
    unittest.main()
