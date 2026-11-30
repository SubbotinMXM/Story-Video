"""Язык интерфейса (всегда English) и окно «подтвердите телефон» поверх загрузки."""
import unittest
from unittest import mock

import _isolate  # noqa: F401
from engine.publish import youtube
from server import report, retry_policy


class FakePage:
    def __init__(self, url="https://studio.youtube.com/", lang="en", dialogs=()):
        self.url, self.lang, self.dialogs = url, lang, list(dialogs)

    def evaluate(self, js, *a):
        if "documentElement.lang" in js:
            return self.lang
        raise RuntimeError("нет меню")

    def eval_on_selector_all(self, sel, js):
        return self.dialogs

    def locator(self, sel):
        raise RuntimeError("нет элемента")

    def wait_for_timeout(self, ms):
        pass

    def keyboard_press(self, k):
        pass

    @property
    def keyboard(self):
        outer = self

        class K:
            def press(self, k):
                pass
        return K()


class PhoneDialogTests(unittest.TestCase):
    def test_phone_window_over_upload_dialog_is_seen(self):
        page = FakePage(dialogs=["Upload videos Drag and drop", "Unlock more on YouTube To upload videos longer than "
                                 "15 minutes, verify your phone number. Verify Cancel"])
        with self.assertRaises(youtube.NeedsUser) as cm:
            youtube._check_dialog_problems(page)
        self.assertIn("подтвердить канал по телефону", str(cm.exception))

    def test_normal_dialog_passes(self):
        youtube._check_dialog_problems(FakePage(dialogs=["Details Title (required) Description"]))

    def test_other_languages(self):
        for text in ("Verifica tu número de teléfono para subir", "Подтвердите номер телефона, чтобы загружать"):
            self.assertTrue(youtube.phone_wanted(text), text)
        self.assertFalse(youtube.phone_wanted("Details Title Description Visibility"))

    def test_phone_is_not_retried_and_lists_channels(self):
        err = ("Выложено не везде: ✗ Historias del Frente @HistoriasdelFrente-b2m (№56 Historias): шаг «выбор файла»: "
               "YouTube просит подтвердить канал по телефону — сделай это вручную")
        d = report.diagnose(err)
        self.assertEqual((d["tag"], d["mode"]), ("phone", "manual"))
        self.assertIn("@HistoriasdelFrente-b2m", d["steps"][0])
        plan, why = retry_policy.plan(err, n=0, kind="publish", first_failure=0, now=1, early=(3, 10))
        self.assertIsNone(plan)


class EnglishTests(unittest.TestCase):
    def test_is_english(self):
        for ok in ("en", "en-US", "en-GB", "EN"):
            self.assertTrue(youtube.is_english(ok), ok)
        for bad in ("ru", "es-ES", "es-419", "pl", ""):
            self.assertFalse(youtube.is_english(bad), bad)

    def test_english_page_is_left_alone(self):
        self.assertEqual(youtube.ensure_english(FakePage(lang="en")), "")

    def test_failure_does_not_break_work_and_is_reported(self):
        msg = youtube.ensure_english(FakePage(lang="ru"))
        self.assertIn("«ru»", msg)
        self.assertIn("не удалось", msg)

    def test_every_channel_switch_checks_language(self):
        with mock.patch.object(youtube, "_switch_to_channel") as sw, mock.patch.object(youtube, "ensure_english") as en:
            youtube.switch_to("page", "channel", cancel=None)
        sw.assert_called_once()
        en.assert_called_once()


if __name__ == "__main__":
    unittest.main()
