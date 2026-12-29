"""OpenAI-совместимый chat (тот же подход, что story-rewriter / fishappedu)."""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable

import httpx
from openai import APIConnectionError, APITimeoutError, Omit, OpenAI

from engine.core import usage
from engine.core.cancel import CancelledError, CancelToken
from engine.core.logutil import log

DEFAULT_BASE_URL = "https://dindindon.ru/v1"
# пустая модель — автоматически: самая дешёвая подходящая по прайсу сервиса (engine/slides/llm_models)
DEFAULT_MODEL = ""
# «ключ, адрес, модель» служебной работы через подписку: Codex, не смог — Claude; сервис по ключу не нужен
SUBS_BASE = "codex://chatgpt"
SUBS_LLM = ("codex", SUBS_BASE, "")


def by_codex(cfg: dict) -> bool:
    return cfg.get("llm_provider") == "codex"

_SAFE_HEADERS = {
    "User-Agent": "curl/8.7.1",
    "X-Stainless-Lang": Omit(),
    "X-Stainless-Package-Version": Omit(),
    "X-Stainless-OS": Omit(),
    "X-Stainless-Arch": Omit(),
    "X-Stainless-Runtime": Omit(),
    "X-Stainless-Runtime-Version": Omit(),
    "X-Stainless-Async": Omit(),
    "x-stainless-retry-count": Omit(),
    "x-stainless-read-timeout": Omit(),
}

_CHAT_ATTEMPTS = 6
# сервис перегружен («No upstream accounts…», 503): обычно это минуты — ждём до 20 минут, а не роняем ролик
_BUSY_WAIT_SEC = 20 * 60
_MAX_ATTEMPTS = 80
_PING_TIMEOUT = httpx.Timeout(15.0, connect=8.0)
_CHAT_TIMEOUT = httpx.Timeout(600.0, connect=15.0)  # сервис недоступен — узнаём за секунды, а не за минуту


def _exc_chain(exc: BaseException) -> str:
    parts: list[str] = [f"{type(exc).__name__}: {exc}"]
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        nxt = cur.__cause__ or cur.__context__
        if nxt is None or id(nxt) in seen:
            break
        parts.append(f"{type(nxt).__name__}: {nxt}")
        cur = nxt
    return " ← ".join(parts)


def _is_transient(exc: BaseException) -> bool:
    if isinstance(exc, (APIConnectionError, APITimeoutError, httpx.TransportError)):
        return True
    name = type(exc).__name__
    if "Timeout" in name or "Connection" in name:
        return True
    if "RateLimit" in name:
        return True
    status = getattr(exc, "status_code", None)
    if status in (408, 423, 429, 500, 502, 503, 504):
        return True
    msg = str(exc).lower()
    return any(
        s in msg
        for s in (
            "connection",
            "timed out",
            "timeout",
            "reset by peer",
            "broken pipe",
            "temporarily unavailable",
            "ssl",
            "eof",
            "rate limit",
            "429",
            "too many requests",
            "оборвался раньше времени",  # ответ сервиса-посредника: повторить — и получится
            "временно недоступ",
        )
    )


def _retry_delay(exc: BaseException, attempt: int) -> float:
    """429 — дольше ждём, иначе короткий backoff."""
    msg = str(exc).lower()
    name = type(exc).__name__
    status = getattr(exc, "status_code", None)
    if status == 429 or "RateLimit" in name or "rate limit" in msg or "429" in msg:
        return min(30 * attempt, 120)
    return min(2**attempt, 16)


def _overloaded(exc: BaseException) -> bool:
    """У сервиса LLM сейчас нет свободных мощностей — пройдёт само, нужно просто подождать."""
    text = str(exc).lower()
    # 423 Locked «Request failed» (23.12, dindindon): полминуты отказывали все модели, до и после — работали
    return (getattr(exc, "status_code", None) in (423, 503) or "pool_empty" in text or "no upstream accounts" in text
            or "временно недоступ" in text)  # тот же 503, но пришёл внутри потока — без кода


def _busy_error(waited: float) -> RuntimeError:
    return RuntimeError(
        f"Сервис LLM перегружен: {max(1, round(waited / 60))} мин нет свободных мощностей. "
        "Это на стороне сервиса — попробуй позже кнопкой «Продолжить с места падения» (готовое не пропадёт)."
    )


def _models_unsupported(exc: BaseException) -> bool:
    status = getattr(exc, "status_code", None)
    if status in (404, 405):
        return True
    return type(exc).__name__ in ("NotFoundError", "NotFound")


def _quota_exceeded(exc: BaseException) -> bool:
    """Кончились деньги/квота токенов у ключа — ждать бесполезно, нужно пополнить."""
    text = _exc_chain(exc).lower()
    return any(k in text for k in ("insufficient_quota", "quota_exceeded", "token quota", "insufficient balance",
                                   "insufficient_balance", "error code: 402"))


class LLMQuotaError(RuntimeError):
    pass


class LLMUnavailable(RuntimeError):
    """Сервис LLM не отвечает: запрос с картинкой не делаем — кадры оцениваются локально (CLIP)."""


# ---------- сервис лёг: запоминаем на всю программу, текстовые запросы — в Claude ----------

OUTAGE_SEC = 10 * 60  # столько не стучимся в лежащий сервис; потом первый же запрос проверяет, ожил ли он
CONNECT_FAILS_DOWN = 2  # подряд не удалось даже подключиться — сервис лежит
_outage_lock = threading.Lock()
_down_until = 0.0
_down_logged = False
# (сервис, модель), которую сервис не даёт → до какого времени её не пробуем. Не навсегда: 28.12.2026 dindindon на
# минуту отказал всем моделям подряд, программа помнила это до перезапуска, и выкладка часами шла в последнюю
# оставшуюся модель — распознавание речи (400 «Invalid request»)
REJECT_SEC = 30 * 60
_rejected: dict[tuple[str, str], float] = {}

# перегруженная модель пропускается 15 минут (21.12.2026: Haiku у dindindon отказывала «перегружена» на каждом
# кадре — 79 раз за утро, по 1–2 с на кадр и уведомление «×5»); после — снова первой, если дешевле
BUSY_SKIP_SEC = 15 * 60
_busy_until: dict[tuple[str, str], float] = {}


def _mark_busy(base_url: str, model: str) -> None:
    _busy_until[(base_url, model)] = time.monotonic() + BUSY_SKIP_SEC


def _busy_last(base_url: str, models: list[str]) -> list[str]:
    """Модели, недавно ответившие «перегружена», — в конец цепочки (не убираем: вдруг заняты все)."""
    now = time.monotonic()
    busy = {m for m in models if _busy_until.get((base_url, m), 0) > now}
    return [m for m in models if m not in busy] + [m for m in models if m in busy]



def service_down() -> bool:
    return time.monotonic() < _down_until


def _mark_down(why: str) -> None:
    global _down_until, _down_logged
    with _outage_lock:
        first = not service_down()
        _down_until = time.monotonic() + OUTAGE_SEC
        _down_logged = False
    if first:
        log(f"Сервис LLM недоступен ({why[:140]}) — пауза {OUTAGE_SEC // 60} мин; кадры пока оцениваются локально (CLIP)")


def _mark_up() -> None:
    global _down_until
    if _down_until:
        with _outage_lock:
            if _down_until:
                _down_until = 0.0
                log("Сервис LLM снова отвечает — запросы идут в него")


def _connect_failure(exc: BaseException) -> bool:
    """До сервиса не достучаться вообще (а не он медленно отвечает)."""
    text = _exc_chain(exc).lower()
    return any(k in text for k in ("connecttimeout", "connecterror", "handshake", "unexpected_eof",
                                   "connection refused", "nodename nor servname", "name or service not known"))


def _report_clip(label: str) -> None:
    from engine.core import switches

    switches.report(f"запрос «{label}»", "llm", "CLIP (локально, без нейросети)", "сервис встроенной нейросети недоступен")


def _param_unsupported(exc: BaseException, name: str) -> bool:
    text = str(exc).lower()
    return getattr(exc, "status_code", None) == 400 and name in text and any(
        k in text for k in ("unsupported", "not supported", "unrecognized", "unknown", "invalid", "not allowed"))


class _Streamed:
    """Ответ, собранный из потока, — в том же виде, что обычный (choices[0].message.content, usage)."""

    def __init__(self, content: str, usage) -> None:
        from types import SimpleNamespace

        self.choices = [SimpleNamespace(message=SimpleNamespace(content=content))]
        self.usage = usage


def _usage_line(resp, label: str = "") -> str:
    """Реальный расход токенов из ответа сервиса: вход (из них кеш), ответ (из них скрытые размышления).
    Заодно сообщает его в учёт задачи (engine.core.usage)."""
    u = getattr(resp, "usage", None)
    if u is None:
        return ""
    cached = getattr(getattr(u, "prompt_tokens_details", None), "cached_tokens", None) or 0
    think = getattr(getattr(u, "completion_tokens_details", None), "reasoning_tokens", None) or 0
    if label:
        usage.record(label, u.prompt_tokens, cached, u.completion_tokens)
    return (f" tokens in={u.prompt_tokens}" + (f" (кеш {cached})" if cached else "")
            + f" out={u.completion_tokens}" + (f" (размышл. {think})" if think else ""))


def _image_unsupported(exc: BaseException) -> bool:
    text = str(exc).lower()
    return getattr(exc, "status_code", None) == 400 and "image" in text and ("not supported" in text or "unsupported" in text)


def _model_rejected(exc: BaseException) -> bool:
    """Сервис больше не даёт эту модель (400/404 «model not supported / does not exist»)."""
    status = getattr(exc, "status_code", None)
    text = str(exc).lower()
    if status == 403 and "access denied" in text:
        # 19.12: dindindon закрыл ключу одну модель (qwen3.8-27b → 403 «Access denied»), остальные работают —
        # это отказ в модели, а не в ключе: берём следующую по цене (неверный ключ — это 401)
        return True
    return status in (400, 404) and "model" in text and any(
        k in text for k in ("not supported", "does not exist", "not found", "model_not_found", "unsupported")
    )


def _key_refused(exc: BaseException) -> bool:
    return getattr(exc, "status_code", None) == 401


class LLMAccessError(RuntimeError):
    """Встроенная нейросеть отказывает ключу (или всем моделям сразу)."""


def _access_message(base_url: str, exc: BaseException) -> str:
    host = base_url.split("//")[-1].split("/")[0]
    what = "не принимает ключ (ответ 401)" if _key_refused(exc) else "отказал во всех моделях"
    return (f"Сервис встроенной нейросети {host} {what}. Проверь в кабинете сервиса, что ключ включён и деньги "
            "не кончились, или поставь другой ключ в Настройки → LLM")


# Кончились деньги или отказан ключ — запросы идут в подписки: Claude → Codex (решение владельца 28.12.2026). Столько
# не стучимся в сервис зря; потом первый же запрос проверяет, не пополнили ли счёт
NO_ACCESS_SEC = 10 * 60
_no_access: dict[tuple[str, str], tuple[float, str]] = {}  # (сервис, ключ) → (до какого времени, почему)
_SUB_SLOTS = threading.Semaphore(3)  # столько программ Claude/Codex одновременно: кадры проверяются пачками
# сценарий пишут сами подписки, встроенная — их последняя замена: обратно по кругу не ходим
_NOT_FOR_SUBS = ("rewrite_plan", "rewrite_part", "rewrite_package", "rewrite_hook")


def _sub_model(engine: str, label: str, vision: bool) -> str:
    """Лёгкая модель — массовой проверке кадров и простым задачам (лимит подписки нужен сценариям), точным — из настроек."""
    from engine.core.config import load_config
    from engine.slides import llm_models

    cfg = load_config()
    if engine == "codex":
        return str(cfg.get("codex_model") or "")
    if label.startswith("judge") or (not vision and llm_models.tier_of(label) == "light"):
        return "haiku"
    return str(cfg.get("claude_model") or "sonnet")


class LLMClient:
    def __init__(
        self,
        api_key: str,
        model: str,
        base_url: str = DEFAULT_BASE_URL,
    ) -> None:
        url = (base_url or DEFAULT_BASE_URL).strip().rstrip("/")
        self.base_url = url
        self.api_key = api_key.strip()
        # своя модель из настроек — она первая; пусто — по цене (см. llm_models)
        self.model = (model or DEFAULT_MODEL).strip()
        # сколько ждать, если сервис перегружен; необязательным шагам (главы) — меньше
        self.busy_wait: float = _BUSY_WAIT_SEC
        self._reasoning_ok = True
        self._sub_cancel = CancelToken()  # закрыли клиента («Стоп») — останавливаем и запущенный Claude/Codex
        # ответ потоком: длинная генерация (рерайт, разбор — 5+ минут) иначе обрывается прокси сервиса
        # (Cloudflare 524 «нет ответа 120 с») и уходит в повторы; поток идёт кусками — соединение живое
        self._stream_ok = True
        self._http = httpx.Client(timeout=_CHAT_TIMEOUT, trust_env=False)
        self.client = OpenAI(
            api_key=api_key.strip(),
            base_url=url,
            http_client=self._http,
            max_retries=1,
            default_headers=_SAFE_HEADERS,
        )
        log(f"LLM клиент: base_url={url} model={self.model or 'авто (по цене)'}")

    def close(self) -> None:
        self._sub_cancel.cancel()
        try:
            self.client.close()
        except Exception:
            pass
        try:
            if not self._http.is_closed:
                self._http.close()
        except Exception:
            pass

    def _sleep(self, sec: float) -> None:
        """Пауза между попытками; «Стоп» (закрытый клиент) прерывает её сразу."""
        end = time.monotonic() + sec
        while time.monotonic() < end:
            if self._http.is_closed:
                raise CancelledError("Остановлено пользователем")
            time.sleep(min(1.0, max(0.0, end - time.monotonic())))

    def ping(self) -> str:
        client = self.client.with_options(timeout=_PING_TIMEOUT, max_retries=0)
        t0 = time.monotonic()
        log(f"LLM PING → GET {self.base_url}/models")
        try:
            page = client.models.list()
            items = getattr(page, "data", None) or []
            ids = [
                str(getattr(item, "id", "") or "").strip()
                for item in items
                if str(getattr(item, "id", "") or "").strip()
            ]
            ms = int((time.monotonic() - t0) * 1000)
            if self.model:
                has = self.model in ids if ids else False
                summary = f"OK ({ms} ms). Моделей: {len(ids)}. {'Есть' if has else 'Нет'} «{self.model}»."
            else:
                from engine.slides import llm_models

                light = llm_models.chain(self.base_url, self.api_key, "light")
                smart = llm_models.chain(self.base_url, self.api_key, "smart")
                summary = (f"OK ({ms} ms). Моделей: {len(ids)}. Авто по цене: простые задачи — «{light[0]}», "
                           f"точные — «{smart[0]}»; запасные — дальше по цене.")
            log(f"LLM PING OK ({ms} ms): models={len(ids)}")
            return summary
        except Exception as models_exc:
            ms = int((time.monotonic() - t0) * 1000)
            if self._http.is_closed:
                raise CancelledError("Остановлено пользователем")
            if not _models_unsupported(models_exc):
                log(f"LLM PING FAIL ({ms} ms): {_exc_chain(models_exc)}")
                raise
            log(f"LLM PING /models недоступен → fallback chat ({ms} ms)")

        t0 = time.monotonic()
        resp = client.chat.completions.create(
            model=self.model or self.chain("check")[0],
            messages=[{"role": "user", "content": "Ответь одним словом: ок"}],
            max_tokens=5,
        )
        content = (resp.choices[0].message.content or "").strip()
        ms = int((time.monotonic() - t0) * 1000)
        log(f"LLM PING OK ({ms} ms): {content[:80]!r}")
        return content or "ok"

    def chain(self, label: str, model: str | None = None, *, vision: bool = False) -> list[str]:
        """Модели для запроса по порядку: явная (аргумент или настройки), потом по цене для этой задачи."""
        from engine.slides import llm_models

        tier = llm_models.vision_tier(label) if vision else llm_models.tier_of(label)
        auto = llm_models.chain(self.base_url, self.api_key, tier)
        if vision and tier == "light" and self.base_url == SUBS_BASE:
            auto = [llm_models.CODEX_FRAMES, *auto[1:]]
        first = (model or self.model or "").strip()
        models = list(dict.fromkeys([first, *auto] if first else auto)) or ["gpt-6.1-sol"]
        # сервис уже отказал в модели — следующие запросы сразу идут на рабочую
        now = time.monotonic()
        alive = [m for m in models if _rejected.get((self.base_url, m), 0) <= now]
        return alive or models

    def vision_route(self, label: str, model: str | None) -> tuple[tuple[str, ...], str]:
        """Цепочка моделей и режим проверки кадра."""
        from engine.slides.llm_models import reasoning_for

        return (tuple(self.chain(label, model, vision=True)),
                reasoning_for(label, vision=True) if self._reasoning_ok else "")

    def complete_vision(
        self,
        *,
        label: str,
        system: str,
        user_text: str,
        image_b64: str,
        mime: str = "image/jpeg",
        model: str | None = None,
        models: tuple[str, ...] | None = None,
        on_route: Callable[[tuple[str, str]], None] | None = None,
    ) -> str:
        """Один запрос к встроенной нейросети: текст и изображение."""
        user_content = [
            {"type": "text", "text": user_text},
            {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{image_b64}"}},
        ]
        log(f"LLM VISION [{label}] → {self.base_url}/chat/completions img≈{len(image_b64)}b64")
        return self._chat(label, system, user_content, model=model, vision=True, vision_models=models, on_route=on_route)

    def complete(self, *, label: str, system: str, user: str, model: str | None = None) -> str:
        """Текстовый запрос к встроенной нейросети."""
        log(f"LLM REQ [{label}] → {self.base_url}/chat/completions chars≈{len(system) + len(user)}")
        return self._chat(label, system, user, model=model, vision=False)

    def _chat(self, label: str, system: str, user, *, model: str | None, vision: bool,
              vision_models: tuple[str, ...] | None = None,
              on_route: Callable[[tuple[str, str]], None] | None = None) -> str:
        """Codex (запасной Claude) или сервис по ключу; у сервиса кончились деньги или отказан ключ — Claude, потом Codex."""
        if self.base_url == SUBS_BASE:
            return self._by_subs(label, system, user, vision=vision, on_route=on_route,
                                 models=list(vision_models or self.chain(label, model, vision=vision)))
        key = (self.base_url, self.api_key)
        until, why = _no_access.get(key, (0.0, ""))
        if until > time.monotonic() and not label.startswith(_NOT_FOR_SUBS):
            cause: Exception = LLMAccessError(why)
        else:
            try:
                out = self._chat_llm(label, system, user, model=model, vision=vision, vision_models=vision_models,
                                     on_route=on_route)
                _no_access.pop(key, None)
                return out
            except Exception as exc:
                # 429 после всех повторов — тоже сюда: так сервис отвечает и на пустой счёт
                refused = isinstance(exc, (LLMAccessError, LLMQuotaError)) or getattr(exc, "status_code", None) == 429
                if not refused or label.startswith(_NOT_FOR_SUBS):
                    raise
                cause = exc
        return self._by_subs(label, system, user, vision=vision, cause=cause, on_route=on_route)

    def _by_subs(self, label: str, system: str, user, *, vision: bool, cause: Exception | None = None,
                 on_route: Callable[[tuple[str, str]], None] | None = None, models: list[str] | None = None) -> str:
        """models — служебная работа поручена Codex: его модели по порядку, потом Claude. Иначе замена сервиса по ключу."""
        import base64

        from engine.core import switches
        from engine.rewrite.engines import RewriteError, note_limit, run_sub, sub_available

        text, images = user, None
        if vision:
            text = "\n".join(p["text"] for p in user if p.get("type") == "text")
            urls = [p["image_url"]["url"] for p in user if p.get("type") == "image_url"]
            images = [(base64.b64decode(u.split(",", 1)[1]), "png" if "image/png" in u[:30] else "jpg") for u in urls]
        prompt = f"{system}\n\n=====\n\n{text}"
        from engine.slides import llm_models

        effort = ""
        if models:
            effort = llm_models.reasoning_for(label, vision=vision) or "medium"
            tries = [("codex", m) for m in models] + [("claude_code", _sub_model("claude_code", label, vision))]
        else:
            tries = [(e, _sub_model(e, label, vision)) for e in switches.SUB_ORDER]
        for engine, use in tries:
            if not sub_available(engine):
                continue
            t0, spent = time.monotonic(), {}
            try:
                with _SUB_SLOTS:
                    out = run_sub(engine, prompt, model=use, cancel=self._sub_cancel, timeout=10 * 60, images=images,
                                  effort=effort if engine == "codex" else "", on_usage=spent.update)
            except RewriteError as exc:
                note_limit(engine, exc)
                cause = exc
                log(f"LLM [{label}]: {switches.name(engine)} не ответил ({str(exc)[:160]})")
                continue
            log(f"LLM OK  [{label}] ({int((time.monotonic() - t0) * 1000)} ms) {switches.name(engine)} {use} out_chars={len(out)}"
                + (f" tokens in={spent.get('input_tokens', 0)} (кеш {spent.get('cached_input_tokens', 0)})"
                   f" out={spent.get('output_tokens', 0)} (размышл. {spent.get('reasoning_output_tokens', 0)})" if spent else ""))
            if spent:
                usage.record(label, int(spent.get("input_tokens") or 0), int(spent.get("cached_input_tokens") or 0),
                             int(spent.get("output_tokens") or 0))
            key = (self.base_url, self.api_key)
            if (not models or engine != "codex") and _no_access.get(key, (0.0, ""))[0] <= time.monotonic():
                _no_access[key] = (time.monotonic() + NO_ACCESS_SEC, str(cause or "лимит или вход"))
                switches.report("служебные запросы", "codex" if models else "llm", engine,
                                str(cause or "Codex недоступен: лимит подписки или нет входа"))
            if on_route is not None:
                on_route((use, llm_models.reasoning_for(label, vision=vision)) if engine == "codex" and models else (engine, use))
            return out.strip()
        if label.startswith("judge"):  # кадры — локально, как при любом перебое сервиса
            _report_clip(label)
            raise LLMUnavailable("Нейросети недоступны — кадры оцениваю локально (CLIP)") from cause
        if models:  # «временно недоступны» — очередь сама повторит задачу позже
            raise LLMUnavailable("Codex и Claude временно недоступны (лимит подписки или нет входа)"
                                 + (f": {str(cause)[:200]}" if cause else "")) from cause
        raise cause

    def _chat_llm(self, label: str, system: str, user, *, model: str | None, vision: bool,
                  vision_models: tuple[str, ...] | None = None,
                  on_route: Callable[[tuple[str, str]], None] | None = None) -> str:
        """Запрос с переходом по моделям: модель недоступна / не понимает картинки — следующая по цене;
        сервис перегружен — пробуем другие модели по кругу, между кругами ждём (не дольше busy_wait)."""
        from engine.slides import llm_models

        tag = "LLM VISION" if vision else "LLM"
        if service_down():
            if vision:
                _report_clip(label)
                raise LLMUnavailable("Сервис LLM недоступен — кадры оцениваю локально (CLIP)")
            raise LLMUnavailable("Нет связи со встроенной нейросетью — сервис временно недоступен")
        busy_wait = self.busy_wait
        connect_fails = 0
        models = list(vision_models) if vision_models else self.chain(label, model, vision=vision)
        models = _busy_last(self.base_url, models)
        # простым задачам глубокие размышления не нужны: ответ (в 5 раз дороже входа) короче, качество то же
        extra: dict = {}
        if llm_models.reasoning_for(label, vision=vision) and self._reasoning_ok:
            extra["reasoning_effort"] = llm_models.reasoning_for(label, vision=vision)
        idx = 0
        use_model = models[0]
        t0 = time.monotonic()
        last_exc: BaseException | None = None
        resp = None
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            if self._http.is_closed:
                raise CancelledError("Остановлено пользователем")
            try:
                resp = self._create(use_model, [{"role": "system", "content": system},
                                                 {"role": "user", "content": user}], extra)
                break
            except CancelledError:
                raise
            except Exception as exc:
                last_exc = exc
                ms = int((time.monotonic() - t0) * 1000)
                if self._http.is_closed:
                    raise CancelledError("Остановлено пользователем") from exc
                if self._stream_ok and (_param_unsupported(exc, "stream") or _param_unsupported(exc, "stream_options")):
                    log(f"{tag} [{label}]: потоковый ответ не поддерживается — обычный запрос")
                    self._stream_ok = False
                    continue
                if extra and _param_unsupported(exc, "reasoning"):
                    # сервис/модель не знает этот параметр — без него (и дальше в этом клиенте тоже)
                    log(f"{tag} [{label}]: reasoning_effort не поддерживается — запрос без него")
                    extra.clear()
                    self._reasoning_ok = False
                    continue
                if (_model_rejected(exc) or (vision and _image_unsupported(exc))) and len(models) > 1:
                    # модели нет у сервиса / не понимает картинки — дальше её не пробуем
                    why = "не понимает картинки" if vision and _image_unsupported(exc) else "недоступна у сервиса"
                    models.remove(use_model)
                    _rejected[(self.base_url, use_model)] = time.monotonic() + REJECT_SEC
                    idx = idx % len(models)
                    log(f"{tag} [{label}]: модель {use_model} {why} — беру {models[idx]}")
                    from engine.core import switches

                    switches.report(f"запрос «{label}»", use_model, models[idx], f"модель {why}")
                    use_model = models[idx]
                    continue
                if _key_refused(exc) or _model_rejected(exc):
                    # отказан ключ или отказали все модели подряд — дело в сервисе/ключе, а не в моделях: отказы забываем,
                    # следующая попытка снова начнёт с самой дешёвой
                    for k in [k for k in _rejected if k[0] == self.base_url]:
                        _rejected.pop(k, None)
                    log(f"{tag} ERR [{label}] ({ms} ms): {_exc_chain(exc)}")
                    raise LLMAccessError(_access_message(self.base_url, exc)) from exc
                busy = _overloaded(exc)
                connect_fails = connect_fails + 1 if _connect_failure(exc) else 0
                if connect_fails >= CONNECT_FAILS_DOWN:
                    log(f"{tag} ERR [{label}] ({ms} ms): {_exc_chain(exc)}")
                    _mark_down(str(exc))
                    if vision:
                        _report_clip(label)
                        raise LLMUnavailable("Сервис LLM недоступен — кадры оцениваю локально (CLIP)") from exc
                    raise
                # кадр не стоит долгих повторов: проверке картинки — не дольше busy_wait при любом сбое
                if not _is_transient(exc) or ((busy or vision) and ms / 1000 >= busy_wait) \
                        or (not busy and attempt >= _CHAT_ATTEMPTS):
                    log(f"{tag} ERR [{label}] ({ms} ms): {_exc_chain(exc)}")
                    if _quota_exceeded(exc):
                        host = self.base_url.split("//")[-1].split("/")[0]
                        raise LLMQuotaError(
                            f"У ключа LLM закончилась квота или деньги ({host}). Пополни баланс или подними лимит "
                            "у сервиса (или поставь другой ключ в Настройки → LLM), потом нажми «Продолжить» — "
                            "ролик продолжится с того же места."
                        ) from exc
                    if busy:
                        raise _busy_error(busy_wait) from exc
                    raise
                if busy and len(models) > 1:
                    # перегружена — сразу следующая по цене; прошли круг — пауза и снова с самой дешёвой
                    _mark_busy(self.base_url, use_model)
                    idx += 1
                    if idx < len(models):
                        use_model = models[idx]
                        log(f"{tag} [{label}]: {models[idx - 1]} перегружена — пробую {use_model}")
                        from engine.core import switches

                        switches.report(f"запрос «{label}»", models[idx - 1], use_model, "модель перегружена")
                        continue
                    idx, use_model = 0, models[0]
                if busy:
                    delay = 60 if attempt > 8 else 30
                    log(f"{tag} RETRY [{label}]: сервис LLM перегружен — жду {delay} с (жду не дольше {busy_wait // 60:.0f} мин)")
                else:
                    delay = _retry_delay(exc, attempt)
                    log(f"{tag} RETRY [{label}] {attempt}/{_CHAT_ATTEMPTS} ({ms} ms); sleep {delay}s")
                self._sleep(delay)
        else:
            assert last_exc is not None
            raise last_exc

        assert resp is not None
        content = resp.choices[0].message.content
        ms = int((time.monotonic() - t0) * 1000)
        if not content or not content.strip():
            log(f"{tag} ERR [{label}] ({ms} ms): пустой ответ")
            raise RuntimeError(f"Пустой ответ модели {use_model}")
        log(f"{tag} OK  [{label}] ({ms} ms) model={use_model} out_chars={len(content)}{_usage_line(resp, label)}")
        _mark_up()
        if getattr(resp, "usage", None) is not None:
            llm_models.note_spent(use_model, resp.usage.prompt_tokens, resp.usage.completion_tokens)
        if on_route is not None:
            on_route((use_model, extra.get("reasoning_effort", "")))
        return content.strip()

    def _create(self, model: str, messages: list, extra: dict):
        """Один запрос к сервису. Потоком (если сервис умеет) — собираем ответ из кусков; → объект с
        .choices[0].message.content и .usage, как у обычного ответа."""
        if not self._stream_ok:
            return self.client.chat.completions.create(model=model, messages=messages, **extra)
        from openai import Stream

        # сервис не принимает потоковый режим (400 про stream) — _chat переключит клиент на обычные запросы
        stream = self.client.chat.completions.create(model=model, messages=messages, stream=True,
                                                     stream_options={"include_usage": True}, **extra)
        if not isinstance(stream, Stream):
            return stream  # уже целый ответ
        if "event-stream" not in stream.response.headers.get("content-type", "event-stream"):
            # сервис поток не включил и ответил обычным JSON — разбираем как обычный ответ
            from openai.types.chat import ChatCompletion

            stream.response.read()
            return ChatCompletion.model_validate(stream.response.json())
        parts: list[str] = []
        usage = None
        try:
            for chunk in stream:
                if self._http.is_closed:
                    raise CancelledError("Остановлено пользователем")
                if getattr(chunk, "usage", None):
                    usage = chunk.usage
                for choice in chunk.choices or []:
                    piece = getattr(choice.delta, "content", None) if choice.delta else None
                    if piece:
                        parts.append(piece)
        finally:
            try:
                stream.close()
            except Exception:
                pass
        if not parts and usage is None:
            # из потока ничего не пришло — сервис потоковый режим не поддерживает (ответил обычным JSON):
            # дальше в этом клиенте — обычные запросы
            log("LLM: потоковый ответ пуст — сервис его не поддерживает, перехожу на обычные запросы")
            self._stream_ok = False
            return self.client.chat.completions.create(model=model, messages=messages, **extra)
        return _Streamed("".join(parts), usage)
