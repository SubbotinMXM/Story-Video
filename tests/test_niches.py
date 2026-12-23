"""Поиск ниш: каналы-ориентиры — небольшие (потолок подписчиков + 15%), просмотры стабильно в 3+ раза больше
подписчиков или ролики «стреляют»; возраст канала и формат не важны; 40 вечнозелёных ниш; запросы; история."""

from __future__ import annotations

import _isolate  # noqa: F401  (до импорта engine)

import json
import shutil
import time
import unittest
from unittest import mock

from engine.publish.store import publish_dir
from engine.research import niches

DAY = 86400

_NO_FREE = mock.patch("engine.research.free_search.search_ids", lambda *a, **k: [])


# только основные критерии роста, без добора каналами послабее
strict_only = mock.patch.object(niches, "SOFT_VIEWS", 10**12)


def setUpModule() -> None:
    _NO_FREE.start()  # добор идёт бесплатным поиском — в тестах без сети


def tearDownModule() -> None:
    _NO_FREE.stop()



def iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def every(n: int, step_days: float, views: int, minutes: float = 20, start_days: float = 4) -> list[tuple]:
    """n роликов: самый свежий start_days назад, дальше каждые step_days (дней назад, просмотры, минуты)."""
    return [(start_days + k * step_days, views, minutes) for k in range(n)]


class FakeApi:
    """YouTube API: у каждого канала — найденный по запросу ролик и список загрузок (с пагинацией по 50)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.channels = {
            # молодой: создан 40 дней назад, 900 подписчиков, ролики по 150 тыс. — подходит
            "UCyoung": {"subs": 900, "created": 40, "found": (150_000, 25), "uploads": every(12, 3, 150_000)},
            # создан давно, 2 года молчал, 2 месяца назад ожил — подходит
            "UCrevived": {"subs": 5000, "created": 3000, "found": (300_000, 30),
                          "uploads": every(8, 7, 200_000) + every(4, 30, 3000, start_days=800)},
            # много подписчиков, просмотры ниже их — перекос
            "UCbig": {"subs": 100_000, "created": 30, "found": (120_000, 30), "uploads": every(10, 3, 20_000)},
            # стабильно ведётся годами — не «молодой»
            "UCsteady": {"subs": 2000, "created": 2000, "found": (400_000, 20), "uploads": every(50, 7, 300_000)},
            # одни Shorts
            "UCshort": {"subs": 300, "created": 10, "found": (500_000, 0.75), "uploads": every(5, 2, 500_000, 0.75)},
            # молодой, но просмотры нестабильные: один залёт, остальное — 5 тыс.
            "UCluck": {"subs": 800, "created": 50, "found": (900_000, 20),
                       "uploads": [(5, 900_000, 20)] + every(9, 4, 5000, start_days=9)},
        }
        self.extra_uploads = 0  # сколько роликов в загрузках «за кадром» (на канале больше, чем вернули)

    def close(self) -> None:
        pass

    def _video(self, vid: str) -> dict | None:
        cid, _, k = vid.partition(":")
        ch = self.channels.get(cid)
        if not ch:
            return None
        if k == "found":
            views, minutes, ago = *ch["found"], 5
        else:
            ago, views, minutes = ch["uploads"][int(k)]
        title = ch.get("title_fmt", "Ролик {vid}").format(vid=vid)
        return {"id": vid, "snippet": {"title": title, "channelId": cid, "publishedAt": iso(time.time() - ago * DAY)},
                "statistics": {"viewCount": str(views)}, "contentDetails": {"duration": f"PT{int(minutes * 60)}S"}}

    def get(self, path: str, params: dict) -> dict:
        self.calls.append((path, params))
        if path == "search":
            return {"items": [{"id": {"videoId": f"{cid}:found"}} for cid in self.channels]}
        if path == "videos":
            return {"items": [v for v in (self._video(i) for i in params["id"].split(",")) if v]}
        if path == "channels":
            return {"items": [{"id": cid, "snippet": {"title": cid, "publishedAt": iso(time.time() - c["created"] * DAY)},
                               "statistics": {"subscriberCount": str(c["subs"]), "videoCount": str(len(c["uploads"]) + self.extra_uploads)},
                               "contentDetails": {"relatedPlaylists": {"uploads": "UU" + cid}}}
                              for cid, c in self.channels.items() if cid in params["id"].split(",")]}
        if path == "playlistItems":
            cid = params["playlistId"][2:]
            ups = self.channels[cid]["uploads"]
            start = int(params.get("pageToken") or 0)
            page = ups[start:start + params["maxResults"]]
            out = {"items": [{"contentDetails": {"videoId": f"{cid}:{start + k}", "videoPublishedAt": iso(time.time() - ago * DAY)}}
                             for k, (ago, _v, _m) in enumerate(page)]}
            if start + len(page) < len(ups):
                out["nextPageToken"] = str(start + len(page))
            return out
        raise AssertionError(path)


class NicheTests(unittest.TestCase):
    def setUp(self) -> None:
        shutil.rmtree(publish_dir(), ignore_errors=True)
        self.addCleanup(shutil.rmtree, publish_dir(), True)

    def _find(self, api: FakeApi, keywords=("истории о свекрови", "рассказы"), **flt):
        f = niches.Filters.of(flt)
        with mock.patch("engine.rewrite.channels._Api", lambda keys: api), \
                mock.patch("engine.publish.polls.ask", lambda *a, **k: "{}"):
            return niches.find("Жизненные истории", list(keywords), f, ["key"], None)

    @strict_only
    def test_steady_views_far_above_subscribers_pass_any_age(self, *_m) -> None:
        res = self._find(FakeApi())
        got = {c["id"]: c for c in res["channels"]}
        self.assertEqual(set(got), {"UCyoung", "UCrevived", "UCsteady"})  # UCsteady ведётся годами — неважно
        self.assertEqual(got["UCyoung"]["recent_median"], 150_000)
        self.assertEqual(got["UCyoung"]["hit_share"], 1.0)
        self.assertTrue(got["UCyoung"]["anomaly"])  # 150 тыс. на ролик при 900 подписчиках
        self.assertNotIn("uploads", got["UCyoung"])
        self.assertNotIn("fit", got["UCyoung"])  # формат не оцениваем
        self.assertEqual(niches.runs()[0]["niche"], "Жизненные истории")

    @strict_only
    def test_dropped_reasons(self, *_m) -> None:
        d = self._find(FakeApi())["stats"]["dropped"]
        self.assertEqual(d["short"], 1)  # шортс не берём вовсе
        self.assertNotIn("old", d)
        self.assertEqual(d["big"], 1)  # UCbig — 100 тыс. подписчиков при потолке 10 тыс.
        self.assertGreaterEqual(d["unstable"], 1)  # UCluck: один залёт, остальное по 5 тыс.
        d = self._find(FakeApi(), max_subs=0)["stats"]["dropped"]  # без потолка — отсеивается по просмотрам
        self.assertNotIn("big", d)
        self.assertGreaterEqual(d["low_ratio"], 1)

    @strict_only
    def test_views_must_beat_subscribers_three_times(self, *_m) -> None:
        api = FakeApi()
        api.channels = {"UCx": {"subs": 9_000, "created": 30, "found": (300_000, 20), "uploads": every(10, 3, 25_000)}}
        self.assertEqual(self._find(api)["channels"], [])  # 25 тыс. при 9 тыс. подписчиков — всего ×2,8
        api.channels["UCx"]["uploads"] = every(10, 3, 30_000)  # ×3,3 и 30 тыс. — подходит
        self.assertEqual([c["id"] for c in self._find(api)["channels"]], ["UCx"])

    def test_subscriber_ceiling_with_small_slack(self) -> None:
        def chan(subs):
            return {"subs": subs, "created": 30, "found": (900_000, 20), "uploads": every(10, 3, 400_000)}

        api = FakeApi()
        api.channels = {"UC10k": chan(10_000), "UC11k": chan(11_000), "UC20k": chan(20_000)}
        self.assertEqual({c["id"] for c in self._find(api)["channels"]}, {"UC10k", "UC11k"})  # 11 тыс. — ещё да
        self.assertEqual({c["id"] for c in self._find(api, max_subs=20_000)["channels"]}, {"UC10k", "UC11k", "UC20k"})
        self.assertEqual(len(self._find(api, max_subs=0)["channels"]), 3)  # 0 — без потолка

    @strict_only
    def test_breakout_videos_pass_with_modest_median(self, *_m) -> None:
        # как @TrofeiniyArhiv: 2,7 тыс. подписчиков, медиана ~26 тыс., но ролики по 280 и 270 тыс.
        api = FakeApi()
        ups = every(14, 4, 20_000)
        ups[3], ups[9] = (16, 280_000, 100), (40, 273_000, 120)
        api.channels = {"UCburst": {"subs": 2_700, "created": 5000, "found": (280_000, 100), "uploads": ups}}
        got = self._find(api)["channels"]
        self.assertEqual([c["id"] for c in got], ["UCburst"])
        self.assertEqual((got[0]["hit_count"], got[0]["top_views"]), (2, 280_000))
        ups[9] = (40, 40_000, 120)  # залёт один — это случайность, не ниша
        self.assertEqual(self._find(api)["channels"], [])

    def test_shorts_in_uploads_ignored(self) -> None:
        api = FakeApi()
        api.channels = {"UCx": {"subs": 1000, "created": 30, "found": (300_000, 20),
                                "uploads": every(10, 1, 900_000, 0.5) + every(5, 3, 200_000, start_days=20)}}
        c = self._find(api)["channels"][0]
        self.assertEqual((c["recent_median"], c["recent_count"]), (200_000, 5))

    def test_fewer_videos_rank_higher(self) -> None:
        a = niches.Found("a", "A", subs=1000, videos=20, recent_median=200_000, hit_share=1.0)
        b = niches.Found("b", "B", subs=1000, videos=900, recent_median=200_000, hit_share=1.0)
        self.assertGreater(niches.score(a), niches.score(b))

    def test_results_capped_at_20(self) -> None:
        api = FakeApi()
        api.channels = {f"UC{k}": {"subs": 500, "created": 20, "found": (200_000, 20), "uploads": every(6, 3, 200_000)}
                        for k in range(26)}
        res = self._find(api)
        self.assertEqual(len(res["channels"]), 20)
        self.assertEqual(res["stats"]["passed"], 26)

    def test_short_list_is_extended_by_free_search_from_found_channels(self) -> None:
        api = FakeApi()
        api.channels = {"UCa": {"subs": 500, "created": 20, "found": (200_000, 20), "uploads": every(6, 3, 200_000)}}
        asked: list[str] = []

        def free(q, order, duration, **kw):
            asked.append(q)
            api.channels["UCnew"] = {"subs": 700, "created": 20, "found": (90_000, 20), "uploads": every(6, 3, 90_000)}
            return ["UCnew:found", "UCa:found"]

        with mock.patch("engine.research.free_search.search_ids", free):
            res = self._find(api)
        self.assertEqual({c["id"] for c in res["channels"]}, {"UCa", "UCnew"})
        self.assertIn("Ролик UCa:found", asked, "ищем по названию лучшего ролика найденного канала")
        paid = {p["q"] for path, p in api.calls if path == "search"}
        self.assertNotIn("Ролик UCa:found", paid, "добор не тратит квоту поиска")

    def test_extension_asks_for_other_queries_and_keeps_language(self) -> None:
        ask = mock.MagicMock(return_value='{"queries": {"ru": ["новый запрос", "СТАРЫЙ"], "en": ["other"]}}')
        with mock.patch("engine.publish.polls.ask", ask):
            self.assertEqual(niches.more_queries("тема", ["ru"], ["старый"], None, None), {"ru": ["новый запрос"]})
        with mock.patch("engine.publish.polls.ask", side_effect=RuntimeError("нет")):
            self.assertEqual(niches.more_queries("другая тема", ["ru"], [], None, None), {})

    def test_failed_extension_keeps_what_was_found(self) -> None:
        api = FakeApi()
        with mock.patch("engine.research.free_search.search_ids", side_effect=RuntimeError("сеть")):
            res = self._find(api)
        self.assertIn("UCyoung", [c["id"] for c in res["channels"]])

    def test_weaker_growth_fills_the_tail_and_is_marked(self) -> None:
        def ch(subs, views, start=4):
            return {"subs": subs, "created": 20, "found": (20_000, 20), "uploads": every(8, 3, views, start_days=start)}

        api = FakeApi()
        api.channels = {"UCstrong": {**ch(500, 200_000), "found": (200_000, 20)}, "UCsoft": ch(3000, 9000),
                        "UCweak": ch(300, 1500), "UCbelow": ch(9000, 4000), "UCgone": ch(3000, 9000, start=60)}
        res = self._find(api)
        self.assertEqual([(c["id"], c["soft"]) for c in res["channels"]], [("UCstrong", False), ("UCsoft", True)])
        self.assertTrue(any("рост слабее" in n for n in res["notes"]))
        self.assertEqual((res["stats"]["passed"], res["stats"]["soft"]), (1, 1))

    def test_weaker_channels_do_not_displace_strong_ones(self) -> None:
        api = FakeApi()
        api.channels = {f"UC{k}": {"subs": 500, "created": 20, "found": (200_000, 20), "uploads": every(6, 3, 200_000)}
                        for k in range(20)}
        api.channels["UCsoft"] = {"subs": 3000, "created": 20, "found": (20_000, 20), "uploads": every(8, 3, 9000)}
        res = self._find(api)
        self.assertNotIn("UCsoft", [c["id"] for c in res["channels"]])

    def test_search_uses_language_region_window_and_both_orders(self) -> None:
        api = FakeApi()
        with mock.patch("engine.publish.polls.ask", return_value='{"queries": ["mother in law stories"]}'):
            f = niches.Filters.of({"language": "es"})
            with mock.patch("engine.rewrite.channels._Api", lambda keys: api):
                niches.find("Свекровь", ["истории о свекрови"], f, ["key"], None)
        searches = [p for path, p in api.calls if path == "search"]
        self.assertEqual({(p["order"], p["videoDuration"]) for p in searches},
                         {("relevance", "medium"), ("relevance", "long")})
        self.assertEqual({p["q"] for p in searches}, {"mother in law stories"})  # русские слова для испанцев не ищем
        self.assertEqual((searches[0]["relevanceLanguage"], searches[0]["regionCode"]), ("es", "ES"))
        self.assertIn("publishedAfter", searches[0])

    def test_hidden_subscribers_never_pass(self) -> None:
        api = FakeApi()
        orig = api.get

        def get(path, params):
            data = orig(path, params)
            if path == "channels":
                for ch in data["items"]:
                    ch["statistics"] = {"hiddenSubscriberCount": True, "videoCount": "20"}
            return data

        api.get = get
        res = self._find(api)
        self.assertEqual(res["channels"], [])
        self.assertEqual(res["stats"]["dropped"]["hidden"], 5)

    def test_evergreen_has_40_niches_with_keywords(self) -> None:
        self.assertEqual(len(niches.EVERGREEN), 40)
        self.assertEqual(len({n["name"] for n in niches.EVERGREEN}), 40)
        self.assertTrue(all(len(n["keywords"]) >= 3 and n["why"] for n in niches.EVERGREEN))

    def test_queries_keep_keywords_and_ai_adds_more(self) -> None:
        with mock.patch("engine.publish.polls.ask", return_value='{"queries": ["доп запрос"]}'):
            q = niches.queries_for(["а", "б"], "ru", None, None)
        self.assertEqual(q, ["а", "б", "доп запрос"])
        with mock.patch("engine.publish.polls.ask", side_effect=RuntimeError("нет")):
            self.assertEqual(niches.queries_for(["а", "б", "а"], "en", None, None), ["а", "б"])  # без нейросети — как есть

    def test_history_keeps_last_20_and_remove(self) -> None:
        for k in range(25):
            niches.save({"id": str(k), "niche": str(k), "channels": [{"id": "UC1"}, {"id": "UC2"}]})
        self.assertEqual(len(niches.runs()), 20)
        self.assertEqual(niches.runs()[0]["niche"], "24")
        self.assertTrue(niches.remove("24", "UC1"))
        self.assertEqual([c["id"] for c in niches.runs()[0]["channels"]], ["UC2"])
        self.assertFalse(niches.remove("24", "UC1"))
        self.assertTrue(niches.remove("24"))
        self.assertEqual(niches.runs()[0]["niche"], "23")
        self.assertFalse(niches.remove("nope"))

    def test_old_runs_get_id_from_time(self) -> None:
        niches.save({"niche": "старый", "at": 1794817319.895344, "channels": []})
        rid = niches.runs()[0]["id"]
        self.assertEqual(rid, "1794817319.895344")
        self.assertTrue(niches.remove(rid))

    def test_filters_tolerate_old_and_bad_values(self) -> None:
        f = niches.Filters.of({"max_subs": "5000", "results": 99, "judge": "false", "language": "en"})
        self.assertEqual((f.results, f.language, f.max_subs), (30, "en", 5000))  # лишние поля просто игнорируются
        self.assertEqual(f.subs_limit, 5750)
        self.assertEqual((niches.Filters().results, niches.Filters().max_subs), (20, 10_000))
        self.assertEqual(niches.Filters.of({"max_subs": -5}).subs_limit, 0)

    def test_new_search_languages_have_regions(self) -> None:
        for lang, region in (("ro", "RO"), ("nl", "NL"), ("uk", "UA")):
            api = FakeApi()
            with mock.patch("engine.publish.polls.ask", return_value='{"queries": ["q"]}'), \
                    mock.patch("engine.rewrite.channels._Api", lambda keys: api):
                niches.find("Н", ["слово"], niches.Filters.of({"language": lang}), ["key"], None)
            first = next(p for path, p in api.calls if path == "search")
            self.assertEqual((first["relevanceLanguage"], first["regionCode"]), (lang, region))

    def test_foreign_language_without_translation_warns(self) -> None:
        api = FakeApi()
        with mock.patch("engine.publish.polls.ask", side_effect=RuntimeError("нет нейросети")), \
                mock.patch("engine.rewrite.channels._Api", lambda keys: api):
            res = niches.find("Н", ["слово"], niches.Filters.of({"language": "ro"}), ["key"], None)
        self.assertTrue(any("ro" in n for n in res["notes"]), "видно, что слова не переведены")
        self.assertEqual(res["queries"], ["слово"])
        with mock.patch("engine.publish.polls.ask", side_effect=RuntimeError("нет")), \
                mock.patch("engine.rewrite.channels._Api", lambda keys: FakeApi()):
            ru = niches.find("Н", ["слово"], niches.Filters.of({"language": "ru"}), ["key"], None)
        self.assertFalse(any("перевела" in n for n in ru.get("notes", [])), "русский — перевод не нужен, предупреждения нет")

    def test_no_keys_is_error(self) -> None:
        with self.assertRaises(ValueError):
            niches.find("Ниша", [], niches.Filters(), [], None)


class SpeedTests(unittest.TestCase):
    """«Чем больше просмотров и чем ближе к сегодня, тем лучше» — без границы по дате."""

    def channel(self, *videos: tuple[int, int], subs: int = 3000, age: int = 400) -> niches.Found:
        """videos — (просмотры, сколько дней назад)."""
        now = time.time()

        class Api:
            def get(self, path, params):
                if path == "playlistItems":
                    return {"items": [{"contentDetails": {"videoId": f"v{k}"}} for k in range(len(videos))]}
                return {"items": [{"statistics": {"viewCount": str(v)}, "contentDetails": {"duration": "PT20M"},
                                   "snippet": {"publishedAt": iso(now - d * DAY), "title": f"v{d}"}}
                                  for v, d in videos]}

        c = niches.Found(id="UC1", title="к", subs=subs, uploads="UU1", best_views=max(v for v, _d in videos),
                         created=now - age * DAY)
        niches.deepen(Api(), c)
        return c

    def test_recent_views_rank_above_old_ones(self) -> None:
        fresh = self.channel((300_000, 6), (200_000, 40), (120_000, 70))
        old = self.channel((900_000, 150), (600_000, 170), (500_000, 175))
        self.assertGreater(niches.score(fresh), niches.score(old))
        self.assertEqual((fresh.hot_views, fresh.hot_days), (300_000, 6))

    def test_views_older_than_a_month_still_count(self) -> None:
        older = self.channel((500_000, 60), (400_000, 90))
        small = self.channel((20_000, 5), (15_000, 10))
        self.assertGreater(niches.score(older), niches.score(small), "границы в 30 дней нет")

    def test_yesterdays_hit_is_seen(self) -> None:
        c = self.channel((250_000, 1), (5_000, 20), (4_000, 30), (3_000, 40))
        self.assertEqual((c.hot_views, c.hot_days), (250_000, 1))

    def test_hits_older_than_half_a_year_do_not_count(self) -> None:
        c = self.channel((400_000, 700), (300_000, 600), (5_000, 20), (4_000, 30), (3_000, 40))
        self.assertEqual(c.hit_count, 0)
        self.assertTrue(niches.rejects(c))


PL = "Tragiczny los polskiej aktorki. Co się z nią stało i jak żyją dziś gwiazdy {vid}"
EN = "The Tragic Final Days of the Famous Actress and How She Really Died {vid}"
RU = "Трагическая судьба актрисы: как она жила и почему ушла так рано {vid}"


def chan(title_fmt: str, subs: int = 1000, uploads=None, **kw) -> dict:
    return {"subs": subs, "created": 400, "found": (200_000, 20), "uploads": uploads or every(10, 3, 200_000),
            "title_fmt": title_fmt, **kw}


class LanguageTests(unittest.TestCase):
    """Выбрал язык — в выдаче только каналы на нём (или на нескольких выбранных)."""

    def setUp(self) -> None:
        shutil.rmtree(publish_dir(), ignore_errors=True)
        self.addCleanup(shutil.rmtree, publish_dir(), True)

    def _find(self, api, ask=None, **flt):
        f = niches.Filters.of(flt)
        ask = ask or mock.MagicMock(return_value="{}")
        with mock.patch("engine.rewrite.channels._Api", lambda keys: api), mock.patch("engine.publish.polls.ask", ask):
            return niches.find("Звёзды", ["судьба актрисы"], f, ["key"], None)

    def api(self) -> FakeApi:
        api = FakeApi()
        api.channels = {"UCpl": chan(PL), "UCen": chan(EN), "UCru": chan(RU)}
        return api

    def test_only_chosen_language_in_results(self) -> None:
        res = self._find(self.api(), language="pl")
        self.assertEqual([c["id"] for c in res["channels"]], ["UCpl"])
        self.assertEqual(res["stats"]["dropped"]["wrong_lang"], 2)

    def test_several_languages_keep_each_of_them(self) -> None:
        res = self._find(self.api(), language="pl", languages=["pl", "en"])
        self.assertEqual({c["id"] for c in res["channels"]}, {"UCpl", "UCen"})
        self.assertEqual(res["filters"]["languages"], ["pl", "en"])

    def test_each_language_is_searched_with_its_own_queries(self) -> None:
        api = self.api()
        ask = mock.MagicMock(side_effect=lambda system, user, *a, **k: json.dumps(
            {"queries": ["pl zapytanie"] if "pl" in user else ["en query"]}) if "Ключевые слова" in user else "{}")
        self._find(api, ask, languages=["pl", "en"])
        by_lang = {}
        for path, p in api.calls:
            if path == "search":
                by_lang.setdefault(p["relevanceLanguage"], set()).add(p["q"])
        self.assertEqual(by_lang, {"pl": {"pl zapytanie"}, "en": {"en query"}})

    def test_queries_budget_is_shared_between_languages(self) -> None:
        self.assertEqual(niches.per_language_limit(1), niches.MAX_QUERIES)
        self.assertEqual(niches.per_language_limit(2), niches.MAX_QUERIES // 2)
        self.assertGreaterEqual(niches.per_language_limit(6), 3)

    def test_unclear_language_is_not_dropped_locally(self) -> None:
        c = niches.Found("x", "X", titles=["12345", "!!!"])
        self.assertFalse(niches.language_mismatch(c, ["pl"]))
        c.audio = ["en-US"]
        self.assertTrue(niches.language_mismatch(c, ["pl"]), "автор указал английский звук")
        self.assertFalse(niches.language_mismatch(c, ["en"]))
        self.assertFalse(niches.language_mismatch(c, []), "язык не выбран — не проверяем")
        self.assertFalse(niches.language_mismatch(niches.Found("y", "Y", titles=["日本語のタイトル"]), ["xx"]))

    def test_llm_verdict_on_language_and_topic(self) -> None:
        api = FakeApi()
        # заголовки без языковых примет: локально не отсеять — решает нейросеть
        api.channels = {f"UC{k}": chan("Ролик {vid}") for k in "abc"}

        def ask(system, user, *a, **k):
            if "ОБРАЗЕЦ" not in system:
                return "{}"
            rows = {1: {"lang": "ru", "on_topic": True}, 2: {"lang": "ru", "on_topic": False}, 3: {"lang": "en", "on_topic": True}}
            return json.dumps({"channels": [{"n": n, **r} for n, r in rows.items()]})

        res = self._find(api, mock.MagicMock(side_effect=ask), language="ru")
        self.assertEqual(len(res["channels"]), 1)
        d = res["stats"]["dropped"]
        self.assertEqual((d["off_topic"], d["wrong_lang"]), (1, 1))

    def test_no_llm_answer_keeps_locally_checked_channels_with_a_note(self) -> None:
        res = self._find(self.api(), mock.MagicMock(side_effect=RuntimeError("нет")), language="pl")
        self.assertEqual([c["id"] for c in res["channels"]], ["UCpl"])
        self.assertTrue(any("не проверила" in n for n in res["notes"]))

    def test_filters_languages_parsing(self) -> None:
        self.assertEqual(niches.Filters.of({"languages": "pl, EN ,xx"}).languages, ["pl", "en"])
        f = niches.Filters.of({"languages": ["ro", "pl"]})
        self.assertEqual((f.language, f.langs), ("ro", ["ro", "pl"]))
        self.assertEqual(niches.Filters.of({"language": "es"}).langs, ["es"])

    def test_any_language_finds_channels_on_all_languages_with_labels(self) -> None:
        api = SourceApi()
        api.channels.update({"UCpl": chan(PL), "UCen": chan(EN), "UCit": chan(
            "Il tragico destino dell'attrice italiana che morì sola e come vivono oggi le star {vid}")})
        for k in ("UCyoung", "UCrevived", "UCsteady", "UCbig", "UCshort", "UCluck"):
            api.channels.pop(k)
        api.channels["UCsource"]["title_fmt"] = RU
        orig = api._video
        api._video = lambda vid: orig(vid.replace(api.SRC_ID, "UCsource"))
        api.channels[api.SRC_ID] = api.channels["UCsource"]

        def ask(system, user, *a, **k):
            if "РАЗНЫХ языках" in system:
                return json.dumps({"queries": {c: [f"zapytanie {c} 1", f"zapytanie {c} 2", f"zapytanie {c} 3"]
                                               for c in niches.LANG_REGION}})
            if "ОБРАЗЕЦ" in system:
                return "{}"
            return json.dumps({"topic": "судьбы актрис", "language": "ru", "queries": ["судьба актрисы"]})

        with mock.patch("engine.rewrite.channels._Api", lambda keys: api), \
                mock.patch("engine.publish.polls.ask", mock.MagicMock(side_effect=ask)):
            res = niches.find_similar("https://www.youtube.com/@obrazets", niches.Filters(), ["key"], None,
                                      auto_language=False, all_languages=True)
        got = {c["id"]: c["lang"] for c in res["channels"]}
        got.pop("UCsource", None)  # служебная копия образца в FakeApi
        self.assertEqual(got, {"UCpl": "pl", "UCen": "en", "UCit": "it"})
        self.assertTrue(res["similar"]["all_languages"])
        self.assertEqual(set(res["similar"]["languages"]), set(niches.LANG_REGION))
        per_lang = {}
        for path, p in api.calls:
            if path == "search":
                per_lang.setdefault(p["relevanceLanguage"], set()).add(p["q"])
        self.assertEqual(set(per_lang), set(niches.LANG_REGION), "поиск на каждом языке")
        self.assertTrue(all(len(qs) <= niches.ANY_QUERIES for lang, qs in per_lang.items() if lang != "ru"),
                        "на чужом языке — по ANY_QUERIES запросов, квота не вся")

    def test_any_language_without_llm_searches_only_source_language_with_note(self) -> None:
        api = SourceApi()
        orig = api._video
        api._video = lambda vid: orig(vid.replace(api.SRC_ID, "UCsource"))
        api.channels[api.SRC_ID] = api.channels["UCsource"]

        def ask(system, user, *a, **k):
            if "РАЗНЫХ языках" in system:
                raise RuntimeError("нет нейросети")
            return json.dumps({"topic": "t", "language": "ru", "queries": ["судьба актрисы"]})

        with mock.patch("engine.rewrite.channels._Api", lambda keys: api), \
                mock.patch("engine.publish.polls.ask", mock.MagicMock(side_effect=ask)):
            res = niches.find_similar("https://www.youtube.com/@obrazets", niches.Filters(), ["key"], None,
                                      auto_language=False, all_languages=True)
        self.assertEqual(res["similar"]["languages"], ["ru"])
        self.assertTrue(any("на других языках" in n for n in res["notes"]))

    def test_spread_keeps_languages_mixed(self) -> None:
        chs = [niches.Found(f"i{k}", f"I{k}", lang="it") for k in range(6)] + \
              [niches.Found("e1", "E1", lang="en"), niches.Found("p1", "P1", lang="pt")]
        top = niches.spread_languages(chs, 6)
        langs = [c.lang for c in top]
        self.assertEqual(len(top), 6)
        self.assertIn("en", langs)
        self.assertIn("pt", langs)
        self.assertLessEqual(langs.count("it"), 4, "один язык не занимает весь список, пока есть другие")
        only_it = niches.spread_languages(chs[:6], 5)
        self.assertEqual(len(only_it), 5, "других языков нет — список добирается тем, что есть")

    def test_runner_any_language_mode(self) -> None:
        from engine.core.cancel import CancelToken
        from server import runners

        seen = {}

        def fake(url, f, keys, llm, **kw):
            seen.update(auto=kw["auto_language"], every=kw["all_languages"])
            return {"channels": [], "stats": {"videos": 1, "channels": 1, "checked": 0, "passed": 0},
                    "similar": {"title": "Образец"}}

        with mock.patch.object(niches, "find_similar", fake):
            _t, run = runners._niches_job({"youtube_api_keys": "k"}, {"similar_url": "u", "filters": {"language": "any"}}, {})
            run(None, lambda *a: None, CancelToken())
        self.assertEqual(seen, {"auto": False, "every": True})


class SavingTests(unittest.TestCase):
    """Экономия токенов и квоты: ответы нейросети и вердикты по каналам кэшируются; квота считается."""

    def setUp(self) -> None:
        shutil.rmtree(publish_dir(), ignore_errors=True)
        self.addCleanup(shutil.rmtree, publish_dir(), True)
        patcher = mock.patch.dict("os.environ", {"STORY_VIDEO_YT_CACHE_OFF": "0"})  # в тестах кэши выключены — включаем
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_same_question_is_asked_once(self) -> None:
        ask = mock.MagicMock(return_value='{"queries": ["a", "b"]}')
        with mock.patch("engine.publish.polls.ask", ask):
            first = niches.cached_ask("sys", "user", None, None, "niche_queries")
            second = niches.cached_ask("sys", "user", None, None, "niche_queries")
            niches.cached_ask("sys", "другое", None, None, "niche_queries")
        self.assertEqual(first, second)
        self.assertEqual(ask.call_count, 2, "повтор того же вопроса — из кэша, другой вопрос — к нейросети")

    def test_bad_answers_are_not_cached(self) -> None:
        ask = mock.MagicMock(return_value="не json")
        with mock.patch("engine.publish.polls.ask", ask):
            niches.cached_ask("sys", "user", None, None, "x")
            niches.cached_ask("sys", "user", None, None, "x")
        self.assertEqual(ask.call_count, 2)

    def test_repeated_search_does_not_ask_about_known_channels_again(self) -> None:
        api = FakeApi()
        api.channels = {"UCpl": chan(PL), "UCen": chan(EN)}
        calls = []

        def ask(system, user, *a, **k):
            calls.append(system[:20])
            if "ОБРАЗЕЦ" in system:
                return json.dumps({"channels": [{"n": 1, "lang": "pl", "on_topic": True},
                                                {"n": 2, "lang": "pl", "on_topic": True}]})
            return json.dumps({"queries": ["zapytanie"]})

        def run():
            with mock.patch("engine.rewrite.channels._Api", lambda keys: api), mock.patch("engine.publish.polls.ask", ask):
                return niches.find("Звёзды", ["судьба актрисы"], niches.Filters.of({"language": "pl"}), ["key"], None)

        run()
        verify_calls = sum("ОБРАЗЕЦ" in c or "Ты отбираешь" in c for c in calls)
        first_total = len(calls)
        run()
        self.assertGreaterEqual(first_total, 2)
        self.assertEqual(len(calls), first_total, "повтор: запросы и вердикты по каналам — из кэша, токены не тратятся")
        self.assertGreaterEqual(verify_calls, 1)

    def test_api_counts_quota_and_cache_hits(self) -> None:
        from engine.rewrite.channels import _Api

        api = _Api(["k"])
        self.addCleanup(api.close)
        resp = mock.MagicMock(status_code=200)
        resp.json.return_value = {"items": []}
        api.http = mock.MagicMock()
        api.http.get.return_value = resp
        with mock.patch("engine.slides.youtube_cache.get", side_effect=[None, {"items": []}, None]), \
                mock.patch("engine.slides.youtube_cache.put"):
            api.get("search", {"q": "a"})   # сеть: 100
            api.get("search", {"q": "a"})   # кэш: 0
            api.get("videos", {"id": "x"})  # сеть: 1 (videos не кэшируется)
        self.assertEqual((api.units, api.cached), (101, 1))


class GrowthTests(unittest.TestCase):
    """Каналы, растущие прямо сейчас: по последним 5–10 роликам, начавшие выкладывать недавно — выше."""

    def setUp(self) -> None:
        shutil.rmtree(publish_dir(), ignore_errors=True)
        self.addCleanup(shutil.rmtree, publish_dir(), True)

    def _find(self, channels: dict, **flt):
        api = FakeApi()
        api.channels = channels
        f = niches.Filters.of(flt)
        with mock.patch("engine.rewrite.channels._Api", lambda keys: api), \
                mock.patch("engine.publish.polls.ask", lambda *a, **k: "{}"):
            return niches.find("Н", ["слово"], f, ["key"], None)

    def test_old_hit_and_dead_now_is_rejected(self) -> None:
        # 30 роликов: давно залетел миллион, дальше — по тысяче
        ups = every(25, 4, 1000) + [(120 + k, 1_000_000, 20) for k in range(5)]
        res = self._find({"UCdead": chan("Ролик {vid}", 2000, ups)})
        self.assertEqual(res["channels"], [])

    def test_hits_only_far_back_among_last_ten_are_stale(self) -> None:
        # последние 5 роликов — по тысяче, а 5 перед ними — залёты: когда-то росли, сейчас нет
        ups = every(5, 3, 1000) + every(5, 3, 300_000, start_days=20)
        res = self._find({"UCstale": chan("Ролик {vid}", 2000, ups)})
        self.assertEqual(res["channels"], [])
        self.assertEqual(res["stats"]["dropped"]["stale"], 1)

    def test_hit_among_newest_five_keeps_channel(self) -> None:
        ups = every(3, 3, 2000) + every(2, 3, 300_000, start_days=13) + every(5, 3, 2000, start_days=25)
        res = self._find({"UCok": chan("Ролик {vid}", 2000, ups)})
        self.assertEqual([c["id"] for c in res["channels"]], ["UCok"])

    @strict_only
    def test_old_hits_beyond_ten_videos_do_not_count(self, *_m) -> None:
        # два залёта на 11-м и 12-м месте от свежего — в «последние 10» не входят
        ups = every(10, 3, 2000) + [(60, 400_000, 20), (64, 380_000, 20)] + every(5, 4, 2000, start_days=70)
        res = self._find({"UCx": chan("Ролик {vid}", 2000, ups)})
        self.assertEqual(res["channels"], [])

    def test_channel_that_stopped_posting_is_rejected(self) -> None:
        # ролики сильные, но последний вышел 3 месяца назад — «прямо сейчас» не растёт
        ups = every(10, 3, 200_000, start_days=90)
        res = self._find({"UCquit": chan("Ролик {vid}", 1000, ups)})
        self.assertEqual(res["channels"], [])
        self.assertEqual(res["stats"]["dropped"]["inactive"], 1)

    def test_accelerating_channel_ranks_above_fading_one(self) -> None:
        up = every(5, 3, 300_000) + every(5, 3, 60_000, start_days=20)    # свежие ролики вдвое-впятеро лучше прежних
        down = every(5, 3, 60_000) + every(5, 3, 300_000, start_days=20)  # свежие слабее прежних
        res = self._find({"UCup": chan("Ролик {vid}", 1000, up), "UCdown": chan("Ролик {vid}", 1000, down)})
        got = {c["id"]: c for c in res["channels"]}
        self.assertEqual([c["id"] for c in res["channels"]][0], "UCup")
        self.assertGreater(got["UCup"]["trend"], 1.3)
        self.assertLess(got["UCdown"]["trend"], 1)
        self.assertLessEqual(got["UCup"]["last_days"], 5)

    def test_wave_channels_first_regardless_of_size(self) -> None:
        """Приоритет — «в волне»: активны последние месяцы и свежие ролики идут сейчас; число роликов не важно."""
        res = self._find({
            # 60 роликов за годы, последние 20 залетают — подходит и в волне
            "UCbig60": chan("Ролик {vid}", 1000, every(20, 3, 150_000) + every(40, 6, 4_000, start_days=70)),
            # 12 роликов, растёт — тоже в волне
            "UCsmall12": chan("Ролик {vid}", 1000, every(12, 4, 120_000)),
            # подходит (свежий залёт, высокая медиана десяти), но из 5 свежих «идёт» один — в волну не попадает
            "UCslow": chan("Ролик {vid}", 1000, [(10, 200_000, 20), (45, 4_000, 20), (80, 3_000, 20),
                                                 (120, 5_000, 20), (150, 5_000, 20)] + every(5, 30, 200_000, start_days=180)),
        })
        got = {c["id"]: c for c in res["channels"]}
        self.assertTrue(got["UCbig60"]["wave"], "много роликов — не помеха")
        self.assertTrue(got["UCsmall12"]["wave"])
        self.assertIn("UCslow", got, "не в волне, но подходит — в выдаче, только ниже")
        self.assertFalse(got["UCslow"]["wave"])
        self.assertEqual([c["id"] for c in res["channels"]][-1], "UCslow")

    def test_many_videos_barely_cost_in_score(self) -> None:
        a = niches.Found("a", "A", subs=1000, videos=14, recent_median=200_000, hit_share=1.0)
        b = niches.Found("b", "B", subs=1000, videos=500, recent_median=200_000, hit_share=1.0)
        self.assertLess(niches.score(a) - niches.score(b), 0.3)

    def test_channel_age_is_not_a_bonus(self) -> None:
        a = niches.Found("a", "A", subs=1000, recent_median=200_000, hit_share=1.0, created=time.time() - 30 * DAY)
        b = niches.Found("b", "B", subs=1000, recent_median=200_000, hit_share=1.0, created=time.time() - 3000 * DAY)
        self.assertEqual(niches.score(a), niches.score(b))


class QuotaSavingTests(unittest.TestCase):
    """Квота поиска: кэш и бесплатный поиск, когда она кончилась."""

    def _find(self, api, **flt):
        f = niches.Filters.of(flt)
        with mock.patch("engine.rewrite.channels._Api", lambda keys: api), \
                mock.patch("engine.publish.polls.ask", lambda *a, **k: "{}"):
            return niches.find("Жизненные истории", ["истории"], f, ["key"], None)

    def test_exhausted_quota_switches_to_free_search(self) -> None:
        from engine.rewrite.channels import KeysExhausted

        api = FakeApi()
        orig = api.get

        def get(path, params):
            if path == "search":
                raise KeysExhausted("ключи YouTube API не работают — …AAAA: суточная квота исчерпана")
            return orig(path, params)

        api.get = get
        asked: list[tuple] = []

        def free(q, order, duration, **kw):
            asked.append((q, order, duration))
            return [f"{cid}:found" for cid in api.channels]

        with mock.patch("engine.research.free_search.search_ids", free), mock.patch.object(niches, "EXPAND_ROUNDS", 0):
            res = self._find(api)
        self.assertEqual(len(asked), 3, "по одному запросу — три прохода, без обращений к API-поиску")
        self.assertTrue(res["channels"], "каналы найдены без квоты")

    def test_free_search_empty_reports_keys_problem(self) -> None:
        from engine.rewrite.channels import KeysExhausted

        api = FakeApi()
        api.get = lambda path, params: (_ for _ in ()).throw(KeysExhausted("квота")) if path == "search" else {}
        with mock.patch("engine.research.free_search.search_ids", lambda *a, **k: []):
            with self.assertRaises(KeysExhausted):
                self._find(api)

    def test_free_search_drops_videos_older_than_window(self) -> None:
        from engine.rewrite.channels import KeysExhausted

        api = FakeApi()
        orig = api.get

        def get(path, params):
            if path == "search":
                raise KeysExhausted("квота")
            data = orig(path, params)
            if path == "videos":  # у «found»-ролика UCyoung дата — год назад: за окном в полгода
                for v in data["items"]:
                    if v["id"] == "UCyoung:found":
                        v["snippet"]["publishedAt"] = iso(time.time() - 400 * DAY)
            return data

        api.get = get
        with mock.patch("engine.research.free_search.search_ids", lambda *a, **k: [f"{c}:found" for c in api.channels]):
            res = self._find(api)
        self.assertNotIn("UCyoung", {c["id"] for c in res["channels"]})

    def test_sp_param_filters(self) -> None:
        from engine.research import free_search

        self.assertEqual(free_search.sp_param("relevance", "medium"), "EgYIBRABGAM%3D")
        self.assertEqual(free_search.sp_param("relevance", "long"), "EgYIBRABGAI%3D")
        self.assertEqual(free_search.sp_param("viewCount", "long"), "CAMSBggFEAEYAg%3D%3D")

    def test_search_cache_saves_repeat(self) -> None:
        import httpx

        from engine.rewrite.channels import _Api

        env = mock.patch.dict("os.environ", {"STORY_VIDEO_YT_CACHE_OFF": "0"})
        env.start()
        self.addCleanup(env.stop)
        api = _Api(["KEY1"])
        calls = []

        def fake_get(url, params):
            calls.append(params.get("q"))
            return httpx.Response(200, json={"items": [{"id": {"videoId": "x"}}]})

        try:
            with mock.patch.object(api.http, "get", side_effect=fake_get):
                p = {"part": "snippet", "q": "кэш-тест-уникальный", "order": "relevance"}
                a = api.get("search", p)
                b = api.get("search", dict(p))
                api.get("channels", {"id": "1"})
                api.get("channels", {"id": "1"})
        finally:
            api.close()
        self.assertEqual(a, b)
        self.assertEqual(calls.count("кэш-тест-уникальный"), 1)
        self.assertEqual(len(calls), 3, "channels кэшем не пользуется")

    def test_search_quota_does_not_kill_keys_for_other_requests(self) -> None:
        import httpx

        from engine.rewrite.channels import KeysExhausted, _Api

        api = _Api(["KEY1"])

        def fake_get(url, params):
            if url.endswith("/search"):
                return httpx.Response(429, json={"error": {"errors": [{"reason": "rateLimitExceeded"}]}})
            return httpx.Response(200, json={"items": [1]})

        try:
            with mock.patch.object(api.http, "get", side_effect=fake_get):
                with self.assertRaises(KeysExhausted):
                    api.get("search", {"q": "ключ-тест-2"})
                self.assertEqual(api.get("videos", {"id": "x"}), {"items": [1]}, "videos.list на этом ключе ещё работает")
        finally:
            api.close()


class SourceApi(FakeApi):
    """FakeApi + канал-образец UCsource: его читают по @handle, id или ссылке на ролик."""

    SRC_ID = "UC" + "s" * 22

    def __init__(self) -> None:
        super().__init__()
        self.channels["UCsource"] = {"subs": 800, "created": 60, "found": (150_000, 25), "uploads": every(10, 3, 150_000)}
        self.source_found = True

    def _src(self) -> dict:
        return {"id": self.SRC_ID, "snippet": {"title": "Образец", "description": "Судьбы актрис", "defaultLanguage": "ru"},
                "statistics": {"subscriberCount": "800", "videoCount": "10"},
                "brandingSettings": {"channel": {"keywords": 'актрисы "судьбы звёзд" кино'}},
                "contentDetails": {"relatedPlaylists": {"uploads": "UUUCsource"}}}

    def get(self, path: str, params: dict) -> dict:
        if path == "channels" and ("forHandle" in params or params.get("id") == self.SRC_ID):
            self.calls.append((path, params))
            return {"items": [self._src()] if self.source_found else []}
        if path == "videos" and params["id"] == "abcdefghijk":
            self.calls.append((path, params))
            return {"items": [{"id": "abcdefghijk", "snippet": {"channelId": self.SRC_ID}}]}
        return super().get(path, params)


class SimilarTests(unittest.TestCase):
    def setUp(self) -> None:
        shutil.rmtree(publish_dir(), ignore_errors=True)
        self.addCleanup(shutil.rmtree, publish_dir(), True)

    def _similar(self, api, url="https://www.youtube.com/@obrazets", answer=None, **kw):
        # исходные ролики образца: у FakeApi канал UCsource — id «UCsource», а образец отдаётся как SRC_ID
        orig = api._video

        def video(vid):
            return orig(vid.replace(api.SRC_ID, "UCsource"))

        api._video = video
        api.channels[api.SRC_ID] = api.channels["UCsource"]
        ask = mock.MagicMock(return_value=answer if answer is not None else
                             json.dumps({"topic": "судьбы актрис", "language": "ru", "queries": ["судьба актрисы", "актрисы СССР"]},
                                        ensure_ascii=False))
        with mock.patch("engine.rewrite.channels._Api", lambda keys: api), mock.patch("engine.publish.polls.ask", ask):
            llm = kw.pop("llm", None)
            res = niches.find_similar(url, niches.Filters.of(kw.pop("flt", {})), ["key"], llm, **kw)
        return res, ask

    def test_same_criteria_and_source_excluded(self) -> None:
        res, _ask = self._similar(SourceApi())
        ids = [c["id"] for c in res["channels"]]
        self.assertNotIn(SourceApi.SRC_ID, ids, "образец в выдаче быть не должен")
        self.assertIn("UCyoung", ids)
        self.assertNotIn("UCbig", ids, "критерии те же: просмотры ниже подписчиков — мимо")
        self.assertNotIn("UCshort", ids)
        self.assertEqual(res["similar"]["title"], "Образец")
        self.assertEqual(res["similar"]["topic"], "судьбы актрис")
        self.assertEqual(res["niche"], "Похожие на «Образец»")
        self.assertEqual(niches.runs()[0]["similar"]["id"], SourceApi.SRC_ID, "сохранено в историю")

    def test_queries_are_model_queries_plus_best_video_titles(self) -> None:
        api = SourceApi()
        res, ask = self._similar(api)
        self.assertEqual(res["queries"][:2], ["судьба актрисы", "актрисы СССР"])
        self.assertEqual(len(res["queries"]), 2 + niches.TITLE_QUERIES)
        self.assertTrue(all(q.startswith("Ролик ") for q in res["queries"][2:]), "названия лучших роликов образца")
        self.assertLessEqual(len(res["queries"]), niches.MAX_QUERIES)
        self.assertIn("судьбы звёзд", ask.call_args_list[0].args[1], "ключевые слова канала уходят нейросети")

    def test_focus_steers_queries_and_topic_check(self) -> None:
        """Уточнение своими словами: запросы — вокруг него, проверка темы — только с этим акцентом, всё — в историю."""
        focus = "звёзды чукотского происхождения"
        res, ask = self._similar(SourceApi(), focus=focus, llm=("k", "u", "m"))
        first = ask.call_args_list[0]
        self.assertIn("ОБЯЗАТЕЛЬНОЕ УТОЧНЕНИЕ", first.args[1])
        self.assertIn(focus, first.args[1])
        checks = [c for c in ask.call_args_list if c.args[4] == "niche_verify"]
        self.assertTrue(checks and all(f"ОБЯЗАТЕЛЬНОЕ УТОЧНЕНИЕ: {focus}" in c.args[0] for c in checks))
        self.assertEqual(len([q for q in res["queries"] if q.startswith("Ролик ")]), 1,
                         "названия роликов образца уводят в общую тему — с уточнением одно")
        self.assertEqual(res["similar"]["focus"], focus)
        self.assertEqual(res["niche"], f"Похожие на «Образец» · {focus}")
        self.assertTrue(any(focus in n and "шире" in n for n in res.get("notes") or []), "мало каналов — сказали")
        self.assertEqual(niches.runs()[0]["similar"]["focus"], focus)
        plain, ask2 = self._similar(SourceApi())
        self.assertNotIn("УТОЧНЕНИЕ", ask2.call_args_list[0].args[1], "без уточнения — как раньше")
        self.assertNotIn("focus", plain["similar"])

    def test_language_from_source_unless_chosen(self) -> None:
        answer = json.dumps({"topic": "t", "language": "es", "queries": ["historias"]})
        api = SourceApi()
        res, _ = self._similar(api, answer=answer)
        searches = [p for path, p in api.calls if path == "search"]
        self.assertEqual((searches[0]["relevanceLanguage"], searches[0]["regionCode"]), ("es", "ES"))
        self.assertEqual(res["similar"]["language"], "es")
        api2 = SourceApi()
        res2, _ = self._similar(api2, answer=answer, auto_language=False, flt={"language": "de"})
        self.assertEqual(res2["similar"]["language"], "de", "язык выбрал пользователь — он главнее")

    def test_chosen_language_gets_queries_and_titles_in_that_language(self) -> None:
        """Образец на одном языке, человек выбрал другой: названия роликов образца на его языке в поиск не идут."""
        answer = json.dumps({"topic": "t", "language": "en", "queries": ["vidas de actrices", "actrices clasicas"],
                             "titles": ["Titulo uno", "Titulo dos", "Titulo tres"]})
        api = SourceApi()
        res, ask = self._similar(api, answer=answer, auto_language=False, flt={"language": "es"})
        self.assertEqual(res["queries"], ["vidas de actrices", "actrices clasicas", "Titulo uno", "Titulo dos", "Titulo tres"])
        self.assertFalse(any(q.startswith("Ролик ") for q in res["queries"]), "оригиналы названий — другой язык")
        self.assertIn("Язык поиска (ЗАДАН): es", ask.call_args_list[0].args[1])
        searches = [p for path, p in api.calls if path == "search"]
        self.assertEqual(searches[0]["relevanceLanguage"], "es")

    def test_chosen_language_without_translation_is_an_honest_error(self) -> None:
        with self.assertRaisesRegex(niches.SimilarError, "перевести запросы"):
            self._similar(SourceApi(), answer="не json", auto_language=False, flt={"language": "es"})

    def test_url_forms(self) -> None:
        for url in ("https://www.youtube.com/@obrazets", f"https://www.youtube.com/channel/{SourceApi.SRC_ID}",
                    "https://youtu.be/abcdefghijk", "https://www.youtube.com/watch?v=abcdefghijk&t=5s"):
            res, _ = self._similar(SourceApi(), url=url)
            self.assertEqual(res["similar"]["id"], SourceApi.SRC_ID, url)

    def test_bad_input_errors_are_human(self) -> None:
        api = SourceApi()
        with mock.patch("engine.rewrite.channels._Api", lambda keys: api):
            with self.assertRaisesRegex(niches.SimilarError, "Вставь ссылку"):
                niches.find_similar("  ", niches.Filters(), ["k"], None)
            with self.assertRaisesRegex(niches.SimilarError, "не понял ссылку"):
                niches.find_similar("https://example.com/x", niches.Filters(), ["k"], None)
            api.source_found = False
            with self.assertRaisesRegex(niches.SimilarError, "не найден"):
                niches.find_similar("https://www.youtube.com/@net", niches.Filters(), ["k"], None)
        with self.assertRaises(ValueError):
            niches.find_similar("https://www.youtube.com/@x", niches.Filters(), [], None)

    def test_without_llm_uses_titles_and_keywords(self) -> None:
        api = SourceApi()
        res, _ = self._similar(api, answer="")  # нейросеть вернула пустое
        self.assertTrue(res["queries"], "запросы есть и без нейросети")
        self.assertTrue(any(q.startswith("Ролик ") for q in res["queries"]))
        self.assertIn("судьбы звёзд", res["queries"], "фразы из ключевых слов канала")

    def test_source_without_long_videos_is_error(self) -> None:
        api = SourceApi()
        api.channels["UCsource"]["uploads"] = every(5, 2, 100_000, 0.5)  # одни Shorts
        with self.assertRaisesRegex(niches.SimilarError, "нет длинных роликов"):
            self._similar(api)

    def test_job_runner_wires_similar_mode(self) -> None:
        from engine.core.cancel import CancelToken
        from server import runners

        with self.assertRaisesRegex(ValueError, "YouTube Data API"):
            runners._niches_job({}, {"similar_url": "https://www.youtube.com/@x"}, {})
        seen = {}

        def fake(url, f, keys, llm, **kw):
            seen.update(url=url, lang=f.language, max_subs=f.max_subs, auto=kw["auto_language"], focus=kw.get("focus"))
            return {"channels": [], "stats": {"videos": 1, "channels": 1, "checked": 0, "passed": 0},
                    "similar": {"title": "Образец"}}

        cfg = {"youtube_api_keys": "k1"}
        with mock.patch.object(niches, "find_similar", fake):
            title, run = runners._niches_job(cfg, {"similar_url": "https://www.youtube.com/@x",
                                                   "filters": {"language": "auto", "max_subs": 5000}}, {})
            out = run(None, lambda *a: None, CancelToken())
            self.assertTrue(title.startswith("Поиск ниш: похожие"))
            self.assertEqual((seen["auto"], seen["max_subs"]), (True, 5000))
            self.assertIn("Образец", out["summary"])
            _t, run2 = runners._niches_job(cfg, {"similar_url": "u", "filters": {"language": "de"}}, {})
            run2(None, lambda *a: None, CancelToken())
            self.assertEqual((seen["auto"], seen["lang"]), (False, "de"), "язык выбран вручную — авто выключено")
            _t, run4 = runners._niches_job(cfg, {"similar_url": "u", "filters": {"language": "auto", "languages": ["pl", "en"]}}, {})
            run4(None, lambda *a: None, CancelToken())
            self.assertEqual((seen["auto"], seen["lang"]), (False, "pl"), "несколько языков — авто выключено, первый главный")
            _t, run5 = runners._niches_job(cfg, {"similar_url": "u", "focus": "  чукотские   звёзды ",
                                                 "filters": {"language": "auto"}}, {})
            run5(None, lambda *a: None, CancelToken())
            self.assertEqual(seen["focus"], "чукотские звёзды")
            self.assertIn("(чукотские звёзды)", _t)
        with mock.patch.object(niches, "find_similar", side_effect=niches.SimilarError("Канал не найден: u")):
            _t, run3 = runners._niches_job(cfg, {"similar_url": "u"}, {})
            with self.assertRaisesRegex(ValueError, "Канал не найден"):
                run3(None, lambda *a: None, CancelToken())


class FavoritesTests(unittest.TestCase):
    def setUp(self) -> None:
        shutil.rmtree(publish_dir(), ignore_errors=True)
        self.addCleanup(shutil.rmtree, publish_dir(), True)
        niches.save({"id": "r1", "at": 1000.0, "niche": "Судьбы", "filters": {"language": "es"}, "queries": [], "stats": {},
                     "channels": [{"id": "UC1", "title": "Один", "subs": 100}, {"id": "UC2", "title": "Два", "subs": 200}]})

    def test_added_channel_survives_history_removal_until_deleted_by_hand(self) -> None:
        self.assertTrue(niches.add_favorite("r1", "UC1"))
        niches.remove("r1")  # поиск ушёл из истории
        favs = niches.favorites()
        self.assertEqual([f["id"] for f in favs], ["UC1"], "в избранном остался")
        self.assertEqual((favs[0]["title"], favs[0]["found_in"], favs[0]["language"]), ("Один", "Судьбы", "es"))
        self.assertTrue(niches.remove_favorite("UC1"))
        self.assertEqual(niches.favorites(), [])
        self.assertFalse(niches.remove_favorite("UC1"))

    def test_twice_keeps_one_record_and_unknown_channel_is_refused(self) -> None:
        self.assertTrue(niches.add_favorite("r1", "UC1"))
        first = niches.favorites()[0]["saved_at"]
        self.assertTrue(niches.add_favorite("r1", "UC1"))
        self.assertEqual(len(niches.favorites()), 1)
        self.assertEqual(niches.favorites()[0]["saved_at"], first, "дата добавления не сбивается")
        self.assertFalse(niches.add_favorite("r1", "нет"))
        self.assertFalse(niches.add_favorite("нет", "UC1"))

    def test_newest_first_and_api(self) -> None:
        from fastapi.testclient import TestClient

        from server.app import app

        client = TestClient(app)
        self.assertEqual(client.post("/api/niches/favorites", json={"run_id": "r1", "channel_id": "UC1"}).status_code, 200)
        out = client.post("/api/niches/favorites", json={"run_id": "r1", "channel_id": "UC2"}).json()["favorites"]
        self.assertEqual([f["id"] for f in out], ["UC2", "UC1"])
        self.assertEqual(client.post("/api/niches/favorites", json={"run_id": "r1", "channel_id": "x"}).status_code, 404)
        self.assertEqual(client.delete("/api/niches/favorites/UC2").json()["favorites"][0]["id"], "UC1")
        self.assertEqual(client.delete("/api/niches/favorites/UC2").status_code, 404)


if __name__ == "__main__":
    unittest.main()
