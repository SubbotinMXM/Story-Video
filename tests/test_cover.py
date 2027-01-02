"""Обложки по образцу (engine.publish.cover) и материалы выкладки «Стоковых слайдов»."""

from __future__ import annotations

import _isolate  # noqa: F401  (до импорта engine)

import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx
from PIL import Image

from engine.publish import cover as cv
from engine.publish import slides_materials as sm
from engine.slides import ai_gen

REAL_CHECK_TEXT = cv.check_text


def setUpModule() -> None:
    """Проверка надписей ходит в сеть (нейросеть) — в тестах обложек она «всё верно»; свои тесты у неё ниже."""
    p = mock.patch.object(cv, "check_text", lambda llm, image, expected, language: (True, ""))
    p.start()
    unittest.addModuleCleanup(p.stop)
    # На одноцветных тестовых картинках лиц нет. Не скачиваем ради них модели OpenCV.
    p = mock.patch("engine.slides.faces.face_embeddings", return_value=[])
    p.start()
    unittest.addModuleCleanup(p.stop)


def png_bytes(w: int = 2048, h: int = 1152, noise: bool = True) -> bytes:
    import os

    img = Image.frombytes("RGB", (w, h), os.urandom(w * h * 3)) if noise else Image.new("RGB", (w, h), "red")
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


class FakeRoyal:
    """RoyalTechno: POST /v1/jobs → id, GET → succeeded, CDN → картинка."""

    def __init__(self, fail_first: int = 0) -> None:
        self.submitted: list[dict] = []
        self.fail_first = fail_first
        self.image = png_bytes(320, 180)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/jobs":
            body = json.loads(request.content)
            self.submitted.append(body)
            return httpx.Response(201, json={"id": f"job{len(self.submitted)}", "status": "queued"})
        if request.method == "GET" and request.url.path.startswith("/v1/jobs/"):
            jid = request.url.path.rsplit("/", 1)[-1]
            n = int(jid[3:])
            if n <= self.fail_first:
                return httpx.Response(200, json={"id": jid, "status": "failed", "error": {"message": "filter"}})
            return httpx.Response(200, json={"id": jid, "status": "succeeded",
                                             "output": {"type": "image", "url": f"https://cdn.x/{jid}.png"}})
        if request.url.host == "cdn.x":
            return httpx.Response(200, content=self.image)
        return httpx.Response(404)


class CoverGenerateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.fake = FakeRoyal()
        for p in (mock.patch.object(ai_gen, "_TRANSPORT", httpx.MockTransport(self.fake)),
                  mock.patch.object(cv, "POLL_SEC", 0.0)):
            p.start()
            self.addCleanup(p.stop)
        self.cs = cv.CoverSettings(api_key="k", model="nano-banana-pro-2k", variants=3, llm=("k", "u", "m"))

    def test_variants_with_reference_and_resolution(self) -> None:
        got = cv.generate(self.cs, "prompt", ["data:image/jpeg;base64,AAA"], self.tmp, "вариант1", 3)
        self.assertEqual(len(got), 3)
        sent = self.fake.submitted[0]
        self.assertEqual(sent["model"], "nano-banana-pro")
        self.assertEqual(sent["input"]["resolution"], "2k")
        self.assertEqual(sent["input"]["reference_image_urls"], ["data:image/jpeg;base64,AAA"])
        self.assertEqual(sent["input"]["aspect_ratio"], "landscape")

    def test_resume_does_not_pay_twice(self) -> None:
        cv.generate(self.cs, "prompt", [], self.tmp, "вариант1", 2)
        cv.generate(self.cs, "prompt", [], self.tmp, "вариант1", 2)
        self.assertEqual(len(self.fake.submitted), 2, "готовые варианты второй раз не заказываем")

    def test_cache_uses_the_whole_photo_and_checks_the_file(self) -> None:
        a, b = "one" + "X" * 250, "two" + "X" * 250
        cv.generate(self.cs, "prompt", [a], self.tmp, "вариант1", 1)
        file = cv.generate(self.cs, "prompt", [b], self.tmp, "вариант1", 1)[0]
        self.assertEqual(len(self.fake.submitted), 2)
        file.write_bytes(b"other portrait")
        cv.generate(self.cs, "prompt", [b], self.tmp, "вариант1", 1)
        self.assertEqual(file.read_bytes(), self.fake.image)
        self.assertEqual(len(self.fake.submitted), 2)

    def test_some_failed_still_returns_rest(self) -> None:
        self.fake.fail_first = 1
        got = cv.generate(self.cs, "prompt", [], self.tmp, "вариант1", 3)
        self.assertEqual(len(got), 2)

    def test_temporary_failure_retried(self) -> None:
        self.fake.fail_first = 1
        orig = self.fake.__call__

        def handler(request):
            r = orig(request)
            if request.method == "GET" and request.url.path.endswith("/job1"):
                return httpx.Response(200, json={"id": "job1", "status": "failed",
                                                 "error": {"code": "provider_error", "message": "A temporary provider error occurred. Please retry."}})
            return r

        with mock.patch.object(ai_gen, "_TRANSPORT", httpx.MockTransport(handler)), \
             mock.patch.object(cv, "TEMP_RETRY_PAUSE", 0):
            got = cv.generate(self.cs, "prompt", [], self.tmp, "вариант1", 1)
        self.assertEqual(len(got), 1)
        self.assertEqual(len(self.fake.submitted), 2, "временный сбой — повтор")

    def test_all_failed_is_error(self) -> None:
        self.fake.fail_first = 9
        with self.assertRaises(cv.CoverError):
            cv.generate(self.cs, "prompt", [], self.tmp, "вариант1", 2)

    def test_all_rejected_gets_as_many_extra_tries(self) -> None:
        """Все 3 варианта отклонены — ещё 3 попытки (всего 6); получились — обложка есть."""
        self.fake.fail_first = 3
        got = cv.generate(self.cs, "prompt", [], self.tmp, "вариант1", 3)
        self.assertEqual(len(got), 3)
        self.assertEqual(len(self.fake.submitted), 6)

    def test_all_six_rejected_names_the_count(self) -> None:
        self.fake.fail_first = 99
        with self.assertRaises(cv.NothingMade) as caught:
            cv.generate(self.cs, "prompt", [], self.tmp, "вариант1", 3)
        self.assertEqual(caught.exception.tries, 6)
        self.assertEqual(len(self.fake.submitted), 6, "больше шести не пробуем")

    def test_one_good_variant_means_no_extra_tries(self) -> None:
        self.fake.fail_first = 2
        self.assertEqual(len(cv.generate(self.cs, "prompt", [], self.tmp, "вариант1", 3)), 1)
        self.assertEqual(len(self.fake.submitted), 3)

    def _filtered(self, reject=lambda inp: True, message="Your request was rejected by the content filter."):
        """Генератор с фильтром содержимого: reject(вход) — какие задачи отклонить. → (подмена, отправленное)."""
        sent: list[dict] = []
        image = self.fake.image

        def handler(request):
            if request.method == "POST":
                sent.append(json.loads(request.content)["input"])
                return httpx.Response(201, json={"id": f"job{len(sent)}", "status": "queued"})
            if request.url.host == "cdn.x":
                return httpx.Response(200, content=image)
            jid = request.url.path.rsplit("/", 1)[-1]
            if reject(sent[int(jid[3:]) - 1]):
                return httpx.Response(200, json={"id": jid, "status": "failed", "error": {"message": message}})
            return httpx.Response(200, json={"id": jid, "status": "succeeded",
                                             "output": {"type": "image", "url": f"https://cdn.x/{jid}.png"}})

        return mock.patch.object(ai_gen, "_TRANSPORT", httpx.MockTransport(handler)), sent

    def test_portrait_filter_retry_keeps_reference_and_changes_scene_once(self) -> None:
        refs = ["data:image/jpeg;base64,AAA"]
        patch, sent = self._filtered(lambda inp: inp["prompt"] == "first")
        with patch:
            got = cv.generate(self.cs, "first", refs, self.tmp, "портрет", 1, edit_only=True,
                              calm=lambda: ("safe scene", refs))
        self.assertEqual([x["prompt"] for x in sent], ["first", "safe scene"])
        self.assertEqual(sent[-1]["reference_image_urls"], refs)
        self.assertIn(cv.CALM_TAG, got[0].stem)

    def test_portrait_filter_never_retries_without_faces(self) -> None:
        patch, sent = self._filtered()
        with patch, self.assertRaises(cv.NothingMade):
            cv.generate(self.cs, "first", ["data:image/jpeg;base64,AAA"], self.tmp, "портрет", 1,
                        edit_only=True, calm=lambda: ("safe", []))
        self.assertEqual(len(sent), 1)

    def test_calm_version_only_after_three_filter_refusals(self) -> None:
        for count, as_set in ((1, 3), (2, 3), (3, 3), (4, 4)):
            tmp = Path(tempfile.mkdtemp())
            patch, sent = self._filtered(lambda inp: inp["prompt"] == "prompt")
            with patch:
                got = cv.generate(self.cs, "prompt", [], tmp, "вариант1", count, calm=lambda: ("calm", []))
            self.assertEqual([i["prompt"] for i in sent], ["prompt"] * as_set + ["calm"] * count, count)
            self.assertTrue(all(cv.CALM_TAG in v.stem for v in got))

    def test_refused_donor_image_stays_clickbait_without_it(self) -> None:
        """18.12: провайдер не принял образец донора (дети) — та же картинка не пройдёт: без повторов «как есть»
        и без спокойного варианта — тот же цепляющий промпт без образца и без детей, с фото людей."""
        from engine.publish.cover_prompts import NO_DONOR_IMAGE_EN

        donor, face = "data:image/jpeg;base64,DONOR", "data:image/jpeg;base64,FACE"
        msg = ("The provider refused the input image at upload. The same file will be refused again — "
               "use a different image, or re-encode it as JPEG/PNG and retry.")
        patch, sent = self._filtered(lambda inp: donor in (inp.get("reference_image_urls") or []), msg)
        with patch, mock.patch.object(cv, "TEMP_RETRY_PAUSE", 0):
            got = cv.generate(self.cs, "prompt", [donor, face], self.tmp, "вариант1", 2,
                              calm=lambda: self.fail("отказ картинки — не повод для спокойного варианта"))
        self.assertEqual(len(got), 2)
        self.assertEqual([(i["prompt"], i.get("reference_image_urls")) for i in sent],
                         [("prompt", [donor, face])] * 2 + [(f"{NO_DONOR_IMAGE_EN}\n\nprompt", [face])] * 2)

    def test_filter_against_donor_image_stays_clickbait(self) -> None:
        """Фильтр отклоняет только вариант с образцом донора — не спокойный, а тот же цепляющий без него и без детей."""
        from engine.publish.cover_prompts import NO_DONOR_IMAGE_EN

        donor, face = "data:image/jpeg;base64,DONOR", "data:image/jpeg;base64,FACE"
        patch, sent = self._filtered(lambda inp: donor in (inp.get("reference_image_urls") or []))
        with patch:
            got = cv.generate(self.cs, "prompt", [donor, face], self.tmp, "вариант1", 2,
                              calm=lambda: self.fail("без образца получилось — спокойный не нужен"))
        self.assertEqual(len(got), 2)
        self.assertEqual([(i["prompt"], i.get("reference_image_urls")) for i in sent],
                         [("prompt", [donor, face])] * 3 + [(f"{NO_DONOR_IMAGE_EN}\n\nprompt", [face])] * 2)

    def test_filter_refusing_everything_stops(self) -> None:
        patch, sent = self._filtered()
        with patch, self.assertRaises(cv.NothingMade) as caught:
            cv.generate(self.cs, "prompt", [], self.tmp, "вариант1", 3, calm=lambda: ("calm", []))
        self.assertEqual((len(sent), caught.exception.tries), (6, 6))

    def test_other_failures_never_go_calm(self) -> None:
        self.fake.fail_first = 99
        with self.assertRaises(cv.NothingMade):
            cv.generate(self.cs, "prompt", [], self.tmp, "вариант1", 3,
                        calm=lambda: self.fail("не фильтр — настроенный промпт не меняем"))

    def test_cover_goes_calm_with_same_text(self) -> None:
        """Целиком: три отказа настроенного варианта → спокойный без картинки донора, надписи (с матом) те же."""
        patch, sent = self._filtered(lambda inp: "Match the reference's level" in inp["prompt"])
        text = ["НУ И СУКА", "ОН ЕЁ БРОСИЛ"]
        picked: list[bool] = []

        def pick(*a, **k):
            picked.append(k["calm"])
            return 0, True, "ok"

        with patch, mock.patch.object(cv, "analyze_full", lambda *a, **k: {
                "prompt": "deep cleavage " * 10, "text": text, "original_text": text, "people": []}), \
                mock.patch.object(cv, "_ask_image", lambda *a, **k: {}), \
                mock.patch.object(cv, "_ask_text", lambda *a, **k: {"prompt": "a modest scene " * 10}), \
                mock.patch.object(cv, "check_text", lambda *a, **k: (True, "")), \
                mock.patch.object(cv, "pick_best", pick):
            res = cv.make_cover(self.cs, self.tmp, reference=png_bytes(800, 450, noise=False), language="ru")
            paid = len(sent)
            cv.make_cover(self.cs, self.tmp, reference=png_bytes(800, 450, noise=False), language="ru")
        n, f = self.cs.variants, cv.FILTER_TRIES  # отказы фильтра добираются до FILTER_TRIES (они бесплатные)
        # с образцом — f отказов; затем та же цепляющая без образца (тоже отказ) — и только потом спокойный
        b = max(n, f)  # без образца — тоже до FILTER_TRIES попыток
        full, bare, calm = sent[:f], sent[f:f + b], sent[f + b:f + b + n]
        self.assertTrue(all("deep cleavage" in i["prompt"] and i["reference_image_urls"] for i in full))
        self.assertTrue(all("deep cleavage" in i["prompt"] and "reference_image_urls" not in i for i in bare))
        for i in calm:
            self.assertIn('"НУ И СУКА" / "ОН ЕЁ БРОСИЛ"', i["prompt"])
            self.assertNotIn("deep cleavage", i["prompt"])
            self.assertNotIn("reference_image_urls", i)
        self.assertEqual((paid, picked[0], res.acceptable), (f + b + n, True, True))
        self.assertTrue(any("спокойном" in n for n in res.notes), res.notes)
        self.assertEqual(len(sent), 2 * (f + b) + n, "повтор: снова три настроенных, готовый спокойный второй раз не заказываем")

    def test_no_money_is_not_retried(self) -> None:
        calls = []

        def handler(request):
            calls.append(request.method)
            return httpx.Response(402, json={"error": {"code": "insufficient_balance", "message": "no funds"}})

        with mock.patch.object(ai_gen, "_TRANSPORT", httpx.MockTransport(handler)):
            with self.assertRaises(cv.CoverError) as caught:
                cv.generate(self.cs, "prompt", [], self.tmp, "вариант1", 3)
        self.assertNotIsInstance(caught.exception, cv.NothingMade, str(caught.exception))
        self.assertEqual(calls.count("POST"), 1, "денег нет — не долбим генератор")

    def test_unknown_model(self) -> None:
        self.cs.model = "veo-3.1-lite"
        with self.assertRaises(cv.CoverError):
            cv.generate(self.cs, "p", [], self.tmp, "в", 1)

    def test_no_key(self) -> None:
        self.cs.api_key = ""
        with self.assertRaises(cv.CoverError):
            cv.generate(self.cs, "p", [], self.tmp, "в", 1)


class CoverCheckCacheTest(unittest.TestCase):
    def test_repeated_vision_uses_only_complete_answers(self) -> None:
        client = mock.Mock()
        client.complete_vision.side_effect = ['{}', '{"banned":[]}', '{"banned":[1]}', '{"banned":[]}']
        with mock.patch.object(cv, "_client", return_value=client), mock.patch.object(cv, "_image_checks", {}):
            args = (("k", "codex://chatgpt", ""), "cover_safety", "проверка")
            self.assertEqual(cv._ask_image(*args, "лист", b"v1"), {})
            self.assertEqual(cv._ask_image(*args, "лист", b"v1"), {"banned": []})
            self.assertEqual(cv._ask_image(*args, "лист", b"v1"), {"banned": []})
            self.assertEqual(cv._ask_image(*args, "лист", b"v2"), {"banned": [1]})
            self.assertEqual(cv._ask_image(*args, "другой", b"v2"), {"banned": []})
        self.assertEqual(client.complete_vision.call_count, 4)


class MakeCoverTest(unittest.TestCase):
    def setUp(self) -> None:
        alike = mock.patch.object(cv.cover_portraits, "most_alike", lambda ref, roles, variants, photos=(): variants)
        alike.start()  # лица здесь — заглушки, сравнивать их нечем; сам отбор — в test_less_alike_variants_are_dropped
        self.addCleanup(alike.stop)
        self.tmp = Path(tempfile.mkdtemp())
        self.cs = cv.CoverSettings(api_key="k", variants=2, llm=("k", "u", "m"))
        self.rounds = 0
        self.people: list[dict] = []
        roles = mock.patch.object(cv.cover_portraits, "classify", side_effect=lambda llm, ref, n, hints, expected:
                                  ["star" if expected else "extra"] * n)
        roles.start()
        self.addCleanup(roles.stop)

        def gen(cs, prompt, refs, work, tag, count, **kw):
            self.rounds += 1
            self.prompt, self.refs = prompt, refs
            out = []
            for n in range(1, count + 1):
                p = work / f"{tag}_{n}.png"
                p.write_bytes(png_bytes(640, 360, noise=False))
                out.append(p)
            return out

        for p in (mock.patch.object(cv, "generate", gen),
                  mock.patch.object(cv, "_ask_image", lambda *a, **k: {}),  # проверка вариантов: всё допустимо
                  mock.patch.object(cv, "analyze_full", lambda llm, ref, lang, **k: {
                      "prompt": "P" * 100, "text": ["ВЬЕТНАМ", "ДЛЯ ВЗРОСЛЫХ"], "original_text": ["X"],
                      "people": self.people}),
                  mock.patch.object(cv, "concept", lambda llm, story, lang, **k: ("C" * 100, ["ТЕКСТ"]))):
            p.start()
            self.addCleanup(p.stop)

    def test_saved_caption_after_editor_and_misread(self) -> None:
        ref = png_bytes(800, 450, noise=False)
        old = {"text": ["КТО ДЁРГАЛ", "ЗА НИТИ?"], "original_text": ["КТО ДЕРЖАЛ", "ЗА НИТИ?"],
               "prompt": "КТО ДЁРГАЛ / ЗА НИТИ?", "natural": True, "chosen": "вариант1_1.png",
               "source": cv.hashlib.sha1(cv.to_jpeg(ref)).hexdigest(), "calm_prompt": "старая надпись"}
        info = self.tmp / cv.INFO_FILE
        info.write_text(json.dumps(old), encoding="utf-8")
        with mock.patch.object(cv, "analyze_full", side_effect=AssertionError("лишний разбор")), \
                mock.patch.object(cv, "_ask_text", side_effect=AssertionError("лишний запрос")), \
                mock.patch.object(cv, "pick_best", return_value=(0, True, "ок")):
            res = cv.make_cover(self.cs, self.tmp, reference=ref, language="ru")
        self.assertEqual(res.text, ["КТО БЫЛ", "КУКЛОВОДОМ?"])
        self.assertNotIn("ДЁРГАЛ", self.prompt)
        self.assertEqual(json.loads(info.read_text(encoding="utf-8"))["calm_prompt"], "")

    def test_whole_phrase_across_lines(self) -> None:
        original = ["КТО ДЁРГАЛ", "ЗА НИТИ?"]
        with mock.patch.object(cv, "_ask_text", side_effect=AssertionError("лишний запрос")):
            self.assertEqual(cv.fresh_text(None, ["КТО ТЯНУЛ", "ЗА НИТИ?"], original, "ru"),
                             ["КТО БЫЛ", "КУКЛОВОДОМ?"])
        self.assertTrue(cv.copied_phrases(["Кто дергал за", "нити"], original))
        self.assertFalse(cv.copied_phrases(["КТО БЫЛ", "КУКЛОВОДОМ?"], original))
        self.assertFalse(cv.copied_phrases(["КТО СТОЯЛ", "ЗА НИМИ?"], original))
        self.assertFalse(cv.copied_phrases(["СРОЧНО"], ["СРОЧНО"]))

    def test_reference_flow_picks_and_saves_jpeg(self) -> None:
        with mock.patch.object(cv, "pick_best", lambda *a, **k: (1, True, "ярче")):
            res = cv.make_cover(self.cs, self.tmp, reference=png_bytes(800, 450, noise=False), language="ru")
        self.assertEqual(self.rounds, 1)
        self.assertEqual(res.path.name, "обложка.jpg")
        self.assertEqual(Image.open(res.path).size, (1920, 1080))
        self.assertIn('"ВЬЕТНАМ" / "ДЛЯ ВЗРОСЛЫХ"', self.prompt, "надписи — дословно в промпт генератору")
        self.assertIn("NEW, different individual", self.prompt, "люди — другие")
        self.assertTrue(self.refs and self.refs[0].startswith("data:image/jpeg;base64,"))
        self.assertTrue((self.tmp / "образец.jpg").is_file())

    def test_known_people_stay_with_other_photos(self) -> None:
        from engine.publish import cover_people

        self.people = [{"name": "Алла Пугачёва", "where": "top row, 1st"}, {"name": "Максим Галкин", "where": "center"}]
        photo = self.tmp / "pug.jpg"
        photo.write_bytes(png_bytes(300, 300, noise=False))
        found = {}

        def find(names, ref, work, **k):
            found["names"] = names
            return {"Алла Пугачёва": photo, "Максим Галкин": None}

        with mock.patch("engine.slides.faces.face_boxes", return_value=[]), \
                mock.patch("engine.slides.faces.face_embeddings", return_value=[object()]), \
                mock.patch.object(cv, "verify_people", lambda llm, ref, work, pp, ph, **k: (pp, ph)), \
                mock.patch.object(cv.cover_portraits, "problem", return_value=""), \
                mock.patch.object(cover_people, "find_photos", find), \
                mock.patch.object(cv, "pick_best", lambda *a, **k: (0, True, "ок")):
            res = cv.make_cover(self.cs, self.tmp, reference=png_bytes(800, 450, noise=False), language="ru",
                                title="Охуевшие звёзды")
        self.assertEqual(found["names"], ["Алла Пугачёва", "Максим Галкин"])
        self.assertEqual(len(self.refs), 2, "образец + настоящее фото Пугачёвой")
        self.assertIn("REAL PEOPLE", self.prompt)
        self.assertIn("Алла Пугачёва (top row, 1st): use the face from attached image 2", self.prompt)
        self.assertIn("Максим Галкин (center): keep this same person", self.prompt)
        self.assertIn("never censor", self.prompt)
        self.assertTrue(any("Максим Галкин" in n and "не нашлось" in n for n in res.notes))

    def test_portraits_checked_even_without_names(self) -> None:
        from engine.publish import cover_portraits

        ref = png_bytes(800, 450, noise=False)
        with mock.patch("engine.slides.faces.face_boxes", return_value=[(0, 0, 50, 50)]), \
                mock.patch.object(cv, "more_people", return_value=[]) as more, \
                mock.patch("engine.slides.faces.face_embeddings", return_value=[object()]), \
                mock.patch.object(cover_portraits, "problem", side_effect=["другая причёска", ""]), \
                mock.patch.object(cv, "pick_best", return_value=(0, True, "ок")) as pick:
            res = cv.make_cover(self.cs, self.tmp, reference=ref, language="ru", title="Три телезвезды",
                                story="Ведущий Леонид Якубович пришёл в студию.")
        self.assertIn("Леонид Якубович", more.call_args.kwargs["title"])
        self.assertIn("IDENTITY FIRST", self.prompt)
        self.assertIn("direct eye contact", self.prompt)
        self.assertEqual(self.refs[0], cv.data_uri(cv.to_jpeg(ref)))
        self.assertEqual([v.name for v in pick.call_args.args[2]], ["вариант1_2.png"])
        self.assertTrue(res.acceptable)

    def test_collage_retry_uses_the_draft_and_original_portraits(self) -> None:
        self.people = [{"name": "Чужое имя", "where": "top right corner portrait"}]
        boxes = [(10, 10, 60, 60), (12, 210, 60, 60), (400, 10, 60, 60), (403, 210, 60, 60)]
        cp = cv.cover_portraits
        with mock.patch.object(cp.faces, "face_boxes", return_value=boxes), \
                mock.patch.object(cp.faces, "face_embeddings", return_value=list("abcd")), \
                mock.patch.object(cp, "problem", side_effect=["внешность — портрет №3", "снимок", ""]), \
                mock.patch.object(cv, "pick_best", return_value=(0, True, "ок")):
            self.assertEqual(cp.order_reference(b"", list("abcd")), (list("acbd"), True))
            cv.make_cover(self.cs, self.tmp, reference=png_bytes(800, 450, noise=False),
                          language="ru", title="Звёзды ТВ")
        self.assertEqual(self.rounds, 2)
        self.assertEqual(len(self.refs), 6)
        self.assertIn("LAST image is a draft", self.prompt)
        self.assertIn("numbers 3", self.prompt)
        self.assertNotIn("Чужое имя", self.prompt)
        self.assertIn("Face 2 in image 1: use image 3", self.prompt)

    def test_small_detection_must_be_confirmed_by_editor(self) -> None:
        import numpy as np

        cp = cv.cover_portraits
        variant = self.tmp / "маленькая.png"
        variant.write_bytes(png_bytes(800, 450))
        a, b, c = np.eye(3)
        boxes = [(208, 96, 266, 356), (1037, 151, 222, 280), (974, 92, 60, 69)]
        verdict = {"portraits": [dict(same_look=True, same_gaze=True, new_shot=True)] * 2}
        current = [a * 0.8, b * 0.8, c]
        with mock.patch.object(cp.faces, "face_embeddings", return_value=current), \
                mock.patch.object(cp.faces, "face_boxes", side_effect=lambda *a, **k: boxes[:2] if "max_side" in k else boxes[:]), \
                mock.patch.object(cv, "contact_sheet", return_value=(b"sheet", "лист")), \
                mock.patch.object(cv, "_ask_image", return_value=verdict):
            args = (b"", [a, b], variant, ())
            self.assertTrue(cp.problem(*args))
            verdict["same_cast"] = False
            self.assertTrue(cp.problem(*args))
            verdict["same_cast"] = True
            self.assertEqual(cp.problem(*args), "")
            current[-1] = a
            self.assertTrue(cp.problem(*args))
            current[-1] = c
            # Две героини на приёме, гости в глубине зала.
            current.append(c)
            boxes.append((95, 140, 50, 60))
            self.assertEqual(cp.problem(*args), "")
            verdict["same_cast"] = False
            self.assertTrue(cp.problem(*args))
            verdict["same_cast"] = True
            current[-1] = a
            self.assertTrue(cp.problem(*args))
            current[-1] = c
            boxes[-1] = (790, 90, 206, 262)
            self.assertTrue(cp.problem(*args))

    def test_same_shot_retry_uses_the_two_original_faces(self) -> None:
        cp = cv.cover_portraits
        self.people = [{"name": "Ошибочная подсказка", "where": "right"}]
        with mock.patch.object(cp.faces, "face_boxes", return_value=[(20, 10, 70, 70), (500, 60, 60, 60)]), \
                mock.patch.object(cp.faces, "face_embeddings", return_value=[object(), object()]), \
                mock.patch.object(cp, "problem", side_effect=["тот же снимок героя — портрет №2", "тот же снимок героя", ""]), \
                mock.patch.object(cv, "more_people", return_value=self.people), \
                mock.patch("engine.publish.cover_people.find_photos", return_value={}) as search, \
                mock.patch.object(cv, "pick_best", return_value=(0, True, "ок")):
            cv.make_cover(self.cs, self.tmp, reference=png_bytes(800, 450, noise=False), language="ru")
        self.assertEqual(search.call_count, 1)
        self.assertNotIn("Ошибочная подсказка", self.prompt)
        self.assertEqual(len(self.refs), 3)
        self.assertIn("numbers 2", self.prompt)
        self.assertIn("different photograph", self.prompt)
        self.assertIn("blurred layout ONLY", self.prompt)

    def test_no_fallback_to_strangers(self) -> None:
        with mock.patch("engine.slides.faces.face_boxes", return_value=[(0, 0, 50, 50)]), \
                mock.patch.object(cv, "more_people", return_value=[]), \
                mock.patch("engine.slides.faces.face_embeddings", return_value=[object()]), \
                mock.patch.object(cv.cover_portraits, "problem", return_value="подмена") as check:
            with self.assertRaisesRegex(cv.CoverError, "подмена"):
                cv.make_cover(self.cs, self.tmp, reference=png_bytes(800, 450, noise=False),
                              language="ru", title="Три звезды ТВ")
        self.assertEqual(check.call_count, 3)
        self.assertFalse((self.tmp / "обложка.jpg").exists())

    def test_portrait_needs_both_likeness_and_new_shot(self) -> None:
        import numpy as np
        from engine.publish import cover_portraits

        a, b = np.eye(2)
        original = [a]
        variant = self.tmp / "кадр.png"
        with mock.patch("engine.slides.faces.face_embeddings", return_value=[0.8 * a + 0.6 * b]), \
                mock.patch.object(cv, "contact_sheet", return_value=(b"sheet", "лист")), \
                mock.patch.object(cv, "_ask_image") as ask:
            for rows in ([], [{"same_look": True}], [{"same_look": False, "new_shot": True}],
                         [{"same_look": True, "same_gaze": True, "new_shot": False},
                         {"same_look": True, "same_gaze": False, "new_shot": True}]):
                ask.return_value = {"portraits": rows}
                self.assertTrue(cover_portraits.problem(b"ref", original, variant, self.cs.llm))
            ask.return_value = {"portraits": [{"same_look": True, "same_gaze": True, "new_shot": True}]}
            self.assertEqual(cover_portraits.problem(b"ref", original, variant, self.cs.llm), "")
        with mock.patch("engine.slides.faces.face_embeddings", return_value=[a]):
            self.assertTrue(cover_portraits.problem(b"ref", original, variant, self.cs.llm))

    def test_real_photo_given_to_generator_is_shown_to_checker(self) -> None:
        """26.12.2026: Мордюкова на образце со стрижкой, на найденном фото с косами — генератор нарисовал косы,
        а проверка видела только образец и браковала все варианты."""
        import io

        import numpy as np
        from PIL import Image
        from engine.publish import cover_portraits as cp

        a, b = np.eye(2)
        ref, variant, photo = png_bytes(800, 450, noise=False), self.tmp / "в.png", self.tmp / "фото.jpg"
        variant.write_bytes(ref)
        Image.new("RGB", (300, 900), "blue").save(photo)
        seen = []

        def ask(llm, label, system, user, sheet):
            seen.append((user, Image.open(io.BytesIO(sheet)).size[1]))
            return {"portraits": [{"same_look": True, "same_gaze": True, "new_shot": True}]}

        with mock.patch("engine.slides.faces.face_embeddings", return_value=[0.8 * a + 0.6 * b]), \
                mock.patch.object(cv, "_ask_image", ask):
            self.assertEqual(cp.problem(ref, [a], variant, self.cs.llm), "")
            self.assertEqual(cp.problem(ref, [a], variant, self.cs.llm, photos=[photo]), "")
        self.assertNotIn("НАСТОЯЩ", seen[0][0])
        self.assertIn("НАСТОЯЩ", seen[1][0])
        self.assertGreater(seen[1][1], seen[0][1], "фото героя добавлено на лист")
        # чужое лицо отсеивается сравнением лиц ещё до нейросети, фото этого не отменяет
        with mock.patch("engine.slides.faces.face_embeddings", return_value=[b]), \
                mock.patch.object(cv, "_ask_image", side_effect=AssertionError("спрашивать не нужно")):
            self.assertTrue(cp.problem(ref, [a], variant, self.cs.llm, photos=[photo]))

    def test_incomplete_portrait_answer_is_asked_again(self) -> None:
        """26.12.2026: «не все портреты проверены» — нейросеть ответила не про всех героев, и годная обложка
        браковалась. Теперь число героев названо, неполный ответ переспрашивается; настоящий отказ — нет."""
        import numpy as np
        from engine.publish import cover_portraits as cp

        a, b, c = np.eye(3)
        good = {"same_look": True, "same_gaze": True, "new_shot": True}
        users = []

        def run(*answers):
            queue = list(answers)
            users.clear()

            def ask(llm, label, system, user, image):
                users.append(user)
                return {"portraits": queue.pop(0)}

            with mock.patch("engine.slides.faces.face_embeddings",
                            return_value=[0.8 * a + 0.6 * c, 0.8 * b + 0.6 * c]), \
                    mock.patch.object(cv, "contact_sheet", return_value=(b"sheet", "лист")), \
                    mock.patch.object(cv, "_ask_image", ask):
                return cp.problem(b"ref", [a, b], self.tmp / "в.png", self.cs.llm)

        self.assertEqual(run([good], [good, {"same_look": True}], [good, good]), "")
        self.assertEqual(len(users), 3)
        self.assertIn("portraits: 2", users[0])
        self.assertIn("не все", run([good], [], None), "так и не ответила — не ставим")
        self.assertIn("сходство", run([good, {**good, "same_look": False}]), "настоящий отказ не переспрашиваем")

    def test_same_person_is_not_proof_of_same_photo(self) -> None:
        import numpy as np
        from engine.publish import cover_portraits as cp

        a, b = np.eye(2)
        row = {"same_look": True, "same_gaze": True, "new_shot": False}
        with mock.patch("engine.slides.faces.face_embeddings", return_value=[0.96 * a + 0.28 * b]), \
                mock.patch.object(cv, "contact_sheet", return_value=(b"sheet", "лист")), \
                mock.patch.object(cv, "_ask_image", return_value={"portraits": [row]}), \
                mock.patch.object(cp, "_photo_similarity", return_value=[0.84]) as similarity:
            def reason():
                return cp.problem(b"ref", [a], self.tmp / "кадр.png", self.cs.llm)

            self.assertEqual(reason(), "")
            row["same_gaze"] = False
            self.assertIn("взгляда", reason())
            row["same_gaze"] = True
            similarity.return_value = None
            self.assertIn("снимок", reason())
            similarity.return_value = [0.99]
            row["new_shot"] = True
            self.assertIn("снимок", reason())

    def test_empty_people_cannot_request_new_presenters(self) -> None:
        bad = "Three adult television presenters. A new elderly man and a new blonde with a different face."
        data = {"prompt": bad, "people": [], "portraits": False, "text": ["НА ПЕРВОМ"], "original_text": []}
        with mock.patch.object(cv, "analyze_full", return_value=data), \
                mock.patch("engine.slides.faces.face_boxes", return_value=[(0, 0, 80, 80)] * 3), \
                mock.patch("engine.slides.faces.face_embeddings", return_value=[object()] * 3), \
                mock.patch.object(cv, "more_people", return_value=[]), \
                mock.patch.object(cv.cover_portraits, "problem", return_value=""), \
                mock.patch.object(cv, "pick_best", return_value=(0, True, "ок")):
            cv.make_cover(self.cs, self.tmp, reference=png_bytes(800, 450, noise=False), language="ru")
        self.assertIn("IDENTITY FIRST", self.prompt)
        self.assertIn("НА ПЕРВОМ", self.prompt)
        self.assertNotIn("A new elderly man", self.prompt)
        self.assertNotIn("NEW, different individual", self.prompt)

    def test_anonymous_people_keep_the_old_rules(self) -> None:
        self.assertFalse(cv.cover_portraits.cast_subject("Встреча в пути", "No recognizable public figures."))
        ref = png_bytes(800, 450, noise=False)
        with mock.patch.object(cv, "more_people", side_effect=AssertionError("не подборка звёзд")), \
                mock.patch.object(cv, "pick_best", return_value=(0, True, "ок")), \
                mock.patch("engine.slides.faces.face_boxes", return_value=[(0, 0, 80, 80)]):
            cv.make_cover(self.cs, self.tmp, reference=ref, language="ru", title="Звёзды в ночном небе")
            self.assertNotIn("IDENTITY FIRST", self.prompt)
            self.assertIn("NEW, different individual", self.prompt)
        with mock.patch.object(cv, "analyze_full", return_value={"prompt": "P" * 100, "text": [],
                                                                "original_text": [], "people": [], "portraits": False}), \
                mock.patch.object(cv, "pick_best", return_value=(0, True, "ок")), \
                mock.patch("engine.slides.faces.face_boxes", side_effect=AssertionError("безымянный герой")):
            cv.make_cover(self.cs, self.tmp / "other", reference=ref, language="ru", title="Встреча с артистом")
            self.assertNotIn("IDENTITY FIRST", self.prompt)

    def test_mixed_portraits_keep_only_stars(self) -> None:
        import numpy as np

        a, b, stranger = np.eye(3)
        new_shot = 0.8 * a + 0.6 * stranger
        verdict = {"helpers_ok": True, "portraits": [{"same_look": True, "same_gaze": True, "new_shot": True}]}
        with mock.patch.object(cv, "contact_sheet", return_value=(b"sheet", "лист")), \
                mock.patch.object(cv, "_ask_image", return_value=verdict), \
                mock.patch("engine.slides.faces.face_embeddings") as detect:
            def reason(current):
                detect.return_value = current
                return cv.cover_portraits.problem(b"ref", [a, b], self.tmp / "v.jpg", self.cs.llm, ["star", "extra"])

            self.assertEqual(reason([stranger, new_shot]), "")
            self.assertEqual(reason([stranger, new_shot, -stranger]), "")
            self.assertIn("случайного", reason([b, new_shot]))
            self.assertIn("героев", reason([stranger, stranger]))
            self.assertIn("героев", reason([new_shot, new_shot]))
            verdict["helpers_ok"] = False
            self.assertIn("количество", reason([new_shot]))
            self.assertIn("случайного", reason([stranger, new_shot, -stranger]))
            verdict.pop("helpers_ok")
            self.assertTrue(reason([stranger, new_shot]))

    def test_inset_partner_is_not_a_second_lead(self) -> None:
        import numpy as np

        lead, partner, other = np.eye(3)
        new_shot = 0.8 * lead + 0.6 * other
        profile = 0.39 * lead + 0.92 * other
        with mock.patch("engine.slides.faces.face_embeddings", return_value=[new_shot, profile]):
            why = cv.cover_portraits.problem(b"ref", [lead, partner], self.tmp / "v.jpg", None, ["star", "extra"])
        self.assertIn("повтор лица", why)
        self.assertIn("supporting role", cv.cover_portraits.retry_hint(why))

    def test_one_star_twice_and_helpers_turned_away(self) -> None:
        import numpy as np

        a, b, helper, other = np.eye(4)
        roles = ["star", "star", "extra"]
        second = 0.6 * a + 0.8 * b
        shots = [0.8 * a + 0.6 * other, 0.8 * second + 0.6 * other]
        rows = [dict(same_look=True, same_gaze=True, new_shot=True) for _ in shots]
        verdict = {"portraits": rows, "helpers_ok": True}
        with mock.patch.object(cv, "contact_sheet", return_value=(b"sheet", "лист")), \
                mock.patch.object(cv, "_ask_image", return_value=verdict) as ask, \
                mock.patch("engine.slides.faces.face_embeddings") as detect:
            def reason(current):
                detect.return_value = current
                return cv.cover_portraits.problem(b"ref", [a, second, helper], self.tmp / "v.jpg", None, roles)

            self.assertEqual(reason(shots), "")
            self.assertIn("helpers_ok", ask.call_args.args[2])
            with mock.patch.object(cv.cover_portraits, "_photo_similarity", return_value=[0.98, 0.91, 0.31]):
                rows[1]["new_shot"] = False
                self.assertEqual(reason(shots), "")
                rows[0]["new_shot"] = False
                self.assertIn("снимок", reason(shots))
                rows[0]["new_shot"] = rows[1]["new_shot"] = True
            self.assertIn("количество", reason(shots[:1]))
            self.assertIn("случайного", reason(shots + [helper]))
            self.assertIn("героев", reason([shots[0], other]))
            verdict["helpers_ok"] = False
            self.assertTrue(reason(shots))
            verdict["helpers_ok"] = True
            rows[1]["same_gaze"] = False
            self.assertIn("взгляда", reason(shots))
            rows[1]["same_look"] = False
            self.assertIn("сходство", reason(shots))

    def test_repeated_star_prompt_and_targeted_retry(self) -> None:
        import numpy as np

        a, b, helper = np.eye(3)
        self.people = [{"name": "Татьяна Васильева", "where": "wrong position"}]
        with mock.patch("engine.slides.faces.face_embeddings", return_value=[a, 0.6 * a + 0.8 * b, helper]), \
                mock.patch("engine.slides.faces.face_boxes", return_value=[(0, 0, 160, 90), (490, 0, 60, 90),
                                                                       (690, 0, 60, 90)]), \
                mock.patch.object(cv.cover_portraits, "classify", return_value=["star", "star", "extra"]), \
                mock.patch.object(cv.cover_portraits, "problem", side_effect=[
                    "осталось лицо случайного человека", "изменилось направление взгляда героя", ""]), \
                mock.patch.object(cv, "pick_best", return_value=(0, True, "ок")):
            cv.make_cover(self.cs, self.tmp, reference=png_bytes(800, 450, noise=False), language="ru")
        self.assertEqual(self.rounds, 2)
        self.assertIn("Татьяна Васильева", self.prompt)
        self.assertNotIn("wrong position", self.prompt)
        self.assertIn("BOTH photographs", self.prompt)
        self.assertIn("1: x=10%", self.prompt)
        self.assertEqual(len(self.refs), 3, "общий план и два портрета звезды без статиста")
        self.assertIn("LAYOUT GUIDE", self.prompt)
        self.assertIn("precise pupil direction", self.prompt)
        self.assertIn("different supporting actors", self.prompt)

    def test_pick_sees_only_the_most_alike(self) -> None:
        seen = []
        with mock.patch("engine.slides.faces.face_embeddings", return_value=[object()]), \
                mock.patch.object(cv, "analyze_full", lambda *a, **k: {"prompt": "P" * 60, "text": ["А"],
                                  "original_text": ["Б"], "people": [], "portraits": True}), \
                mock.patch.object(cv.cover_portraits, "classify", return_value=["star"]), \
                mock.patch.object(cv, "more_people", lambda llm, ref, path, people, **k: people), \
                mock.patch.object(cv.cover_portraits, "problem", return_value=""), \
                mock.patch.object(cv.cover_portraits, "most_alike", lambda ref, roles, v, photos=(): v[1:]), \
                mock.patch.object(cv, "pick_best", lambda llm, ref, v, *a, **k: seen.append((
                    [x.name for x in v], k["stars"])) or (0, True, "ок")):
            res = cv.make_cover(self.cs, self.tmp, reference=png_bytes(800, 450, noise=False), language="ru")
        self.assertNotIn("вариант1_1.png", seen[0][0])
        self.assertTrue(seen[0][1])
        self.assertTrue(res.path.is_file())

    def test_mixed_prompt_uses_original_positions(self) -> None:
        with mock.patch("engine.slides.faces.face_embeddings", return_value=[object(), object()]), \
                mock.patch.object(cv.cover_portraits, "classify", return_value=["extra", "star"]) as roles, \
                mock.patch.object(cv.cover_portraits, "problem", return_value=""), \
                mock.patch.object(cv, "pick_best", return_value=(0, True, "ок")):
            for _ in range(2):
                cv.make_cover(self.cs, self.tmp, reference=png_bytes(800, 450, noise=False), language="ru")
        self.assertIn("1. REPLACE", self.prompt)
        self.assertIn("2. SAME public figure", self.prompt)
        self.assertEqual(roles.call_count, 1)

    def test_story_retry_masks_head_and_checks_original(self) -> None:
        import numpy as np

        ref = png_bytes(320, 180)
        original = cv.to_jpeg(ref)
        with mock.patch("engine.slides.faces.face_embeddings", return_value=list(np.eye(1))), \
                mock.patch("engine.slides.faces.face_boxes", return_value=[(212, 30, 60, 75)]), \
                mock.patch.object(cv.cover_portraits, "problem", side_effect=["обложка целиком повторяет образец"] * 2
                                  + [""]) as check, \
                mock.patch.object(cv, "pick_best", return_value=(0, True, "ok")):
            cv.make_cover(self.cs, self.tmp, reference=ref, language="ru")
        self.assertEqual(self.rounds, 2)
        self.assertIn("Replace the entire head", self.prompt)
        with mock.patch("engine.slides.faces.face_boxes", return_value=[(212, 30, 60, 75)]):
            masked = cv.cover_portraits.generation_reference(original, ["extra"], replace_head=True)
        self.assertEqual(self.refs, [cv.data_uri(masked)])
        self.assertTrue(all(call.args[0] == original for call in check.call_args_list))

    def test_illustrated_poster_is_checked_as_a_whole(self) -> None:
        cp = cv.cover_portraits
        prompt = "VISUAL STYLE (match the reference exactly): digital illustration.\nScene: silhouettes."
        self.assertFalse(cp.illustrated("VISUAL STYLE (match): photo montage with illustration"))
        self.assertFalse(cp.illustrated("VISUAL STYLE (match): photo.\nScene: illustration"))
        with mock.patch.object(cv, "analyze_full", return_value=dict(prompt=prompt, portraits=True,
                               text=[], original_text=[], people=[{"name": "Политик"}])), \
                mock.patch.object(cp, "classify", side_effect=AssertionError("плакат")), \
                mock.patch.object(cv, "_ask_image", return_value={"drawn": True, "same_cast": True}), \
                mock.patch.object(cv, "pick_best", return_value=(0, True, "ok")):
            result = cv.make_cover(self.cs, self.tmp, reference=png_bytes(320, 180), language="ru")
        self.assertIn("original illustration", self.prompt)
        with mock.patch.object(cv, "_ask_image", return_value={"drawn": True, "same_cast": False}):
            self.assertTrue(cp.artwork_problem(None, png_bytes(320, 180), result.path))

    def test_face_role_conflict_stops_fix_but_network_failure_can_retry(self) -> None:
        from server import runners

        cover = {"folder": str(self.tmp), "source_url": "https://youtu.be/x"}
        with mock.patch.object(cv, "youtube_original", return_value=("title", b"ref", "")), \
                mock.patch.object(cv, "make_cover", side_effect=[cv.FaceRolesFailed("роли"), cv.CoverError("сеть")]):
            with self.assertRaisesRegex(ValueError, "роли"):
                runners._fix_cover(self.cs, cover, None, None)
            with self.assertRaisesRegex(cv.CoverError, "сеть"):
                runners._fix_cover(self.cs, cover, None, None)

    def test_story_similar_face_allowed_when_thumbnail_changes(self) -> None:
        import numpy as np

        faces = list(np.eye(2))
        ref = png_bytes(640, 360)
        variant = self.tmp / "другая.png"
        with Image.open(io.BytesIO(ref)) as image:
            image.paste("blue", (0, 0, 170, 140))
            image.save(variant)
        with mock.patch("engine.slides.faces.face_embeddings", return_value=faces), \
                mock.patch.object(cv, "_ask_image", side_effect=AssertionError("лишний запрос")):
            self.assertEqual(cv.cover_portraits.problem(ref, faces, variant, None, ["extra", "extra"]), "")

    def test_story_copy_rejected_despite_resizing_or_new_face_score(self) -> None:
        import numpy as np
        from PIL import ImageDraw

        image = Image.new("RGB", (640, 360), "grey")
        ImageDraw.Draw(image).ellipse((350, 50, 540, 230), fill="orange")
        ref = io.BytesIO()
        image.save(ref, "PNG")
        variant = self.tmp / "копия.jpg"
        image.resize((1280, 720)).save(variant, quality=82)
        a, b = np.eye(2)
        with mock.patch("engine.slides.faces.face_embeddings", return_value=[b]):
            why = cv.cover_portraits.problem(ref.getvalue(), [a], variant, None, ["extra"])
        self.assertIn("целиком повторяет", why)

    def test_story_similar_face_needs_no_redraw(self) -> None:
        import numpy as np

        with mock.patch("engine.slides.faces.face_embeddings", return_value=list(np.eye(1))), \
                mock.patch("engine.slides.faces.face_boxes", return_value=[(212, 30, 60, 75)]), \
                mock.patch.object(cv, "pick_best", return_value=(0, True, "ok")):
            cv.make_cover(self.cs, self.tmp, reference=png_bytes(320, 180), language="ru")
        self.assertEqual(self.rounds, 1)
        self.assertIn("For anonymous people only, change facial features, hairstyle, hair color and clothing", self.prompt)
        self.assertIn("Сходство лица само по себе не брак", cv._P({"pick": "Свой текст"}, "pick"))

    def test_faces_can_move_but_not_repeat(self) -> None:
        import numpy as np
        from engine.publish.cover_portraits import matches

        a, b, c = np.eye(3)
        self.assertTrue(matches([a, b, c], [c, a, b]))
        self.assertFalse(matches([a, b, c], [a, a, c]))
        self.assertFalse(matches([a, b], [a]))
        self.assertFalse(matches([a, b], [a, b * 0.41]))

    def test_copy_of_reference_text_is_rewritten(self) -> None:
        """10.12: «ПРИЖАЛИ К СТЕНКЕ / БУНТ НА ПЕРВОМ» перенесли с образца дословно."""
        original = ["СРОЧНО", "МЕНЬШОВА И ХАБЕНСКИЙ", "ПРИЖАЛИ К СТЕНКЕ", "БУНТ НА ПЕРВОМ"]
        self.assertEqual(cv.copied_lines(original, original), original[1:], "ярлык из одного слова не в счёт")
        asked = []

        def ask(llm, label, system, user):
            asked.append(user)
            return {"text": ["СРОЧНО", "ХАБЕНСКИЙ И МЕНЬШОВА", "ЗАГНАЛИ В УГОЛ", "МЯТЕЖ НА ПЕРВОМ"],
                    "names_only": ["ХАБЕНСКИЙ И МЕНЬШОВА"]} if len(asked) > 1 else \
                   {"text": ["СРОЧНО", "МЕНЬШОВА И ХАБЕНСКИЙ", "ПРИЖАЛИ К СТЕНКЕ", "МЯТЕЖ НА ПЕРВОМ"]}

        with mock.patch.object(cv, "_ask_text", ask):
            new = cv.fresh_text(("k", "u", "m"), list(original), original, "ru")
        self.assertEqual(new, ["СРОЧНО", "ХАБЕНСКИЙ И МЕНЬШОВА", "ЗАГНАЛИ В УГОЛ", "МЯТЕЖ НА ПЕРВОМ"])
        self.assertEqual(len(asked), 2, "первый ответ оставил строку образца — переспросили")
        self.assertIn("ПРИЖАЛИ К СТЕНКЕ", asked[1].split("Перепиши КАЖДУЮ")[1])
        with mock.patch.object(cv, "_ask_text", lambda *a: self.fail("не совпадает — не спрашиваем")):
            self.assertEqual(cv.fresh_text(("k",), ["ДОПРОС СЛИЛИ"], ["ДОПРОС УТЁК"], "ru"), ["ДОПРОС СЛИЛИ"])

    def test_softened_text_gets_sharp_again(self) -> None:
        """10.12.2026: «СДАЛА КИРКОРОВА / ВСКРЫЛАСЬ ПРАВДА» превратилось в «ГОЛОСА ЭПОХИ» — возвращаем градус."""
        original = ["СРОЧНО", "ВСКРЫЛАСЬ ПРАВДА", "СДАЛА КИРКОРОВА", "ПЛЕНКА СОСЕДОВА"]
        soft = ["СЕЙЧАС", "ГОЛОСА ЭПОХИ", "ПУГАЧЁВА И КИРКОРОВ", "АРХИВ СОСЕДОВА"]
        sharp = ["ЭКСТРЕННО", "ПРАВДА ВСПЛЫЛА", "ПОДСТАВИЛА КИРКОРОВА", "ЗАПИСЬ СОСЕДОВА"]
        asked = []

        def ask(llm, label, system, user):
            asked.append(label)
            if len(asked) == 1:  # сначала скопировала образец и вставила оговорку — не годится
                return {"weaker": True, "text": ["СРОЧНО", "ВСКРЫЛАСЬ ПРАВДА", "ЯКОБЫ СДАЛА", "ПЛЕНКА"]}
            if len(asked) == 2:
                return {"weaker": True, "why": "пропал конфликт", "text": sharp}
            self.assertIn("ПРАВДА ВСПЛЫЛА", user, "переписанное сверяется с образцом заново")
            return {"weaker": False}

        with mock.patch.object(cv, "_ask_text", ask):
            self.assertEqual(cv.strong_text(("k",), soft, original, "ru"), sharp)
        self.assertEqual(asked, ["cover_strength"] * 3)
        with mock.patch.object(cv, "_ask_text", lambda *a: {"weaker": False, "text": ["ДРУГОЕ"]}):
            self.assertEqual(cv.strong_text(("k",), sharp, original, "ru"), sharp, "не слабее — не трогаем")
        with mock.patch.object(cv, "_ask_text", lambda *a: self.fail("без образца не спрашиваем")):
            self.assertEqual(cv.strong_text(("k",), soft, [], "ru"), soft)
        with mock.patch.object(cv, "_ask_text", side_effect=RuntimeError("down")):
            self.assertEqual(cv.strong_text(("k",), soft, original, "ru"), soft, "сбой — надпись как была")

    def test_main_hook_is_not_lost(self) -> None:
        """26.12.2026: «ЗА ЭТО ЕЁ НЕНАВИДЕЛА ВСЯ МОСКВА!» стало «АКТРИСА ТАИЛА ПОЗОРНУЮ ПРАВДУ»: сверка нашла
        надпись слабой, но свой же слабый вариант приняла без проверки. И правка речи не может снова ослабить."""
        original = ["ЗА ЭТО ЕЁ", "НЕНАВИДЕЛА", "ВСЯ МОСКВА!", "КАКУЮ ПОСТЫДНУЮ", "ПРАВДУ АКТРИСА", "СКРЫВАЛА 20 ЛЕТ?"]
        weak = ["АКТРИСА ТАИЛА", "ПОЗОРНУЮ ПРАВДУ ДВА ДЕСЯТИЛЕТИЯ"]
        strong = ["ВСЯ СТОЛИЦА", "ЕЁ ПРЕЗИРАЛА!", "КАКОЙ ПОЗОР", "ЗВЕЗДА ПРЯТАЛА", "ДВА ДЕСЯТИЛЕТИЯ?"]
        answers = [weak, strong]

        def ask(llm, label, system, user):
            self.assertIn("КРЮЧОК", system)
            return {"weaker": False} if "ПРЕЗИРАЛА" in user else {"weaker": True, "text": answers.pop(0)}

        with mock.patch.object(cv, "_ask_text", ask):
            self.assertEqual(cv.strong_text(("k",), ["ПРАВДА АКТРИСЫ"], original, "ru"), strong)
        natural = [weak, strong]  # редактор речи сначала ослабил надпись
        with mock.patch.object(cv, "strong_text", lambda llm, t, o, lang, wish="": strong), \
             mock.patch.object(cv, "natural_text", lambda llm, t, o, lang, wish="": natural.pop(0)):
            self.assertEqual(cv.polish_text(("k",), weak, original, "ru"), strong)
        self.assertFalse(natural)

    def test_final_edit_keeps_provocation(self) -> None:
        original, strong, soft = ["ОХУЕВШИЕ"], ["ПРИПИЗДНУТЫЕ"], ["НАГЛЫЕ"]
        with mock.patch.object(cv, "strong_text", return_value=strong), \
                mock.patch.object(cv, "natural_text", return_value=soft):
            self.assertEqual(cv.polish_text(("k",), soft, original, "ru"), strong)
        for role in ("analyze", "translate", "pick", "edit_text"):
            self.assertIn(cv.PROFANITY_RU, cv._P({role: "Свой текст"}, role))

    def test_unnatural_text_is_rewritten_and_read_again(self) -> None:
        """22.12.2026: «ОНА ГОДАМИ МОЛЧАЛА / ЭТО СКРЫВАЛА ГОДАМИ! / ПОЗОРНЫЙ СЕКРЕТ / СЕКРЕТ ПЕРВОЙ ЗВЕЗДЫ» —
        не по-русски. Исправленное читается заново, повтор слова не проходит, даже если нейросеть его одобрила."""
        original = ["ОНА МОЛЧАЛА", "ОБ ЭТОМ ГОДАМИ!", "СТЫДНАЯ ТАЙНА", "ГЛАВНОЙ ЗВЕЗДЫ", "СССР"]
        bad = ["ОНА ГОДАМИ МОЛЧАЛА", "ЭТО СКРЫВАЛА ГОДАМИ!", "ПОЗОРНЫЙ СЕКРЕТ", "СЕКРЕТ ПЕРВОЙ ЗВЕЗДЫ", "СССР"]
        good = ["ОНА ГОДАМИ", "СКРЫВАЛА ЭТО!", "ПОЗОРНЫЙ СЕКРЕТ", "ПЕРВОЙ ЗВЕЗДЫ", "СССР"]
        self.assertEqual(sorted(cv.repeated_words(bad, original)), ["ГОДАМИ", "СЕКРЕТ"])
        self.assertEqual(cv.repeated_words(good, original), [], "перенос фразы по строкам — не ошибка")
        self.assertEqual(cv.repeated_words(["ALL THE LIES", "MORE LIES"], ["LIES AND LIES"]), [], "приём образца")
        asked, ok = [], {"phrases": [{"phrase": "…", "ok": True}]}
        answers = [{**ok, "text": bad},  # одобрила повтор — всё равно переписать
                   {**ok, "text": original},  # дословная копия образца
                   {"phrases": [{"phrase": "…", "ok": False, "why": "повтор"}], "text": good},
                   {**ok, "text": good}]

        def ask(llm, label, system, user):
            asked.append(user)
            return answers[len(asked) - 1]

        with mock.patch.object(cv, "_ask_text", ask):
            self.assertEqual(cv.natural_text(("k",), bad, original, "ru"), good)
        self.assertIn("ГОДАМИ", asked[0])
        self.assertIn("дословно", asked[2])
        self.assertEqual(len(asked), 4, "исправленную надпись прочли заново")
        with mock.patch.object(cv, "_ask_text", lambda *a: {**ok, "text": ["ДРУГОЕ"] * 5}):
            self.assertEqual(cv.natural_text(("k",), good, original, "ru"), good, "звучит хорошо — не трогаем")
        with mock.patch.object(cv, "_ask_text", side_effect=RuntimeError("down")):
            self.assertEqual(cv.natural_text(("k",), good, original, "ru"), good, "сбой — надпись как была")

    def test_natural_check_works_for_translation(self) -> None:
        """Перевод надписи на другой язык читает носитель этого языка."""
        systems = []

        def ask(llm, label, system, user):
            systems.append((label, system))
            return {"text": ["SHE HID IT", "FOR YEARS"], "phrases": [{"phrase": "SHE HID IT FOR YEARS", "ok": True}]}

        with mock.patch.object(cv, "_ask_text", ask):
            self.assertEqual(cv.translate_text(("k",), ["ОНА СКРЫВАЛА ЭТО", "ГОДАМИ"], "en"), ["SHE HID IT", "FOR YEARS"])
        self.assertEqual(systems[-1][0], "cover_natural")
        self.assertIn("английский", systems[-1][1])

    def test_apply_text_swaps_lines_once(self) -> None:
        """Слова переехали между строками: вставленная строка не заменяется второй раз."""
        self.assertEqual(cv._apply_text('"СЕКРЕТ ЗВЕЗДЫ" / "СССР"', ["СЕКРЕТ ЗВЕЗДЫ", "СССР"], ["СЕКРЕТ СССР", "ЗВЕЗДЫ"]),
                         '"СЕКРЕТ СССР" / "ЗВЕЗДЫ"')

    def test_background_changes_go_to_generator(self) -> None:
        """10.12: фон «Бунта на Первом» (оператор, студия) скопирован один в один — генератору список конкретных
        отличий фона; нейросеть не назвала их — общие."""
        self.assertEqual(len(cv._background([])), 4)
        self.assertEqual(cv._background(["a", "b", "c"]), ["a", "b", "c"])
        with mock.patch.object(cv, "analyze_full", lambda *a, **k: {
                "prompt": "P" * 100, "text": ["Т"], "original_text": ["О"], "people": [],
                "background": ["purple studio light instead of blue", "two camera operators instead of one",
                               "operator in a burgundy shirt"]}), \
                mock.patch.object(cv, "pick_best", lambda *a, **k: (0, True, "ок")):
            cv.make_cover(self.cs, self.tmp, reference=png_bytes(800, 450, noise=False), language="ru")
        self.assertIn("BACKGROUND CHANGES — MANDATORY", self.prompt)
        self.assertIn("- two camera operators instead of one", self.prompt)

    def test_unnamed_big_faces_are_asked_about(self) -> None:
        """10.12: на образце три лица, названы двое — Эрнста заменили случайным мужчиной. Переспрашиваем."""
        people = [{"name": "Константин Хабенский", "where": "left"}, {"name": "Юлия Меньшова", "where": "center"}]
        ask = mock.Mock(return_value={"people": [{"name": "Константин Эрнст", "where": "right"},
                                                 {"name": "Юлия Меньшова", "where": "center"}]})
        with mock.patch("engine.slides.faces.face_boxes", lambda p: [(0, 0, 9, 9)] * 3), \
                mock.patch.object(cv, "_ask_image", ask):
            got = cv.more_people(("k",), b"x", self.tmp / "r.jpg", people, title="Бунт")
        self.assertEqual([p["name"] for p in got], ["Константин Хабенский", "Юлия Меньшова", "Константин Эрнст"])
        with mock.patch("engine.slides.faces.face_boxes", lambda p: [(0, 0, 9, 9)] * 2), \
                mock.patch.object(cv, "_ask_image", lambda *a: self.fail("все названы — не спрашиваем")):
            self.assertEqual(cv.more_people(("k",), b"x", self.tmp / "r.jpg", people), people)

    def test_wrong_name_is_caught_by_face(self) -> None:
        """10.12: Юлию Меньшову назвали «Валерий Меньшов» — его фото не похоже ни на одно лицо образца."""
        import numpy as np

        a, b, c = np.eye(3, dtype=np.float32)
        (self.tmp / "образец.jpg").write_bytes(b"x")
        shots = {"khab.jpg": [a], "valera.jpg": [c], "yulia.jpg": [b]}
        for n in shots:
            (self.tmp / n).write_bytes(b"x")
        emb = lambda p: [a, b] if p.name == "образец.jpg" else shots[p.name]
        people = [{"name": "Константин Хабенский", "where": "left"}, {"name": "Валерий Меньшов", "where": "center"}]
        photos = {"Константин Хабенский": self.tmp / "khab.jpg", "Валерий Меньшов": self.tmp / "valera.jpg"}
        from engine.publish import cover_people

        with mock.patch("engine.slides.faces.face_embeddings", emb), \
                mock.patch.object(cv, "_ask_image", lambda *x: {"people": [{"name": "Юлия Меньшова", "where": "center"}]}), \
                mock.patch.object(cover_people, "find_photos", lambda names, *x, **k: {"Юлия Меньшова": self.tmp / "yulia.jpg"}):
            got, ph = cv.verify_people(("k",), b"x", self.tmp, people, photos)
        self.assertEqual([p["name"] for p in got], ["Константин Хабенский", "Юлия Меньшова"])
        self.assertIsNone(ph["Валерий Меньшов"])
        self.assertEqual(ph["Юлия Меньшова"].name, "yulia.jpg")

    def test_no_people_no_extra_refs(self) -> None:
        with mock.patch.object(cv, "pick_best", lambda *a, **k: (0, True, "ок")):
            cv.make_cover(self.cs, self.tmp, reference=png_bytes(800, 450, noise=False), language="ru")
        self.assertEqual(len(self.refs), 1)
        self.assertNotIn("Take each face", self.prompt)

    def test_text_concept_is_not_reused_for_a_real_reference(self) -> None:
        """22.11: ночью образец не скачался — придумали по тексту; доделка с настоящим образцом взяла старое описание."""
        with mock.patch.object(cv, "pick_best", lambda *a, **k: (0, True, "ок")):
            cv.make_cover(self.cs, self.tmp, reference=None, language="ru", story="текст")
            self.assertTrue(self.prompt.startswith("C"), "без образца — по тексту")
            cv.make_cover(self.cs, self.tmp, reference=png_bytes(800, 450, noise=False), language="ru")
        self.assertTrue(self.prompt.startswith("P"), "образец появился — разбираем его, а не берём описание по тексту")

    def test_unsafe_variant_is_never_chosen(self) -> None:
        seen = []
        with mock.patch.object(cv, "_ask_image", lambda llm, label, *a: {"banned": [1], "reason": "выглядит юно"}
                               if label == "cover_safety" else {}), \
                mock.patch.object(cv, "pick_best", lambda llm, ref, variants, *a, **k: seen.extend(variants)
                                  or (0, True, "ок")):
            res = cv.make_cover(self.cs, self.tmp, reference=png_bytes(800, 450, noise=False), language="ru")
        self.assertEqual([p.name for p in seen], ["вариант1_2.png"])
        self.assertTrue(any("недопустимые" in n for n in res.notes), res.notes)

    def test_age_concern_targets_one_person_in_retry(self) -> None:
        checks = [{"banned": [1, 2], "age_face": [85, 76]}, {"banned": []}]
        with mock.patch.object(cv, "_ask_image", side_effect=checks), \
                mock.patch.object(cv, "calm_prompt", return_value="performers"), \
                mock.patch.object(cv, "pick_best", return_value=(0, True, "ок")):
            cv.make_cover(self.cs, self.tmp, reference=png_bytes(800, 450, noise=False), language="ru")
        self.assertIn("x=85%, y=76%", self.prompt)
        self.assertIn("Keep the wardrobe of all other adults", self.prompt)
        self.assertNotIn("no swimwear", self.prompt)

    def test_all_unsafe_means_no_cover(self) -> None:
        with mock.patch.object(cv, "_ask_image", lambda llm, label, *a: {"banned": [1, 2]}), \
                mock.patch.object(cv, "calm_prompt", lambda llm, prompt: "calm " + prompt):
            with self.assertRaises(cv.UnsafeOnly):
                cv.make_cover(self.cs, self.tmp, reference=png_bytes(800, 450, noise=False), language="ru")
        self.assertEqual(self.rounds, 2, "2 варианта + один спокойный — и всё")
        self.assertFalse((self.tmp / "обложка.jpg").exists())

    def test_unsafe_only_is_not_auto_retried(self) -> None:
        """Все картинки (оплаченные) забракованы — задача доделки не повторяется сама: ValueError."""
        from server import runners

        folder = self.tmp / "ролик"
        folder.mkdir()
        with mock.patch.object(cv, "youtube_original", lambda url: ("Т", b"img", "ru")), \
                mock.patch.object(cv, "make_cover", side_effect=cv.UnsafeOnly("все забракованы", tries=3, reason="x")):
            with self.assertRaisesRegex(ValueError, "сам не повторяю"):
                runners._fix_cover(self.cs, {"folder": str(folder), "source_url": "https://youtu.be/x"}, None,
                                   lambda p, m: None)

    def test_large_collage_keeps_both_rows(self) -> None:
        cp = cv.cover_portraits
        boxes = [(x, y, 65, 65) for y in (50, 300) for x in range(10, 800, 140)]
        with mock.patch.object(cp.faces, "face_boxes", return_value=boxes):
            refs = cp.scene_references(png_bytes(800, 450, noise=False), ["star"] * 12, cv.MAX_REFS)
        self.assertEqual(len(refs), 3)
        self.assertEqual(Image.open(io.BytesIO(refs[1])).width, 800)

    def test_second_channel_reuses_only_verified_file(self) -> None:
        from server import runners

        work = self.tmp / sm.COVER_DIR
        work.mkdir()
        image = work / "обложка.jpg"
        image.write_bytes(b"first")
        cover = dict(folder=str(self.tmp), source_url="https://youtu.be/x")
        with mock.patch.object(cv, "youtube_original", return_value=("t", b"sample", "ru")), \
                mock.patch.object(cv, "make_cover", return_value=mock.Mock(path=image, acceptable=True)) as make:
            for _ in range(2):
                self.assertEqual(runners._fix_cover(self.cs, cover, None, None), image)
            self.assertEqual(make.call_count, 1)
            image.write_bytes(b"replacement")
            runners._fix_cover(self.cs, cover, None, None)
            runners._fix_cover(self.cs, dict(cover, language="en"), None, None)
            self.assertEqual(make.call_count, 3)

    def test_failed_second_round_keeps_first_variants(self) -> None:
        """Первый круг забракован редактором, второй генератор отклонил целиком — берём из первого."""
        first = cv.generate

        def gen(cs, prompt, refs, work, tag, count, **kw):
            if cs.variants == cv.REDO_VARIANTS:  # повторный заход после «слабее образца»
                raise cv.NothingMade("все отклонены", tries=4, reason="content filter")
            return first(cs, prompt, refs, work, tag, count, **kw)

        with mock.patch.object(cv, "generate", gen), \
                mock.patch.object(cv, "pick_best", lambda *a, **k: (0, False, "слабее образца")):
            res = cv.make_cover(self.cs, self.tmp, reference=png_bytes(800, 450, noise=False), language="ru")
        self.assertTrue(res.path.is_file())
        self.assertTrue(any("не получился" in n for n in res.notes), res.notes)

    def test_rejected_best_means_fresh_analysis(self) -> None:
        answers = iter([(0, False, "героини слабее образца")] * 2 + [(1, True, "как образец")])
        seen = []
        real = cv.analyze_full

        def analyze(llm, ref, lang, **k):
            seen.append(k.get("context", ""))
            return real(llm, ref, lang, **k)

        with mock.patch.object(cv, "pick_best", lambda *a, **k: next(answers)), \
             mock.patch.object(cv, "analyze_full", analyze):
            res = cv.make_cover(self.cs, self.tmp, reference=png_bytes(800, 450, noise=False), language="ru")
        self.assertTrue(res.acceptable)
        self.assertEqual(len(seen), 2, "образец разобран заново")
        self.assertIn("ЗАБРАКОВАНА", seen[1])
        self.assertIn("героини слабее образца", seen[1])

    def test_weak_cover_gets_one_extra_variant_only(self) -> None:
        """Слабее образца: второго круга нет — один повторный разбор и ОДИН вариант; всего ≤ 3 платных картинок."""
        answers = iter([(0, False, "кривой текст"), (0, False, "всё ещё слабее"), (1, True, "новый лучше")])
        with mock.patch.object(cv, "pick_best", lambda *a, **k: next(answers)):
            res = cv.make_cover(self.cs, self.tmp, reference=png_bytes(800, 450, noise=False), language="ru")
        self.assertEqual(self.rounds, 2, "первый заход + один повтор")
        self.assertEqual(len(res.variants), 3, "2 + 1")
        self.assertTrue(res.acceptable)
        self.assertTrue(res.path.is_file())

    def test_settings_cannot_raise_variants(self) -> None:
        self.assertEqual(cv.CoverSettings(api_key="k", variants=6).variants, 3)
        from server.runners import _cover_settings

        cs = _cover_settings({"royaltechno_api_key": "k", "llm_api_key": "k", "cover_model": "nano-banana-pro-2k", "cover_variants": 6})
        self.assertEqual((cs.model, cs.variants), ("nano-banana-2", 3))

    def test_never_good_takes_best_with_note(self) -> None:
        with mock.patch.object(cv, "pick_best", lambda *a, **k: (0, False, "так себе")):
            res = cv.make_cover(self.cs, self.tmp, reference=None, language="en", story="story")
        self.assertEqual(self.rounds, cv.MAX_ROUNDS)
        self.assertTrue(any("идеального" in n for n in res.notes))
        self.assertEqual(self.refs, [], "без образца — без референса")

    def test_resume_keeps_prompt(self) -> None:
        with mock.patch.object(cv, "pick_best", lambda *a, **k: (0, True, "")):
            cv.make_cover(self.cs, self.tmp, reference=None, language="en", story="s")
        with mock.patch.object(cv, "concept", side_effect=AssertionError("второй раз не спрашиваем")), \
             mock.patch.object(cv, "pick_best", lambda *a, **k: (0, True, "")):
            cv.make_cover(self.cs, self.tmp, reference=None, language="en", story="s")


class PortraitRolesTest(unittest.TestCase):
    def test_grid_extra_detection_requires_confirmation_in_every_panel(self) -> None:
        import numpy as np

        cp = cv.cover_portraits
        original = list(np.eye(5)[:4])
        current = list(np.eye(5) * 0.8)
        row = dict(same_look=True, same_gaze=True, new_shot=True)
        frames = [dict(before=1, after=1, same_cast=True) for _ in range(5)]
        with mock.patch.object(cp.faces, "face_embeddings", return_value=current), \
                mock.patch.object(cv, "contact_sheet", return_value=(b"sheet", "лист")), \
                mock.patch.object(cv, "_ask_image", return_value=dict(portraits=[row] * 4, panels=frames)):
            args = (b"", original, Path("grid.jpg"), ())
            self.assertTrue(cp.problem(*args))
            self.assertFalse(cp.problem(*args, grid=True))
            frames[2]["same_cast"] = False
            self.assertTrue(cp.problem(*args, grid=True))
            frames[2].update(same_cast=True, before=0)
            self.assertTrue(cp.problem(*args, grid=True))

    def test_missing_profile_checked_at_higher_resolution(self) -> None:
        cp = cv.cover_portraits
        with mock.patch.object(cp.faces, "face_embeddings", side_effect=[list("abc"), list("abcd")]) as find:
            self.assertEqual(cp._variant_faces(Path("grid.jpg"), 4, 4), list("abcd"))
            self.assertEqual(find.call_args.kwargs["max_side"], 1920)
        self.assertFalse(cp._rows([(i * 50, i * 4, 50, 50) for i in range(4)]))

    def test_profile_threshold_is_local_even_on_error(self) -> None:
        from engine.slides import faces

        detector = mock.Mock()
        detector.getScoreThreshold.return_value = 0.8
        detector.detect.side_effect = RuntimeError("сбой")
        with self.assertRaises(RuntimeError):
            faces._detect(detector, None, profiles=True)
        self.assertEqual(detector.setScoreThreshold.call_args_list, [mock.call(0.75), mock.call(0.8)])
        detector.reset_mock()
        detector.detect.side_effect = None
        detector.detect.return_value = (True, [])
        self.assertEqual(faces._detect(detector, None, profiles=False), [])
        detector.setScoreThreshold.assert_not_called()

    def test_generator_only_hides_extras_even_when_boxes_overlap(self) -> None:
        from PIL import ImageStat

        ref = png_bytes(180, 90)
        prepare = cv.cover_portraits.generation_reference
        with mock.patch("engine.slides.faces.face_boxes", return_value=[(70, 0, 110, 90), (0, 0, 100, 90)]):
            self.assertEqual(prepare(ref, ["star", "star"]), ref)
            masked = prepare(ref, ["extra", "extra"])
            self.assertNotEqual(masked, ref)
            self.assertNotEqual(prepare(ref, ["extra", "extra"], replace_head=True), masked)
            self.assertEqual(prepare(ref, ["star", "star", "extra"]), ref)
            image = Image.open(io.BytesIO(prepare(ref, ["star", "extra"]))).convert("L")
            self.assertGreater(ImageStat.Stat(image.crop((75, 5, 95, 85))).stddev[0], 25)
            self.assertLess(ImageStat.Stat(image.crop((115, 5, 170, 85))).stddev[0], 10)

    def test_no_downgrade_of_known_people(self) -> None:
        self.assertFalse(cv.cover_portraits.valid_roles(["star", "extra"], 2, 2))
        self.assertTrue(cv.cover_portraits.valid_roles(["star", "extra"], 2, 1))

    def test_unknown_does_not_mean_anonymous(self) -> None:
        with mock.patch.object(cv, "_ask_image", return_value={"roles": ["star", "unknown"]}) as ask:
            with self.assertRaises(cv.FaceRolesFailed):
                cv.cover_portraits.classify(None, b"ref", 2, "", True)
            self.assertEqual(ask.call_count, 2)

    def test_conflicting_answer_needs_confirmation(self) -> None:
        with mock.patch.object(cv, "_ask_image", side_effect=[{"roles": ["extra"]}, {"roles": ["star"]}]):
            self.assertEqual(cv.cover_portraits.classify(None, b"ref", 1, "", True), ["star"])


class ReferenceLimitTest(unittest.TestCase):
    """RoyalTechno принимает не больше 10 картинок-образцов: образец + 10 людей = 11 → ошибка 400 (06.12.2026)."""

    def test_sample_plus_ten_people_fit_in_ten_images(self) -> None:
        people = [{"name": f"Человек {k}", "where": f"{k}"} for k in range(10)]
        photos = {p["name"]: Path(f"/tmp/p{k}.jpg") for k, p in enumerate(people)}
        text, files = cv.people_block(people, photos, with_ref=True)
        self.assertEqual(len(files) + 1, cv.MAX_REFS)
        self.assertIn("Человек 9", text)  # без фото, но в списке: «тот же человек с образца»
        self.assertNotIn("attached image 11", text)
        text, files = cv.people_block(people, photos, with_ref=False)
        self.assertEqual(len(files), cv.MAX_REFS)


class CoverHelpersTest(unittest.TestCase):
    def test_youtube_size_limit(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        src = tmp / "big.png"
        src.write_bytes(png_bytes(2752, 1536))
        out = cv.save_for_youtube(src, tmp / "o.jpg")
        self.assertLessEqual(out.stat().st_size, cv.YT_MAX_BYTES)
        self.assertEqual(Image.open(out).size, (1920, 1080))

    def test_less_alike_variants_are_dropped(self) -> None:
        """Сходство считается числом: 0.63 против 0.88 — менее похожий вариант в выбор не идёт, близкие остаются."""
        import numpy as np
        from engine.publish import cover_portraits as cp

        a, b, c = np.eye(3)
        near = lambda v, k: k * v + (1 - k * k) ** 0.5 * c
        found = {"1": [near(a, 0.63)], "2": [near(a, 0.88)], "3": [near(a, 0.80)],
                 "фото": [near(b, 0.9)], "косы": [near(b, 0.9)], "двое": [near(a, 0.9), near(b, 0.5)],
                 "двое+": [near(a, 0.8), near(b, 0.8)]}
        with mock.patch("engine.slides.faces.face_embeddings", lambda p, **k: found[Path(p).name]):
            names = lambda *a_, **k: [v.name for v in cp.most_alike(*a_, **k)]
            p = lambda *n: [Path(x) for x in n]
            self.assertEqual(names([a], ["star"], p("1", "2", "3")), ["2", "3"])
            self.assertEqual(names([a, b], ["star", "star"], p("двое", "двое+")), ["двое+"], "судим по худшему герою")
            self.assertEqual(names([a, b], ["star", "extra"], p("двое", "двое+")), ["двое", "двое+"])
            self.assertEqual(names([near(b, 0.5)], ["star"], p("косы", "2"), p("фото")), ["косы"], "похож на фото")
            self.assertEqual(names([a], ["star"], p("1")), ["1"], "один вариант — не трогаем")

    def test_star_likeness_goes_before_difference(self) -> None:
        """26.12.2026: из двух обложек Кустинской выбрана менее похожая — перевесило «больше отличий от образца»."""
        files = []
        for i in range(3):
            files.append(Path(tempfile.mkdtemp()) / f"{i}.png")
            files[-1].write_bytes(png_bytes(320, 180, noise=False))
        asked = []

        def ask(llm, label, system, user, image):
            asked.append(system)
            return {"best": 3, "acceptable": True, "reason": "ok"}

        with mock.patch.object(cv, "_ask_image", ask):
            best = cv.pick_best(("k",), files[0].read_bytes(), files, ["A"], "ru", stars=True, photos=[files[0]])
            cv.pick_best(("k",), None, files, ["A"], "ru")
        self.assertEqual(best[0], 2)
        self.assertLess(asked[0].index("1. Узнаваемость"), asked[0].index("2. Кликбейтность"))
        self.assertIn("НАСТОЯЩЕЕ ФОТО", asked[0])
        self.assertNotIn("1. Узнаваемость", asked[1], "обычные сюжеты выбираются как раньше")

    def test_pick_best_parses_number(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        files = []
        for n in range(3):
            p = tmp / f"v{n}.png"
            p.write_bytes(png_bytes(320, 180, noise=False))
            files.append(p)
        with mock.patch.object(cv, "_ask_image", lambda *a, **k: {"best": 3, "acceptable": True, "reason": "ok"}):
            self.assertEqual(cv.pick_best(("k", "u", "m"), None, files, ["A"], "ru"), (2, True, "ok"))
        with mock.patch.object(cv, "_ask_image", lambda *a, **k: {"best": 9}):
            self.assertEqual(cv.pick_best(("k", "u", "m"), None, files, [], "ru")[0], 0, "мусорный номер — первый")
        with mock.patch.object(cv, "_ask_image", side_effect=RuntimeError("down")):
            self.assertEqual(cv.pick_best(("k", "u", "m"), b"", files, [], "ru")[0], 0)

    def test_json_in_chatter(self) -> None:
        self.assertEqual(cv._json('Вот: {"title": "X"} — готово'), {"title": "X"})
        with self.assertRaises(cv.CoverError):
            cv._json("нет json")

    def test_no_llm_key(self) -> None:
        with self.assertRaises(cv.CoverError):
            cv._client(None)


class DescriptionCtaCacheTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = mock.patch.dict("os.environ", {"STORY_VIDEO_PUBLISH_DIR": str(self.root / "shared")})
        env.start()
        self.addCleanup(env.stop)
        self.llm = ("k", "u", "m")
        self.cta = "🔔 ПОДПИШИСЬ НА КАНАЛ!"

    def test_same_cta_and_language_reuse_translation_across_folders(self) -> None:
        en = "🔔 SUBSCRIBE TO THE CHANNEL!"
        es = "🔔 SUSCRÍBETE AL CANAL!"
        with mock.patch.object(cv, "_ask_text", side_effect=[{"text": en}, {"text": es}, {"text": "JOIN US!"}]) as remote:
            self.assertEqual(sm.localize_cta(self.cta, "en", self.llm, self.root / "a" / "cta.json"), en)
            self.assertEqual(sm.localize_cta(self.cta, "en-US", self.llm, self.root / "b" / "cta.json"), en)
            self.assertEqual(sm.localize_cta(self.cta, "es", self.llm, self.root / "c" / "cta.json"), es)
            self.assertEqual(sm.localize_cta(self.cta + " 💡", "en", self.llm, self.root / "d" / "cta.json"), "JOIN US!")
        self.assertEqual(remote.call_count, 3)

    def test_preserves_existing_translation_and_retries_empty_answer(self) -> None:
        cache = self.root / "cta.json"
        cache.write_text(json.dumps({f"en:{self.cta}": "An existing translation"}), encoding="utf-8")
        other = self.root / "other" / "cta.json"
        en = "🔔 SUBSCRIBE TO THE CHANNEL!"
        with mock.patch.object(cv, "_ask_text", side_effect=[{"text": ""}, {"text": en}]) as remote:
            self.assertEqual(sm.localize_cta(self.cta, "en", self.llm, cache), "An existing translation")
            self.assertEqual(sm.localize_cta(self.cta, "en", self.llm, other), self.cta)
            self.assertEqual(sm.localize_cta(self.cta, "en", self.llm, other), en)
        self.assertEqual(remote.call_count, 2)


class SlidesMaterialsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = Path(tempfile.mkdtemp())
        (self.folder / "главы.txt").write_text("ГЛАВЫ:\n0:00 Начало", encoding="utf-8")
        (self.folder / "99 процентов главы.txt").write_text("ГЛАВЫ:\n0:00 Начало 99", encoding="utf-8")
        self.files = [(str(self.folder / "ролик.mp4"), 100), (str(self.folder / "99 процентов ролик.mp4"), 99)]
        self.cs = cv.CoverSettings(api_key="k", llm=("k", "u", "m"))
        cover_path = self.folder / "обложки" / "обложка.jpg"

        def make(cs, work, *, reference, language, story, **kw):
            self.reference, self.language = reference, language
            work.mkdir(parents=True, exist_ok=True)
            cover_path.write_bytes(b"x")
            return cv.CoverResult(path=cover_path, variants=[cover_path] * 3, prompt="p", text=["T"], model=cs.model)

        for p in (mock.patch.object(cv, "make_cover", make),
                  mock.patch.object(cv, "rewrite_title", lambda llm, t, lang, **k: f"Новое: {t}"),
                  mock.patch.object(cv, "title_from_story", lambda llm, s, lang, **k: "Из текста"),
                  mock.patch.object(sm, "localize_cta", lambda cta, lang, llm, cache: cta)):
            p.start()
            self.addCleanup(p.stop)

    def test_from_original(self) -> None:
        with mock.patch.object(cv, "youtube_original", lambda url: ("Вьетнам 18+", b"img", "ru")):
            mat = sm.prepare(folder=self.folder, files=self.files, source_url="https://youtu.be/x", language="fr",
                             story="текст", cover=self.cs, desc_cta="🔔 ПОДПИШИСЬ")
        self.assertEqual(mat["title"], "Новое: Вьетнам 18+")
        self.assertEqual(self.reference, b"img")
        self.assertEqual(self.language, "fr", "надписи — на языке ролика")
        d100 = mat["descriptions"][self.files[0][0]]
        d99 = mat["descriptions"][self.files[1][0]]
        self.assertTrue(d100.startswith("🔔 ПОДПИШИСЬ\n\nГЛАВЫ:"), "сначала призыв, потом главы")
        self.assertIn("Начало 99", d99, "у копии — свои тайм-коды")
        self.assertEqual(mat["description"], d100)

    def test_without_original(self) -> None:
        mat = sm.prepare(folder=self.folder, files=self.files[:1], source_url="", language="", story="Привет мир " * 50,
                         cover=self.cs, desc_cta="CTA")
        self.assertEqual(mat["title"], "Из текста")
        self.assertFalse(hasattr(self, "reference"), "нет донора — обложку по тексту НЕ придумываем (режима нет)")
        self.assertEqual(mat["thumbnail"], "")
        self.assertTrue(any("нет ролика-донора" in x for x in mat["lines"]))

    def test_cover_failure_offline_waits_instead_of_publishing_without_cover(self) -> None:
        from engine.core import netguard

        boom = mock.patch.object(cv, "make_cover", side_effect=RuntimeError("готовая картинка не скачалась"))
        orig = mock.patch.object(cv, "youtube_original", lambda url, with_image=True: ("Ориг", b"img", "ru"))
        with boom, orig, mock.patch.object(netguard, "check_now", return_value=False):
            with self.assertRaises(RuntimeError) as err:
                sm.prepare(folder=self.folder, files=self.files[:1], source_url="https://youtu.be/x", language="ru",
                           story="s", cover=self.cs, desc_cta="CTA")
        self.assertIn("нет связи", str(err.exception), "очередь распознает обрыв и подождёт связь")
        with boom, orig, mock.patch.object(netguard, "check_now", return_value=True):
            mat = sm.prepare(folder=self.folder, files=self.files[:1], source_url="https://youtu.be/x", language="ru",
                             story="s", cover=self.cs, desc_cta="CTA")
        self.assertEqual(mat["thumbnail"], "", "связь есть, а генератор упал — как раньше: без обложки, с пометкой")

    def test_donor_cover_missing_means_no_invented_cover(self) -> None:
        from engine.core import netguard

        made = []
        with mock.patch.object(cv, "youtube_original", lambda url, with_image=True: ("Ориг", None, "ru")), \
             mock.patch.object(sm.time, "sleep", lambda s: None), \
             mock.patch.object(netguard, "check_now", return_value=True), \
             mock.patch.object(cv, "make_cover", side_effect=lambda *a, **k: made.append(1)):
            mat = sm.prepare(folder=self.folder, files=self.files[:1], source_url="https://youtu.be/x", language="ru",
                             story="s", cover=self.cs, desc_cta="CTA")
        self.assertEqual(made, [], "по тексту обложку не придумываем — только перерисовка донора")
        self.assertEqual(mat["thumbnail"], "")
        self.assertTrue(any(x.startswith(sm.COVER_FAILED) and "доделка" not in x and "Доделать ролик" in x
                            for x in mat["lines"]))

    def test_original_unavailable_falls_back(self) -> None:
        with mock.patch.object(cv, "youtube_original", side_effect=RuntimeError("bot check")):
            mat = sm.prepare(folder=self.folder, files=self.files[:1], source_url="https://youtu.be/x", language="ru",
                             story="s", cover=self.cs, desc_cta="CTA")
        self.assertEqual(mat["title"], "Из текста")
        self.assertTrue(any("не открылся" in x for x in mat["lines"]))

    def test_cover_off_keeps_title_and_description(self) -> None:
        calls = []
        with mock.patch.object(cv, "youtube_original", lambda url, with_image=True: calls.append(with_image) or ("Ориг", None, "ru")), \
             mock.patch.object(cv, "make_cover", side_effect=AssertionError("обложка выключена")):
            mat = sm.prepare(folder=self.folder, files=self.files, source_url="https://youtu.be/x", language="ru",
                             story="s", cover=self.cs, desc_cta="CTA", make_cover=False)
        self.assertEqual(calls, [False], "картинку оригинала не качаем")
        self.assertEqual(mat["thumbnail"], "")
        self.assertEqual(mat["title"], "Новое: Ориг")
        self.assertTrue(mat["descriptions"][self.files[0][0]].startswith("CTA"))

    def test_model_named_in_lines(self) -> None:
        with mock.patch.object(cv, "youtube_original", lambda url: ("Вьетнам", b"img", "ru")):
            mat = sm.prepare(folder=self.folder, files=self.files[:1], source_url="https://youtu.be/x", language="ru",
                             story="s", cover=self.cs, desc_cta="CTA")
        self.assertTrue(any("Nano Banana 2.1" in x for x in mat["lines"]), mat["lines"])

    def test_description_limit_and_brackets(self) -> None:
        d = sm.description("CTA <b>", "\n".join(f"{i}:00 глава номер {i}" for i in range(2000)))
        self.assertLessEqual(len(d), sm.DESC_MAX)
        self.assertNotIn("<", d)
        self.assertTrue(d.startswith("CTA"))


class ModelLabelTest(unittest.TestCase):
    def test_label(self) -> None:
        with mock.patch.object(ai_gen, "catalog", lambda **k: ai_gen.FALLBACK_MODELS):
            self.assertEqual(cv.model_label("nano-banana-pro-2k"), "Nano Banana Pro 2K")
            self.assertEqual(cv.model_label("unknown-x"), "unknown-x")

    def test_result_and_cover_json_name_model(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        cs = cv.CoverSettings(api_key="k", model="seedream-4.6", variants=1, llm=("k", "u", "m"))

        def gen(cs, prompt, refs, work, tag, count, **kw):
            p = work / f"{tag}_1.png"
            p.write_bytes(png_bytes(320, 180, noise=False))
            return [p]

        with mock.patch.object(cv, "generate", gen), mock.patch.object(ai_gen, "catalog", lambda **k: ai_gen.FALLBACK_MODELS), \
             mock.patch.object(cv, "concept", lambda *a, **k: ("C" * 100, [])), \
             mock.patch.object(cv, "_ask_image", lambda *a, **k: {}):
            res = cv.make_cover(cs, tmp, reference=None, language="ru", story="s")
            self.assertEqual(res.as_dict()["model_label"], "Seedream 4.6")
        info = json.loads((tmp / cv.INFO_FILE).read_text(encoding="utf-8"))
        self.assertEqual(info["model"], "seedream-4.6")
        self.assertTrue(info["generated"])


class NoThumbnailUploadTest(unittest.TestCase):
    def test_upload_job_allows_none(self) -> None:
        from engine.publish import youtube

        job = youtube.UploadJob(file=Path("a.mp4"), title="t", description="d", thumbnail=None,
                                publish_at=__import__("datetime").datetime.now(), playlist_hint=[], coauthors=[])
        self.assertIsNone(job.thumbnail)


class CoverPromptsTest(unittest.TestCase):
    def test_defaults_render_variables_and_format(self) -> None:
        from engine.publish import cover_prompts as cp

        text = cp.render(cp.active({}), "analyze", язык="французский (fr)")
        self.assertIn("на языке французский (fr)", text)
        self.assertNotIn("{язык}", text)
        self.assertIn('"original_text"', text, "формат ответа дописан программой")
        gen = cp.render(None, "generate", надписи='"A".')
        self.assertNotIn("JSON", gen, "у правил генератора формата ответа нет")
        self.assertIn(cp.GENERATE_GUARD, gen, "открытость тела как на образце — дописывается всегда")
        self.assertTrue(gen.endswith(cp.THUMB_RULES_EN), "и правила кликабельной обложки — последними")
        for role in ("analyze", "concept", "pick"):
            self.assertIn("УПРАВЛЕНИЕ ВНИМАНИЕМ", cp.render({role: "мой промпт"}, role, язык="ru", надписи="", лист=""),
                          f"правила обложки — и к своему промпту роли {role}")
        own = cp.render({"generate": "мои правила"}, "generate")
        self.assertIn(cp.GENERATE_GUARD, own, "и к своему промпту тоже")
        self.assertIn("bikini top", cp.render({"analyze": "мой разбор"}, "analyze", язык="ru"))

    def test_clothes_of_other_color_everywhere(self) -> None:
        """Знаменитость на обложке — другой снимок И одежда другого цвета; правило и в своих промптах, и у генератора."""
        from engine.publish import cover_prompts as cp

        for role in ("analyze", "pick"):
            text = cp.render({role: "мой промпт"}, role, язык="ru", надписи="", лист="")
            self.assertIn("ДРУГОГО ЦВЕТА", text, f"правило отличий дописано к своему промпту {role}")
        self.assertIn("DIFFERENT COLOR", cp.render({"generate": "свои правила"}, "generate"))
        self.assertIn("different color", cp.REAL_PEOPLE_EN)
        self.assertIn("слабее варианта, где цвет одежды другой", cp.render(None, "pick", лист=""))
        self.assertIn("не общая палитра", cp.DIFFER_RU, "цветокоррекция остаётся как на образце")

    def test_own_prompt_and_selection(self) -> None:
        from engine.publish import cover_prompts as cp

        cfg = {"cover_prompts": [{"id": "a", "name": "A", "role": "pick", "text": "мой выбор {лист}"},
                                 {"id": "b", "name": "B", "role": "pick", "text": "второй {лист}"}],
               "cover_prompt": {"pick": "b"}}
        act = cp.active(cfg)
        self.assertEqual(act["pick"], "второй {лист}")
        self.assertIn("Ты — профессиональный", act["analyze"], "у остальных шагов — стандартные")
        self.assertTrue(cp.render(act, "pick", лист="X").startswith("второй X"))
        cfg["cover_prompt"] = {"pick": "нет-такого"}
        self.assertEqual(cp.active(cfg)["pick"], "мой выбор {лист}", "выбранного нет — первый свой")

    def test_settings_carry_prompts_to_llm(self) -> None:
        seen = {}

        def ask(llm, label, system, user, image):
            seen["system"] = system
            return {"prompt": "P" * 100, "text": ["X"]}

        with mock.patch.object(cv, "_ask_image", ask), mock.patch.object(cv, "_ask_text", return_value={}):
            cv.analyze(("k", "u", "m"), b"img", "ru", prompts={"analyze": "СВОЙ ПРОМПТ {язык}"})
        self.assertTrue(seen["system"].startswith("СВОЙ ПРОМПТ русский (ru)"))

    def test_analyze_reads_people_and_passes_context(self) -> None:
        seen = {}

        def ask(llm, label, system, user, image):
            seen["system"], seen["user"] = system, user
            return {"prompt": "P" * 100, "text": ["ОХУЕВШИЕ"], "people": [
                {"name": "Алла Пугачёва", "where": "top"}, {"name": "алла пугачёва"}, {"name": ""}, "мусор"]}

        with mock.patch.object(cv, "_ask_image", ask), mock.patch.object(cv, "_ask_text", return_value={}):
            a = cv.analyze_full(("k", "u", "m"), b"img", "ru", context="Название: Звёзды")
        self.assertEqual(a["people"], [{"name": "Алла Пугачёва", "where": "top"}])
        self.assertEqual(a["text"], ["ОХУЕВШИЕ"])
        self.assertIn("Название: Звёзды", seen["user"])
        self.assertIn("ИЗВЕСТНЫЕ РЕАЛЬНЫЕ ЛЮДИ", seen["system"])
        self.assertIn("МАТ НА ОБЛОЖКЕ", seen["system"])

    def test_cover_never_sees_the_story(self) -> None:
        """Решение 24.12.2026: обложка переделывается из обложки конкурента, содержимое ролика в разбор не идёт."""
        seen = []

        class Stop(Exception):
            pass

        def analyze(llm, ref, language, *, context="", **kw):
            seen.append(context)
            raise Stop

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(cv, "analyze_full", analyze), \
             mock.patch.object(cv, "to_jpeg", lambda b, *a: b), self.assertRaises(Stop):
            cv.make_cover(cv.CoverSettings(api_key="k"), Path(tmp), reference=b"img", language="ru", story="Леонид Якубович пришёл. Мастерскую затопило.",
                          title="Обыск у художника")
        self.assertEqual(seen, ["Название: Обыск у художника"])

    def test_people_and_profanity_rules_apply_to_own_prompts(self) -> None:
        from engine.publish import cover_prompts as cp

        self.assertIn("ИЗВЕСТНЫЕ РЕАЛЬНЫЕ ЛЮДИ", cp.render({"analyze": "мой разбор"}, "analyze", язык="ru"))
        self.assertIn("never censor", cp.render({"generate": "my rules {надписи}"}, "generate", надписи="x"))

    def test_celebrity_by_video_context_stays_random_people_are_replaced(self) -> None:
        """Ролик про конкретного узнаваемого человека (звезда, наркобарон…) — его лицо остаётся (другое фото);
        случайные люди в ролике не про людей — внешность переделывается (07.12)."""
        from engine.publish import cover_prompts as cp

        seen = {}

        def ask(llm, label, system, user, image):
            seen["system"], seen["user"] = system, user
            return {"prompt": "P" * 100, "text": [], "people": [{"name": "Пабло Эскобар", "where": "center"}]}

        with mock.patch.object(cv, "_ask_image", ask), mock.patch.object(cv, "_ask_text", return_value={}):
            a = cv.analyze_full(("k", "u", "m"), b"img", "ru", context="Название: Как жил Пабло Эскобар")
        self.assertEqual(a["people"][0]["name"], "Пабло Эскобар")
        self.assertIn("наркобарон", seen["system"])
        self.assertIn("ДРУГОЙ фотографии", seen["system"])
        self.assertIn("только подсказки", seen["system"])
        self.assertIn("СЛУЧАЙНЫЕ люди", seen["system"])
        self.assertIn("насекомые", seen["system"])
        self.assertIn("называй его по имени", seen["user"])
        for prompts in (None, {"analyze": "мой разбор: все люди другие"}):
            self.assertIn("ИЗВЕСТНЫЕ РЕАЛЬНЫЕ ЛЮДИ", cp.render(prompts, "analyze", язык="ru"))

    def test_runner_snapshot_uses_active_prompts(self) -> None:
        from server.runners import _cover_settings

        cfg = {"royaltechno_api_key": "r", "llm_api_key": "l",
               "cover_prompts": [{"id": "x", "name": "x", "role": "title", "text": "Т {язык}"}]}
        self.assertEqual(_cover_settings(cfg).prompts["title"], "Т {язык}")


class PromptCapTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.cs = cv.CoverSettings(api_key="k", model="seedream-4.6", llm=("k", "u", "m"))
        cv._PROMPT_CAPS_SEEN.clear()

    def client(self, answer: str):
        c = mock.MagicMock()
        c.complete.return_value = answer
        self.calls = c.complete
        return mock.patch.object(cv, "_client", lambda llm: c)

    def test_short_prompt_untouched(self) -> None:
        with self.client("X"):
            self.assertEqual(cv.fit_prompt(self.cs, "короткий", self.tmp), "короткий")
        self.calls.assert_not_called()

    def test_long_prompt_shortened_and_cached(self) -> None:
        long = 'Text: "ВЬЕТНАМ". ' + "detail " * 500
        with self.client('Text: "ВЬЕТНАМ". short'):
            self.assertEqual(cv.fit_prompt(self.cs, long, self.tmp), 'Text: "ВЬЕТНАМ". short')
            cv.fit_prompt(self.cs, long, self.tmp)
        self.assertEqual(self.calls.call_count, 1, "второй раз — из запомненного")

    def test_llm_fails_hard_cut(self) -> None:
        long = "word " * 1000
        with mock.patch.object(cv, "_client", side_effect=cv.CoverError("нет ключа")):
            out = cv.fit_prompt(self.cs, long, self.tmp)
        self.assertLessEqual(len(out), 1500)

    def test_nano_banana_long_prompt_ok(self) -> None:
        self.cs.model = "nano-banana-pro-2k"
        with self.client("X"):
            self.assertEqual(len(cv.fit_prompt(self.cs, "a" * 5000, self.tmp)), 5000)

    def test_cap_learned_from_error(self) -> None:
        fake = FakeRoyal()
        real = fake.__call__
        state = {"n": 0}

        def handler(request):
            if request.method == "POST" and state["n"] == 0:
                state["n"] += 1
                return httpx.Response(400, json={"error": {"code": "prompt_too_long",
                                      "message": "Prompt is 1400 characters; model 'nano-banana-2' accepts at most 900."}})
            return real(request)

        self.cs.model = "nano-banana-2"
        with mock.patch.object(ai_gen, "_TRANSPORT", httpx.MockTransport(handler)), \
             mock.patch.object(cv, "POLL_SEC", 0.0), self.client("short prompt"):
            got = cv.generate(self.cs, "p " * 700, [], self.tmp, "в", 1)
        self.assertEqual(len(got), 1)
        self.assertEqual(fake.submitted[0]["input"]["prompt"], "short prompt")
        self.assertEqual(cv.prompt_cap("nano-banana-2"), 900)
        cv._PROMPT_CAPS_SEEN.clear()


class TitleTest(unittest.TestCase):
    def test_title_quotes_belong_to_show(self) -> None:
        for t in ("«Аншлаг» потрясли 8 звёзд", "Кто ушёл из «Аншлага»", 'Шоу "Аншлаг"', "«А» и «Б»"):
            self.assertEqual(cv._clean_title(t), t)
        self.assertEqual(cv._clean_title('Аншлаг» потрясли 8 звёзд'), '«Аншлаг» потрясли 8 звёзд')
        self.assertEqual(cv._clean_title('"8 звёзд «Аншлага»"'), "8 звёзд «Аншлага»")
        self.assertFalse(cv._clean_title("Кто ушёл из «Аншлага"))
        self.assertFalse(cv._clean_title("А" * 91 + " «Очень длинное название»"))
        self.assertFalse(cv._clean_title("Неверно »потом«"))

    def test_list_hook_survives_selection_and_wish(self) -> None:
        donor = "💀 10 ТЕЛЕЗВЕЗД, КОТОРЫХ ВЫ НЕ УЗНАЕТЕ | Моргунова и Судец"
        weak = "Светлана Моргунова — ИМПЕРАТРИЦА ЭКРАНА"
        good = "Эскорт и смертельный финал: 10 кумиров экрана"
        with mock.patch.object(cv, "_ask_text", return_value={"titles": [weak, good]}) as ask, \
                mock.patch.object(cv, "keep_wish", return_value=[weak]):
            self.assertEqual(cv.rewrite_title(None, donor, "ru"), good)
            self.assertEqual(ask.call_count, 1)
        self.assertEqual(cv._list_count("☠️ 8 звёзд «Аншлага»"), "8")
        self.assertFalse(cv._early_count("«Аншлаг» потрясли 8 звёзд", "8"))
        self.assertFalse(cv._early_count("Светлана Моргунова — 10 трагедий", "10"))
        self.assertFalse(cv._early_count("100 звёзд", "10"))
        self.assertFalse(cv._list_count("В 1988 году, 10 лет спустя"))
        with mock.patch.object(cv, "_ask_text", side_effect=[{"title": weak}, {"title": good}]):
            self.assertEqual(cv.rewrite_title(None, donor, "ru"), good)

    def test_variants_and_best_pick(self) -> None:
        asked = []

        def ask(llm, label, system, user):
            asked.append((label, system, user))
            if label == "cover_title":
                return {"titles": [{"title": "Вьетнам: жизнь на воде", "keywords": ["Вьетнам"]},
                                   {"title": "ВЬЕТНАМ 18+: как живут женщины в плавучих деревнях", "keywords": ["Вьетнам"]},
                                   {"title": "Вьетнам: жизнь на воде"}]}
            return {"best": 2, "reason": "сильнее крючок"}

        notes: list[str] = []
        with mock.patch.object(cv, "_ask_text", ask):
            t = cv.rewrite_title(("k", "u", "m"), "ВЬЕТНАМ ДЛЯ ВЗРОСЛЫХ", "ru", story="Вьетнам, плавучие деревни",
                                 variants=3, notes=notes)
        self.assertEqual(t, "ВЬЕТНАМ 18+: как живут женщины в плавучих деревнях")
        self.assertIn("Напиши 3 вариант", asked[0][1])
        self.assertIn("ВЬЕТНАМ ДЛЯ ВЗРОСЛЫХ", asked[0][2], "основа — название донора")
        self.assertNotIn("плавучие деревни", asked[0][2], "текст рерайта тему не перетягивает")
        self.assertEqual(asked[1][0], "cover_title_pick")
        self.assertIn("1. Вьетнам: жизнь на воде", asked[1][2])
        self.assertNotIn("3.", asked[1][2], "повторы убраны")
        self.assertTrue(notes and "лучшее из 2" in notes[0] and "сильнее крючок" in notes[0])

    def test_single_variant_no_pick(self) -> None:
        labels = []

        def ask(llm, label, system, user):
            labels.append(label)
            return {"title": "Индонезия: баджо — жизнь посреди океана"}  # старый формат ответа тоже понимаем

        with mock.patch.object(cv, "_ask_text", ask):
            t = cv.title_from_story(("k", "u", "m"), "текст", "ru", variants=1)
        self.assertEqual(t, "Индонезия: баджо — жизнь посреди океана")
        self.assertEqual(labels, ["cover_title"])

    def test_pick_fails_takes_first(self) -> None:
        def ask(llm, label, system, user):
            if label == "cover_title_pick":
                raise RuntimeError("down")
            return {"titles": ["A вариант", "B вариант"]}

        with mock.patch.object(cv, "_ask_text", ask):
            self.assertEqual(cv.rewrite_title(("k", "u", "m"), "orig", "ru"), "A вариант")

    def test_seo_rules_in_default_prompt(self) -> None:
        from engine.publish import cover_prompts as cp

        text = cp.render(None, "title", язык="русский (ru)", вариантов="3")
        self.assertIn("ЗАМЕТНО отличалось от донора", text, "основа — донор, но другими словами")
        self.assertIn("в первых 40–50 символах", text, "SEO")
        for role in ("title", "title_pick"):
            self.assertIn("НАЗВАНИЕ ОБЯЗАТЕЛЬНО ДРУГИМИ СЛОВАМИ", cp.render({role: "своё {язык}"}, role, язык="ru"),
                          "правило дописывается и к своему промпту")
        self.assertNotIn("ДРУГИМИ СЛОВАМИ", cp.render(None, "title_story", язык="ru"))

    def test_short_hook_kept_before_rewritten_title(self) -> None:
        donor = "БОРДЕЛЬ НА ЭСТРАДЕ: кому платили телом?"
        good = ("Бордель на эстраде? Что скрывали звёзды", [])
        weak = ("Певицы в громком деле об эстрадном борделе", [])
        self.assertFalse(cv.copied_run(good[0], donor))
        self.assertTrue(cv.copied_run(donor, donor))
        self.assertEqual(cv._hook_first([weak, good], donor), [good])
        self.assertEqual(cv._hook_first([weak], donor), [weak])
        good = ("Трагедия Олейникова и ссора с отцом", [])
        weak = ("Чужая фамилия Олейникова и его трагедия", [])
        self.assertEqual(cv._hook_first([weak, good], "Трагедия Ильи Олейникова"), [good])

    def test_generic_caption_rechecked_once(self) -> None:
        original = ["ЗА ЭТО ЕЁ ВЫШВЫРНУЛИ ИЗ ТЕАТРА"]
        sharp = ["ЗА ЧТО ЕЁ ВЫШВЫРНУЛИ ИЗ ТЕАТРА?"]
        answers = [{"weaker": False}, {"weaker": True, "text": sharp}, {"weaker": False}]
        with mock.patch.object(cv, "_ask_text", side_effect=answers):
            self.assertEqual(cv.strong_text(None, ["ТЕАТР", "И ЕЁ", "СУДЬБА"], original, "ru"), sharp)
        self.assertTrue(cv._lost_hook(["ТАЙНЫ ЭСТРАДЫ"], ["ЛЮБИЛИ В ПОПУ"]))
        for old, new in [("Как отвратительно", "Просто мерзость"), ("Старческая похоть", "Похоть старух"),
                         ("Распутницы", "Развратницы")]:
            self.assertFalse(cv._lost_hook([new], [old]))

    def test_copied_run_ignores_names(self) -> None:
        donor = "Бунт звезд добил Первый канал! Меньшова и Хабенский прижали Эрнста к стенке, чп шоу бизнес"
        self.assertTrue(cv.copied_run("Первый канал ДОБИТ бунтом звёзд! Меньшова и Хабенский прижали Эрнста к "
                                      "стенке — ЧП шоу-бизнеса", donor))
        self.assertTrue(cv.copied_run("Бунт звёзд добил Первый канал! Меньшова и Хабенский прижали Эрнста", donor))
        self.assertEqual(cv.copied_run("Хабенский и Меньшова взяли Эрнста за горло! Восстание звёзд обрушило "
                                       "Первый канал", donor), "")
        self.assertEqual(cv.copied_run("Эрнст под ударом: Меньшова и Хабенский против всех", donor), "",
                         "имена подряд — не копия")

    def test_copied_titles_dropped_then_reasked(self) -> None:
        donor = "Бунт звезд добил Первый канал! Меньшова и Хабенский прижали Эрнста к стенке, чп шоу бизнес"
        copy = "Бунт звёзд добил Первый канал! Меньшова и Хабенский прижали Эрнста к стенке"
        fresh = "Хабенский и Меньшова взяли Эрнста за горло! Восстание звёзд обрушило Первый канал"
        asked = []

        def ask(llm, label, system, user):
            asked.append(user)
            return {"titles": [copy]} if len(asked) == 1 else {"titles": [fresh, copy]}

        with mock.patch.object(cv, "_ask_text", ask):
            self.assertEqual(cv.rewrite_title(("k", "u", "m"), donor, "ru", variants=1), fresh)
        self.assertEqual(len(asked), 2)
        self.assertIn("дословно повторялись куски донора", asked[1])

        with mock.patch.object(cv, "_ask_text", lambda *a: {"titles": [copy, fresh]}):
            self.assertEqual(cv.rewrite_title(("k", "u", "m"), donor, "ru", variants=2), fresh,
                             "копия отброшена до выбора лучшего")


class PromptPruneTest(unittest.TestCase):
    def test_unedited_copies_dropped_edited_kept(self) -> None:
        from engine.publish import cover_prompts as cp

        cur = {d["role"]: d for d in cp.DEFAULTS}
        kept = cp.prune([dict(cur["pick"]), dict(cur["analyze"], text="мой разбор {язык}"),
                         {"id": "c-1", "name": "Мой", "role": "title", "text": "своё"}])
        self.assertEqual([p["role"] for p in kept], ["analyze", "title"])

    def test_old_default_upgraded(self) -> None:
        from engine.publish import cover_prompts as cp

        old = ("Ты — автор кликбейтных названий для YouTube. Перепиши название чужого ролика для нашего ролика\n"
               "на ту же тему: тот же смысл и тот же крючок (интрига, провокация, обещание), но ДРУГИМИ словами —\n"
               "синонимы, перестановка, другая подача; не один в один и не близко к тексту. Если в оригинале ЗАГЛАВНЫЕ,\n"
               "эмодзи или «!» — используй так же. Язык названия: {язык}. Длина — до 90 символов.")
        cfg = {"cover_prompts": [{"id": "default-title", "name": "Стандартный", "role": "title", "text": old}]}
        self.assertIn("SEO", cp.active(cfg)["title"])
        self.assertEqual(cp.prune(cfg["cover_prompts"]), [], "старая неизменённая копия — не хранится")


class NoReferenceModelTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        cv.NO_REFERENCE_MODELS.clear()
        self.addCleanup(cv.NO_REFERENCE_MODELS.clear)
        self.fake = FakeRoyal()
        real = self.fake.__call__

        def handler(request):
            if request.method == "POST" and json.loads(request.content)["input"].get("reference_image_urls"):
                return httpx.Response(400, json={"error": {"code": "unsupported_combination",
                                      "message": "Model 'gpt-image-2.5' does not support reference images."}})
            return real(request)

        for p in (mock.patch.object(ai_gen, "_TRANSPORT", httpx.MockTransport(handler)),
                  mock.patch.object(cv, "POLL_SEC", 0.0)):
            p.start()
            self.addCleanup(p.stop)
        self.cs = cv.CoverSettings(api_key="k", model="gpt-image-2.5", llm=("k", "u", "m"))

    def test_falls_back_to_text_only(self) -> None:
        got = cv.generate(self.cs, "prompt", ["data:image/jpeg;base64,AAA"], self.tmp, "в", 2)
        self.assertEqual(len(got), 2)
        self.assertIn("gpt-image-2.5", cv.NO_REFERENCE_MODELS)
        self.assertNotIn("reference_image_urls", self.fake.submitted[-1]["input"])

    def test_translation_needs_reference(self) -> None:
        with self.assertRaisesRegex(cv.CoverError, "не умеет править"):
            cv.generate(self.cs, "edit", ["data:image/jpeg;base64,AAA"], self.tmp, "п", 1, edit_only=True)


class LaneTest(unittest.TestCase):
    def test_lanes(self) -> None:
        from server.jobs import lane_of

        self.assertEqual(lane_of("cover"), "light")
        self.assertEqual(lane_of("publish"), "upload")
        self.assertEqual(lane_of("slides_full"), "main")


class SlidesPublishOptsTest(unittest.TestCase):
    def test_no_generator_key_does_not_block(self) -> None:
        """Нет ключа RoyalTechno — выкладка всё равно ставится (обложки не будет, предупредим при запуске)."""
        from server.runners import _publish_opts, royal_warning

        cfg = {"slides_publish": True, "slides_publish_channels": ["p/c"], "llm_api_key": "x",
               "royaltechno_api_key": "", "adspower_api_key": "a"}
        with self.assertRaises(ValueError) as err:
            _publish_opts(cfg, "slides")
        self.assertNotIn("RoyalTechno", str(err.exception))  # падает только на несуществующем канале
        job = mock.Mock(kind="slides_full", params={})
        self.assertIn("обложки не сгенерируются", royal_warning(cfg, [job]))

    def test_off(self) -> None:
        from server.runners import _publish_opts

        self.assertIsNone(_publish_opts({"slides_publish": False}, "slides"))


class BrollCompetitorTest(unittest.TestCase):
    """«Рассказы» → «Переделать конкурента»: обложка и название генерируются, описание — из файла."""

    def setUp(self) -> None:
        from engine.publish import registry

        registry.save({"p": registry.ProfileEntry("p", "1", "Профиль", channels=[registry.Channel("UCc", "Канал", "@c")])})
        self.tmp = Path(tempfile.mkdtemp())
        self.descs = self.tmp / "описания.txt"
        self.descs.write_text("1. Описание первое\n2. Описание второе\n", encoding="utf-8")
        self.cfg = {"broll_publish": True, "broll_publish_channels": ["p/UCc"], "broll_publish_materials": "competitor",
                    "broll_publish_descs": str(self.descs), "llm_api_key": "x", "royaltechno_api_key": "r",
                    "adspower_api_key": "a"}

    def test_only_descs_needed(self) -> None:
        from server.runners import _publish_opts

        opts = _publish_opts(self.cfg, "broll")
        self.assertEqual(opts["materials"], "competitor")
        # без ключа генератора выкладка не падает: ролик выйдет без обложки, с предупреждением
        self.assertEqual(_publish_opts({**self.cfg, "royaltechno_api_key": ""}, "broll")["materials"], "competitor")
        with self.assertRaisesRegex(ValueError, "Файл описаний"):
            _publish_opts({**self.cfg, "broll_publish_descs": ""}, "broll")
        # «с компа»: папка обложек необязательна (пусто — без обложки), а файл названий нужен
        with self.assertRaisesRegex(ValueError, "Файл названий"):
            _publish_opts({**self.cfg, "broll_publish_materials": "files"}, "broll")

    def test_generates_title_cover_and_takes_description(self) -> None:
        from engine.publish.run import Version
        from server import runners

        folder = self.tmp / "ролик"
        folder.mkdir()
        (folder / "Тема рассказа.txt").write_text("Текст рассказа " * 50, encoding="utf-8")
        (folder / "главы.txt").write_text("0:00 Начало", encoding="utf-8")
        seen = {}

        def tc(**kw):
            seen.update(kw)
            return "ЗАГОЛОВОК!", str(folder / "обложки" / "обложка.jpg"), ["НАДПИСЬ"], ["строка"]

        req = mock.Mock(descs_file=str(self.descs))
        with mock.patch("engine.publish.slides_materials.title_and_cover", tc):
            run = runners._broll_materials(self.cfg, {"materials": "competitor", "source_url": "https://youtu.be/x"}, req)
            mat = run(Version("ru", folder, [(str(folder / "ролик.mp4"), 100)]), None)
        self.assertEqual(mat["title"], "ЗАГОЛОВОК!")
        self.assertTrue(mat["thumbnail"].endswith("обложка.jpg"))
        self.assertIn(mat["description"], ("Описание первое", "Описание второе"))
        self.assertEqual(seen["source_url"], "https://youtu.be/x")
        self.assertTrue(seen["story"].startswith("Текст рассказа"), "текст рассказа, а не главы")


class CoverFailsTest(unittest.TestCase):
    """Обложка не сгенерировалась (нет денег, нет связи) — ролик выходит без обложки, с предупреждением и
    ссылкой на оригинал; при запуске — предупреждение, если денег может не хватить."""

    def test_no_money_upload_without_cover_with_link(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        cs = cv.CoverSettings(api_key="k", llm=("k", "u", "m"))
        boom = cv.CoverError("генератор не сделал ни одной обложки: RoyalTechno 402: no funds — на балансе "
                             "RoyalTechno не хватает денег")
        with mock.patch.object(cv, "youtube_original", lambda url, with_image=True: ("Оригинал", b"img", "")), \
                mock.patch.object(cv, "rewrite_title", lambda *a, **k: "НАШЕ НАЗВАНИЕ"), \
                mock.patch.object(cv, "make_cover", side_effect=boom):
            mat = sm.prepare(folder=tmp, files=[], source_url="https://youtu.be/abc", language="ru", story="s",
                             cover=cs, desc_cta="")
        self.assertEqual(mat["thumbnail"], "")
        self.assertEqual(mat["title"], "НАШЕ НАЗВАНИЕ", "название всё равно есть")
        self.assertEqual(len(mat["warnings"]), 1)
        self.assertIn("не хватает денег", mat["warnings"][0])
        self.assertIn("https://youtu.be/abc", mat["warnings"][0])
        self.assertIn("БЕЗ обложки", mat["warnings"][0])

    def test_six_rejections_are_explained(self) -> None:
        boom = cv.NothingMade("генератор не сделал ни одной обложки за 6 попыток: Your request was rejected by "
                              "the content filter.", tries=6, reason="Your request was rejected by the content filter.")
        text = sm.cover_failed_warning(boom, "https://youtu.be/abc")
        self.assertIn("все 6 попыток отклонены фильтром", text)

    def test_cancel_is_not_swallowed(self) -> None:
        from engine.core.cancel import CancelledError

        with mock.patch.object(cv, "rewrite_title", lambda *a, **k: "Т"), \
                mock.patch.object(cv, "youtube_original", lambda url, with_image=True: ("Ориг", b"img", "ru")), \
                mock.patch.object(cv, "make_cover", side_effect=CancelledError("стоп")):
            with self.assertRaises(CancelledError):
                sm.title_and_cover(folder=Path(tempfile.mkdtemp()), source_url="https://youtu.be/x", language="ru",
                                   story="s", cover=cv.CoverSettings(api_key="k", llm=("k", "u", "m")))

    def test_launch_warning_when_balance_low(self) -> None:
        from server import runners

        cfg = {"royaltechno_api_key": "r", "ai_gen_enabled": True, "ai_budget_usd": 0.4, "slides_publish": True,
               "slides_publish_cover": True, "cover_model": "nano-banana-pro-2k", "cover_variants": 3}
        jobs = [mock.Mock(kind="slides_full", params={}), mock.Mock(kind="slides_full", params={})]
        from engine.slides import ai_gen

        # прайс — из документации, без запроса живого прайса RoyalTechno
        no_net = mock.patch.object(ai_gen, "catalog", lambda **k: ai_gen.FALLBACK_MODELS)
        no_net.start()
        self.addCleanup(no_net.stop)
        need, parts = runners.royal_need(cfg, jobs)
        # модель (2 цента) и 3 варианта закреплены в коде — cover_model / cover_variants из настроек не действуют
        self.assertEqual(need, 2 * 40 + 2 * 3 * 2)
        from engine.slides import royal_plan as rp

        def acc(bal: int, daily: list | None = None):
            return lambda key, fresh=False: rp.parse({"balance_usd_cents": bal, "daily": daily or []})

        with mock.patch.object(rp, "status", acc(83)):
            self.assertIn("$0.83", runners.royal_warning(cfg, jobs))
        with mock.patch.object(rp, "status", acc(500)):
            self.assertEqual(runners.royal_warning(cfg, jobs), "")
        with mock.patch.object(rp, "status", lambda key, fresh=False: rp.PlanStatus(error="нет связи")):
            self.assertIn("Не смог проверить", runners.royal_warning(cfg, jobs))
        # подписка на картинки: деньги на них не считаем, сверяем число картинок с остатком на сегодня
        day = lambda rem: [{"kind": "nano_banana", "label": "Nano Banana 3 / 2.1", "limit": 500,  # noqa: E731
                            "used_today": 500 - rem, "remaining_today": rem, "reset_at": "2026-12-15T22:00:00Z"}]
        self.assertEqual(runners.royal_images(cfg, jobs), 2 * 20 + 2 * 4)
        with mock.patch.object(rp, "status", acc(0, day(500))):
            self.assertEqual(runners.royal_warning(cfg, jobs), "", "баланс $0, но подписка покрывает")
        with mock.patch.object(rp, "status", acc(0, day(30))):
            self.assertIn("осталось 30 из 500", runners.royal_warning(cfg, jobs))
        with mock.patch.object(rp, "status", acc(0, day(0))):
            self.assertIn("исчерпан: 500 из 500", runners.royal_warning(cfg, jobs))
        self.assertEqual(runners.royal_need(cfg, [mock.Mock(kind="copies", params={})])[0], 0)
        broll = {"royaltechno_api_key": "r", "broll_publish": True, "broll_publish_materials": "files"}
        self.assertEqual(runners.royal_need(broll, [mock.Mock(kind="broll", params={})])[0], 0, "обложки с компа")


if __name__ == "__main__":
    unittest.main()


class CoverTextCheckTest(unittest.TestCase):
    """Строгая проверка надписи: буквальное чтение (macOS Vision) + разбор подозрений нейросетью по фрагменту."""

    EXP = ["СЛУЧАЙНЫЕ СОБЫТИЯ", "ПОВЕРНУВШИЕ ИСТОРИЮ"]

    def setUp(self) -> None:
        from engine.publish import ocr

        self.ocr = ocr
        self.img = Path(tempfile.mkdtemp()) / "в.png"
        self.img.write_bytes(png_bytes(640, 360, noise=False))
        self.asked = 0

    def lines(self, *texts: str) -> list:
        return [self.ocr.Line(t, (0.1, 0.1 + i * 0.3, 0.8, 0.2)) for i, t in enumerate(texts)]

    def test_extra_letter_mark_is_a_mistake(self) -> None:
        """«ТАЙЛА» вместо «ТАИЛА» — ошибка без переспроса; потерянная распознаванием кратка — нет."""
        from engine.publish import ocr

        line = lambda t: [ocr.Line(t, (0, 0, 1, 1))]
        image = Path("нет.png")
        with mock.patch.object(ocr, "read", lambda i, lang: line("АКТРИСА ТАИЛА")), \
             mock.patch.object(ocr, "read_resized", lambda i, lang: [line("АКТРИСА ТАИЛА"), line("АКТРИСА ТАЙЛА")]), \
             mock.patch.object(cv, "_arbitrate", side_effect=AssertionError("спрашивать не нужно")):
            ok, why = REAL_CHECK_TEXT(("k",), image, ["АКТРИСА ТАИЛА"], "ru")
        self.assertFalse(ok)
        self.assertIn("ТАЙЛА", why)
        self.assertFalse(cv.suspects(line("ТАЙНА ОЛЕИНИКОВА"), ["ТАЙНА ОЛЕЙНИКОВА"], "ru")[0][3])
        self.assertEqual(cv.suspects(line("ВCE HAС"), ["ВСЕ НАС"], "ru"), [], "латинские двойники — не ошибка")
        self.assertTrue(cv.suspects(line("SÉCRET NOIR"), ["SECRET NOIR"], "fr")[0][3])

    def check(self, read: list[str], arbiter: list[bool] | None = None, lang: str = "ru"):
        answers = iter(arbiter or [])

        def ask(llm, label, system, user, image):
            self.asked += 1
            self.assertEqual(label, "cover_text_arbiter")
            return {"correct": next(answers), "defect": "буква не та"}

        with mock.patch.object(self.ocr, "read", lambda image, language: self.lines(*read)), \
                mock.patch.object(cv, "_ask_image", ask):
            return REAL_CHECK_TEXT(("k", "u", "m"), self.img, self.EXP, lang)

    def test_clean_text_passes_without_llm(self) -> None:
        self.assertTrue(self.check(["СЛУЧАЙНЫЕ СОБЫТИЯ", "ПОВЕРНУВШИЕ ИСТОРИЮ"])[0])
        self.assertEqual(self.asked, 0)

    def test_foreign_letter_is_error_without_asking(self) -> None:
        ok, why = self.check(["СЛУЧАЙНІЕ СОБЫТИЯ", "ПОВЕРНУВШИЕ ИСТОРИЮ"], [True, True])
        self.assertFalse(ok, "«І» в русском слове — ошибка, нейросеть её «дочитывает», не спрашиваем")
        self.assertIn("СЛУЧАЙНІЕ", why)
        self.assertEqual(self.asked, 0)
        self.assertFalse(self.check(["СЛУЧАЙЊЫЕ СОБЫТИЯ", "ПОВЕРНУВШИЕ ИСТОРИЮ"])[0])

    def test_ocr_slip_cleared_only_by_two_yes(self) -> None:
        ok, _ = self.check(["СЛУЧАЙНЫЕ СОБЫТИЯ", "ПОВЕРНУВШИЕ ИСТРИЮ"], [True, True])
        self.assertTrue(ok, "распознавание потеряло букву, нейросеть дважды видит слово целым — годится")
        self.assertEqual(self.asked, 2)
        self.asked = 0
        ok, why = self.check(["СЛУЧАЙНЫЕ СОБЫТИЯ", "ПОВЕРНУВШИЕ ИСТРИЮ"], [True, False])
        self.assertFalse(ok, "хоть раз «не так» — ошибка")
        self.assertIn("ИСТОРИЮ", why)

    def test_glued_words_and_unread_font_not_errors(self) -> None:
        self.EXP = ["МИР АЗИИ", "ДОК-ФИЛЬМ"]
        self.assertTrue(self.check(["МИРАЗИИ", "ДОК-ФИЛЬМ"])[0], "соседние слова склеились при чтении")
        self.EXP = ["ВЬЕТНАМ", "ТОЛЬКО 18+", "ДЛЯ ВЗРОСЛЫХ"]
        self.assertTrue(self.check(["BbE4TIHAM", "11"])[0], "шрифт не прочитался — не судим")

    def test_ocr_unavailable_falls_back_to_llm(self) -> None:
        with mock.patch.object(self.ocr, "read", lambda image, language: None), \
                mock.patch.object(cv, "_ask_image", lambda *a: {"match": True, "text": ["СЛУЧАЙЊЫЕ СОБЫТИЯ"],
                                                                 "defects": ""}):
            ok, _ = REAL_CHECK_TEXT(("k", "u", "m"), self.img, self.EXP, "ru")
        self.assertFalse(ok, "запасной путь: чужая буква в прочитанном — тоже ошибка")

    def test_broken_variant_never_best(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        cs = cv.CoverSettings(api_key="k", variants=3, llm=("k", "u", "m"))

        def gen(cs, prompt, refs, work, tag, count, **kw):
            out = []
            for n in range(1, count + 1):
                p = work / f"{tag}_{n}.png"
                p.write_bytes(png_bytes(640, 360, noise=False))
                out.append(p)
            return out

        picked: list[list[str]] = []

        def pick(llm, ref, variants, *a, **k):
            picked.append([v.name for v in variants])
            return 0, True, "ок"

        check = lambda llm, v, text, lang: (v.name != "вариант1_1.png", "СЛУЧАЙНІЕ")  # noqa: E731
        with mock.patch.object(cv, "generate", gen), mock.patch.object(cv, "check_text", check), \
                mock.patch.object(cv, "pick_best", pick), mock.patch.object(cv, "_ask_image", lambda *a, **k: {}), \
                mock.patch.object(cv, "analyze_full", lambda llm, ref, lang, **k: {
                    "prompt": "P" * 100, "text": self.EXP, "original_text": ["X"], "people": []}):
            res = cv.make_cover(cs, tmp, reference=png_bytes(800, 450, noise=False), language="ru")
        self.assertEqual(picked[0], ["вариант1_2.png", "вариант1_3.png"], "вариант с ошибкой в выбор не попадает")
        self.assertFalse(any("ошибка" in n for n in res.notes))


class TextOnFaceTest(unittest.TestCase):
    """Надпись не должна заходить на лицо никогда (14.12: «ВРАЧ ВЫТАЩИЛ» легло на лицо героини)."""

    EXP = ["ВРАЧ ВЫТАЩИЛ", "ВО ВТОРОЙ РАЗ"]

    def setUp(self) -> None:
        from engine.publish import ocr
        from engine.slides import faces

        self.ocr, self.faces = ocr, faces
        self.tmp = Path(tempfile.mkdtemp())
        self.img = self.tmp / "в.png"
        self.img.write_bytes(png_bytes(1376, 768, noise=False))
        self.made: list[str] = []

    def found(self, text_right: float):
        """Лицо как на той обложке (x 0,62–0,81), строка — от левого края до text_right."""
        lines = [self.ocr.Line("ВРАЧ ВЫТАЩИЛ", (0.013, 0.451, text_right - 0.013, 0.143)),
                 self.ocr.Line("во второй раз", (0.01, 0.602, 0.3, 0.198))]
        return (mock.patch.object(self.ocr, "read", lambda image, language: lines),
                mock.patch.object(self.faces, "face_boxes", lambda path: [(857, 117, 253, 349)]))

    def test_real_case_overlap_found_touch_ignored(self) -> None:
        a, b = self.found(0.701)
        with a, b:
            self.assertEqual(cv.text_on_face(self.img, "ru"), "ВРАЧ ВЫТАЩИЛ")
        a, b = self.found(0.625)
        with a, b:
            self.assertEqual(cv.text_on_face(self.img, "ru"), "", "касание краем рамки — не на лице")

    def test_top_label_touching_hair_but_not_eyes(self) -> None:
        with mock.patch.object(self.faces, "face_boxes", return_value=[(139, 74, 314, 437)]):
            for bottom, expected in ((109, ""), (160, "ПРЯМО СЕЙЧАС")):
                line = self.ocr.Line("ПРЯМО СЕЙЧАС", (27/1376, 20/768, 429/1376, (bottom - 20)/768))
                with mock.patch.object(self.ocr, "read", return_value=[line]):
                    self.assertEqual(cv.text_on_face(self.img, "ru"), expected)

    def test_line_just_under_chin_is_not_on_face(self) -> None:
        """Исправленная обложка 15.12: «во второй раз» под подбородком — рамки пересекаются на 5% высоты лица."""
        lines = [self.ocr.Line("во второй раз", (0.01, 0.602, 0.657, 0.200))]
        with mock.patch.object(self.ocr, "read", lambda image, language: lines), \
                mock.patch.object(self.faces, "face_boxes", lambda path: [(857, 115, 250, 356)]):
            self.assertEqual(cv.text_on_face(self.img, "ru"), "")

    def test_tattoo_on_face_is_not_our_text(self) -> None:
        """20.12: распознавание прочитало татуировку на лбу («auoile») — это не наша надпись, обложка годная."""
        lines = [self.ocr.Line("auoile", (0.63, 0.2, 0.1, 0.05)),
                 self.ocr.Line("РВАНУЛ СРЕДИ НОЧИ", (0.02, 0.72, 0.9, 0.12))]
        with mock.patch.object(self.ocr, "read", lambda image, language: lines), \
                mock.patch.object(self.faces, "face_boxes", lambda path: [(857, 117, 253, 349)]):
            self.assertEqual(cv.text_on_face(self.img, "ru", ["РВАНУЛ СРЕДИ НОЧИ", "ВСЕ ОЦЕПЕНЕЛИ"]), "")
            self.assertEqual(cv.text_on_face(self.img, "ru"), "auoile", "надписи не знаем — как раньше")
        a, b = self.found(0.701)
        with a, b:  # наша строка, распознанная с ошибкой, — всё равно наша
            self.assertEqual(cv.text_on_face(self.img, "ru", ["ВРАЧ ВЫТАЩИЛ ПУЛЮ"]), "ВРАЧ ВЫТАЩИЛ")

    def test_no_ocr_or_no_faces_is_not_a_hit(self) -> None:
        with mock.patch.object(self.ocr, "read", lambda image, language: None):
            self.assertEqual(cv.text_on_face(self.img, "ru"), "")
        a, _b = self.found(0.701)
        with a, mock.patch.object(self.faces, "face_boxes", lambda path: []):
            self.assertEqual(cv.text_on_face(self.img, "ru"), "")

    def run_cover(self, hits, *, fix_hit: bool = False, picks=None):
        cs = cv.CoverSettings(api_key="k", variants=2, llm=("k", "u", "m"))

        def gen(cs, prompt, refs, work, tag, count, **kw):
            out = []
            for n in range(1, count + 1):
                p = work / f"{tag}_{n}.png"
                p.write_bytes(png_bytes(640, 360, noise=False))
                out.append(p)
                self.made.append(p.name)
            return out

        def on_face(v, language="", expected=None):
            if v.name == "обложка.jpg":
                return "ВРАЧ ВЫТАЩИЛ" if fix_hit else ""
            if v.name.startswith("вариант_надпись"):
                return "ВРАЧ ВЫТАЩИЛ" if fix_hit else ""
            return "ВРАЧ ВЫТАЩИЛ" if v.name in hits else ""

        picked: list[list[str]] = []

        def pick(llm, ref, variants, *a, **k):
            picked.append([v.name for v in variants])
            return 0, True, "ок"

        with mock.patch.object(cv, "generate", gen), mock.patch.object(cv, "text_on_face", on_face), \
                mock.patch.object(cv, "pick_best", picks or pick), mock.patch.object(cv, "_ask_image", lambda *a, **k: {}), \
                mock.patch.object(cv, "analyze_full", lambda llm, ref, lang, **k: {
                    "prompt": "P" * 100, "text": self.EXP, "original_text": ["X"], "people": []}):
            res = cv.make_cover(cs, self.tmp, reference=png_bytes(800, 450, noise=False), language="ru")
        return res, picked

    def test_variant_with_text_on_face_never_picked(self) -> None:
        res, picked = self.run_cover({"вариант1_1.png"})
        self.assertEqual(picked[0], ["вариант1_2.png"])
        self.assertEqual(len(self.made), 2, "второй вариант чистый — лишних картинок нет")
        self.assertTrue(res.acceptable)

    def test_only_jpeg_overlaps_face(self) -> None:
        res, picked = self.run_cover({"вариант1_1.jpg"})
        self.assertEqual(picked, [["вариант1_2.png"]])
        self.assertEqual(len(self.made), 2)
        self.assertTrue(res.acceptable)

    def test_all_on_face_one_edit_of_best(self) -> None:
        res, _picked = self.run_cover({"вариант1_1.png", "вариант1_2.png"})
        self.assertEqual(self.made, ["вариант1_1.png", "вариант1_2.png", "вариант_надпись_1.png"],
                         "третья картинка — правка надписи, повторного разбора нет: всего 3")
        self.assertTrue(res.acceptable)
        self.assertTrue(any("переставлена" in n for n in res.notes))
        self.assertEqual(json.loads((self.tmp / cv.INFO_FILE).read_text(encoding="utf-8"))["chosen"],
                         "вариант_надпись_1.png")

    def test_edit_fails_no_cover_at_all(self) -> None:
        with self.assertRaises(cv.TextOnFace):
            self.run_cover({"вариант1_1.png", "вариант1_2.png"}, fix_hit=True)
        self.assertEqual(len(self.made), 3, "не больше 3 картинок")
        self.assertFalse((self.tmp / "обложка.jpg").exists(), "обложку с надписью на лице не сохраняем")

    def test_weak_redo_never_takes_text_on_face(self) -> None:
        answers = iter([(0, False, "слабее"), (0, False, "слабее"), (0, True, "один вариант")])
        res, _ = self.run_cover({"вариант1_1_2.png"}, picks=lambda *a, **k: next(answers))
        self.assertLessEqual(len(self.made), 3)
        self.assertTrue(res.path.is_file())

    def test_rules_in_prompts(self) -> None:
        from engine.publish import cover_prompts as cp_

        self.assertIn("NEVER overlaps", cp_.THUMB_RULES_EN)
        self.assertIn("НИКОГДА не заходит", cp_.READ_FIRST_RU)

    def test_runner_does_not_auto_retry(self) -> None:
        from server import runners

        folder = self.tmp / "ролик"
        folder.mkdir()
        with mock.patch.object(cv, "youtube_original", lambda url: ("t", png_bytes(800, 450, noise=False), "ru")), \
                mock.patch.object(cv, "make_cover", side_effect=cv.TextOnFace("надпись на лице")):
            with self.assertRaises(ValueError) as ctx:
                runners._fix_cover(None, {"folder": str(folder), "source_url": "https://youtu.be/x"}, None,
                                   lambda p, m: None)
        self.assertIn("Сам не повторяю", str(ctx.exception))


class RedrawRuleTest(unittest.TestCase):
    """Обложка — перерисованный оригинал: откровенность и сексуальность образца не смягчать (22.11)."""

    def test_redraw_rule_added_to_any_analyze_prompt(self) -> None:
        from engine.publish import cover_prompts as cp

        for prompts in (None, {"analyze": "мой промпт: другие люди"}):
            text = cp.render(prompts, "analyze", язык="русский")
            self.assertIn("ПЕРЕРИСОВКА ОРИГИНАЛА", text)
            self.assertIn("large full bust", text)

    def test_no_rule_asks_to_tone_down(self) -> None:
        from engine.publish import cover_prompts as cp

        for role in ("analyze", "pick", "generate"):
            text = cp.render(None, role, язык="русский", лист="", надписи="")
            self.assertNotIn("без откровенности", text, role)
            self.assertNotIn("ПЕРЕКОМПОНУЙ", text, role)


class ColorAndBodyRuleTest(unittest.TestCase):
    """Цвет и атмосфера — как у образца, фигура героев — как у образца (07.12): пышная не становится стройной."""

    def test_color_and_body_rules_reach_any_analyze_pick_prompt(self) -> None:
        from engine.publish import cover_prompts as cp

        for role in ("analyze", "pick"):
            for prompts in (None, {role: "мой промпт"}):
                text = cp.render(prompts, role, язык="русский", лист="", надписи="")
                self.assertIn("СТРОГО КАК НА ОБРАЗЦЕ", text, role)
                self.assertIn("plus-size", text, role)
            self.assertIn("СЕКСУАЛЬНОСТЬ НЕ ЗАВИСИТ ОТ ФИГУРЫ", text, role)

    def test_generate_gets_english_color_and_body_rules(self) -> None:
        from engine.publish import cover_prompts as cp

        for prompts in (None, {"generate": "Bright, saturated, photorealistic. {надписи}"}):
            text = cp.render(prompts, "generate", надписи="X")
            self.assertIn("COLOR GRADING", text)
            self.assertIn("never slim anyone down", text)
            self.assertIn("Sex appeal does not depend on body type", text)

    def test_defaults_do_not_demand_slim_or_bright(self) -> None:
        from engine.publish import cover_prompts as cp

        for role in ("analyze", "generate"):
            text = cp._TEXTS[role]
            self.assertNotIn("стройные, с женственной", text)
            self.assertNotIn("ЯРКАЯ сочная", text)
            self.assertNotIn("Bright, saturated", text)
            self.assertNotIn("attractive feminine figures", text)
