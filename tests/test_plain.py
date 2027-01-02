"""Всё, что программа показывает человеку об ошибках, — понятный русский текст без кусков кода."""

from __future__ import annotations

import _isolate  # noqa: F401  (до импорта engine)

import re
import unittest
from unittest import mock

from server.plain import clean, log_line, plain

RAW = {
    "BadRequestError: Error code: 400 - {'error': {'message': 'Invalid request', 'code': 'http_400'}}": "Сервис не принял запрос",
    "Не открыл ролик: ERROR: [youtube] 4XWz: Unable to download API page: [Errno 8] nodename nor servname provided, or not "
    "known (caused by TransportError('[Errno 8] nodename nor servname provided, or not known'))":
        "Не открыл ролик: нет связи с интернетом: адрес сайта не находится",
    "Нет доступа к YouTube (ConnectTimeout: _ssl.c:1015: The handshake operation timed out) — задачи ждут":
        "Нет доступа к YouTube (сервис не ответил вовремя) — задачи ждут",
    "✗ Канал @a: шаг «плейлист»: не дождался элемента ytcp-text-menu tp-yt-paper-item (таймаут). Снимок и страница: /Users/x/y":
        "✗ Канал @a: шаг «плейлист»: страница YouTube не ответила вовремя.",
    "видео не скачалось (ERROR: unable to download video data: HTTP Error 403: Forbidden), пробую иначе":
        "видео не скачалось (сервис отказал в доступе), пробую иначе",
    "RuntimeError: зависла: 5 мин без движения": "зависла: 5 мин без движения",
    "ffmpeg failed (1):\nframe=1\nInvalid data found": "Не удалось обработать видео или звук",
    "OSError: [Errno 28] No space left on device": "На диске нет места",
}
KEEP = (
    "Google просит подтвердить вход («Verify it's you») — пароль программа не вводит",
    "Claude Code и Codex: кончился лимит (Настройки → Переписывание)",
    "Ролик доделан: ПЕРВЫЙ Live @user-mo8rk8iu5e (№88 ПЕРВЫЙ Live) — https://youtu.be/KH8jWR1r6RU",
    "«Why NASA failed and could not return» — название не поставилось",
    "Forgotten Breakthroughs: профиль не открылся",
)


class PlainTests(unittest.TestCase):
    def test_technical_text_becomes_russian(self) -> None:
        for raw, want in RAW.items():
            self.assertEqual(plain(raw), want)
            self.assertEqual(plain(want), want)  # повторно не портится

    def test_names_buttons_and_links_are_kept(self) -> None:
        for text in KEEP:
            self.assertEqual(plain(text), text)

    def test_unknown_english_error_never_reaches_user(self) -> None:
        for raw in ("KeyError: 'x'", "No module named foo", "IndentationError: expected an indented block on line 436"):
            self.assertIsNone(re.search("[A-Za-z]{3}", plain(raw)), raw)

    def test_only_error_fields_are_touched(self) -> None:
        data = {"title": "Connection failed", "params": {"error": "x failed"}, "error": "Connection failed",
                "result": {"warnings": ["Connection failed"]}}
        self.assertEqual(clean(data), {"title": "Connection failed", "params": {"error": "x failed"},
                                       "error": "Связь с сервисом оборвалась", "result": {"warnings": ["Связь с сервисом оборвалась"]}})

    def test_log_tab_hides_traceback(self) -> None:
        self.assertEqual(log_line("10:00:00  Traceback (most recent call last):\n  File x"), "")
        self.assertEqual(log_line("10:00:00  ✓ Готово"), "10:00:00  ✓ Готово")


class ApiErrorTests(unittest.TestCase):
    def setUp(self) -> None:
        from fastapi.testclient import TestClient

        from server.app import app

        self.client = TestClient(app, raise_server_exceptions=False)

    def assertRussian(self, response, code: int) -> None:
        self.assertEqual(response.status_code, code)
        detail = response.json()["detail"]
        self.assertRegex(detail, "[а-я]{4}")
        self.assertNotRegex(detail, "[A-Za-z]{3}")

    def test_server_errors_are_russian(self) -> None:
        self.assertRussian(self.client.post("/api/jobs", json={"x": 1}), 422)
        self.assertRussian(self.client.get("/api/netheck"), 404)
        with mock.patch("server.app.netguard.snapshot", side_effect=KeyError("boom")):
            self.assertRussian(self.client.get("/api/net"), 500)


if __name__ == "__main__":
    unittest.main()
