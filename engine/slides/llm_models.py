"""Какую модель LLM брать: самая дешёвая по живому прайсу сервиса и своему реальному расходу, недоступна — следующая по цене.

Два уровня задач:
- light — простая работа (поисковые запросы кадров, главы, переводы): самая дешёвая модель вообще;
- smart — где важна точность (судья по картинкам, проверка рерайта, сам рерайт, факты темы):
  самая дешёвая из «полных» моделей (не облегчённых luna/mini/nano). Проверено на кадрах и тексте:
  облегчённая путает страны на картинках и не видит путаницу имён в рассказе.

Прайс — GET <сервис>/api/pricing по ключу (у dindindon свой список для ключа), иначе список моделей
/v1/models в порядке известных цен, иначе встроенный прайс. Кеш — 6 часов (память + data/llm_pricing.json).
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from engine.core.config import DATA_DIR
from engine.core.logutil import log

# прайс dindindon на 25.10.2026, кредиты за 1M токенов: (модель, вход, выход)
FALLBACK_PRICES: list[tuple[str, float, float]] = [
    ("gpt-6-luna", 80, 400),
    ("gpt-5.6-luna", 160, 960),
    ("gpt-6.1-sol", 400, 2000),
    ("gpt-6-sol", 400, 2000),
    ("gpt-5.6-terra", 400, 2400),
    ("gpt-5.6-sol", 1000, 6000),
    ("gpt-5.5", 1000, 6000),
    ("gpt-6-astra", 2000, 10000),
]
LIGHT_MARKERS = ("luna", "mini", "nano", "lite", "flash")
# не текстовые модели в общем списке сервиса
_NOT_TEXT = ("image", "tts", "whisper", "embedding", "dall-e", "sora", "veo", "transcribe", "eleven", "voxtral")
# задачи, где нужна точность; остальные — light
SMART_LABELS = ("judge", "rewrite_", "theme_context", "story_context", "stars_cast", "ai_prompts", "niche_similar",
                "niche_verify", "niche_competition", "cover_title", "cover_natural", "cover_fresh_text",
                "cover_strength", "cover_no_hedge", "rewrite_length")
# простые задачи: меньше скрытых размышлений (−20…40% токенов ответа). Проверено на запросах кадров
# и главах — ответы те же; «none» не берём: у части моделей с ним ответ странно долгий
LIGHT_REASONING = "low"
# короткие ответы, где глубокие размышления не нужны. Проверка рерайта сюда больше НЕ входит (решение владельца
# 10.12.2026): с урезанными размышлениями (65 токенов на 7,5 тыс. слов) она пропустила «в графе» и поставила 9/10
# хуку слабее донора. Теперь она думает в полную силу и читает текст частями (review.REVIEW_PART_WORDS).
LOW_REASONING_LABELS: tuple[str, ...] = ()


# оценка кадров листом (коллаж, надпись, водяной знак, не тот человек): ответ — короткий JSON, глубокие размышления не нужны
LOW_REASONING_VISION = ("judge_pool",)


# проверка кадров под фразу: кроме начала ролика (метка «judge_7_hook» — там глубокие размышления остаются).
# Замер 05.12 на 60 кадрах: решения совпали 59 из 60, чужие кадры отвергнуты 20/20, размышлений −60%
_LOW_VISION_BEAT = re.compile(r"judge_\d+")


# кадры пула проверяет дешёвая модель; контроль качества — engine/slides/judge_audit.py (расходятся — умная)
LIGHT_VISION = ("judge_pool",)


def vision_tier(label: str) -> str:
    if label.startswith(LIGHT_VISION):
        from engine.slides import judge_audit

        if judge_audit.use_light():
            return "light"
    return "smart"


def reasoning_for(label: str, vision: bool = False) -> str:
    """Какое усилие размышлений просить у встроенной нейросети: «low» — простым задачам и коротким ответам."""
    if vision:
        low = label.startswith(LOW_REASONING_VISION) or _LOW_VISION_BEAT.fullmatch(label)
        return LIGHT_REASONING if low else ""
    return LIGHT_REASONING if tier_of(label) == "light" or label.startswith(LOW_REASONING_LABELS) else ""
# у нас в запросе текста в десятки раз больше, чем в ответе — цена входа важнее
OUTPUT_WEIGHT = 0.1
CACHE_SEC = 6 * 3600
CACHE_FILE = DATA_DIR / "llm_pricing.json"
# Сколько модель отвечает на самом деле (со скрытыми размышлениями): {модель: [вход, ответ]}. По прайсу glm-5.4 дешевле
# gpt-6.1-terra, но на тех же проверках писала в 10–20 раз больше и обходилась дороже (журнал 24–28.12.2026)
SPENT_FILE = Path(os.environ.get("STORY_VIDEO_LLM_SPENT_FILE") or DATA_DIR / "llm_spent.json")
SPENT_ENOUGH = 50_000  # входных токенов: меньше — судить рано, считаем по OUTPUT_WEIGHT
SPENT_KEEP = 2_000_000  # больше — старое наполовину забываем: модели меняются

_lock = threading.Lock()
_memory: dict[str, tuple[float, list[dict]]] = {}


def tier_of(label: str) -> str:
    return "smart" if label.startswith(SMART_LABELS) else "light"


def is_light(model: str) -> bool:
    return any(m in model.lower() for m in LIGHT_MARKERS)


_spent: dict[str, list[int]] | None = None


def _spent_all() -> dict[str, list[int]]:
    global _spent
    if _spent is None:
        try:
            _spent = {str(m): [int(v[0]), int(v[1])] for m, v in json.loads(SPENT_FILE.read_text(encoding="utf-8")).items()}
        except (OSError, ValueError, TypeError, AttributeError, IndexError, KeyError):
            _spent = {}
    return _spent


def note_spent(model: str, tokens_in: int, tokens_out: int) -> None:
    """Ответ получен: запомнить, сколько модель потратила на вход и ответ."""
    if os.environ.get("STORY_VIDEO_LLM_OFFLINE") or not tokens_in:
        return
    with _lock:
        row = _spent_all().setdefault(model, [0, 0])
        row[0] += int(tokens_in)
        row[1] += int(tokens_out or 0)
        if row[0] > SPENT_KEEP:
            row[:] = [row[0] // 2, row[1] // 2]
        try:
            tmp = SPENT_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(_spent), encoding="utf-8")
            tmp.replace(SPENT_FILE)
        except OSError:
            pass


def _cost(item: dict) -> tuple[float, float]:
    """Во что модель обходится на деле: цена входа + цена ответа × сколько она обычно отвечает на токен входа."""
    seen_in, seen_out = _spent_all().get(str(item["model"]), (0, 0))
    weight = seen_out / seen_in if seen_in >= SPENT_ENOUGH else OUTPUT_WEIGHT
    # при равной цене — у кого дешевле кеш (повторяющиеся инструкции в запросах)
    return float(item["input"]) + float(item["output"]) * weight, float(item.get("cache") or 0)


def _origin(base_url: str) -> str:
    parts = urlsplit(base_url)
    return f"{parts.scheme}://{parts.netloc}"


def _fetch(base_url: str, api_key: str) -> list[dict]:
    """[{model, input, output}] — только текстовые модели. Пусто — сервис ничего не сказал."""
    headers = {"Authorization": f"Bearer {api_key.strip()}"}
    known = {m: (i, o) for m, i, o in FALLBACK_PRICES}
    with httpx.Client(timeout=httpx.Timeout(15.0, connect=8.0), trust_env=False, follow_redirects=True) as http:
        try:
            resp = http.get(f"{_origin(base_url)}/api/pricing", headers=headers)
            if resp.status_code == 200:
                items = [
                    {"model": str(it["model"]), "input": float(it["input_credits"]), "output": float(it["output_credits"]),
                     "cache": float(it.get("cache_credits") or 0)}
                    for it in (resp.json().get("items") or [])
                    if it.get("input_credits") is not None and it.get("output_credits") is not None
                    and not any(x in str(it.get("model")).lower() for x in _NOT_TEXT)
                ]
                if items:
                    return items
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
            pass
        try:
            resp = http.get(f"{base_url.rstrip('/')}/models", headers=headers)
            ids = [str(m.get("id") or "") for m in (resp.json().get("data") or [])] if resp.status_code == 200 else []
        except (httpx.HTTPError, ValueError, AttributeError):
            ids = []
    ids = [i for i in ids if i and not any(x in i.lower() for x in _NOT_TEXT)]
    # цен нет — известные по встроенному прайсу, незнакомые после них
    return [{"model": i, "input": known.get(i, (1e6, 1e6))[0], "output": known.get(i, (1e6, 1e6))[1]} for i in ids]


def _read_file(key: str) -> tuple[float, list[dict]] | None:
    try:
        raw = json.loads(CACHE_FILE.read_text(encoding="utf-8")).get(key)
        return float(raw["at"]), list(raw["items"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def _write_file(key: str, items: list[dict]) -> None:
    try:
        data = json.loads(CACHE_FILE.read_text(encoding="utf-8")) if CACHE_FILE.is_file() else {}
    except (OSError, ValueError):
        data = {}
    data[key] = {"at": time.time(), "items": items}
    try:
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        CACHE_FILE.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def pricing(base_url: str, api_key: str, *, refresh: bool = False) -> list[dict]:
    """Текстовые модели сервиса с ценами, от дешёвых к дорогим."""
    if os.environ.get("STORY_VIDEO_LLM_OFFLINE"):  # тесты: без сети и без записи в data/
        return sorted(({"model": m, "input": i, "output": o} for m, i, o in FALLBACK_PRICES), key=_cost)
    key = f"{_origin(base_url)}|{api_key.strip()[-6:]}"
    with _lock:
        now = time.time()
        cached = _memory.get(key) or _read_file(key)
        if cached and not refresh and now - cached[0] < CACHE_SEC and cached[1]:
            _memory[key] = cached
            return cached[1]
        items = _fetch(base_url, api_key) if api_key.strip() else []
        if items:
            items.sort(key=_cost)
            _memory[key] = (now, items)
            _write_file(key, items)
            log("LLM: модели по цене — " + ", ".join(i["model"] for i in items))
            return items
        if cached and cached[1]:
            return cached[1]  # сервис не ответил — прошлый прайс лучше встроенного
    return sorted(({"model": m, "input": i, "output": o} for m, i, o in FALLBACK_PRICES), key=_cost)


# служебная работа через подписку ChatGPT (llm_client.SUBS_BASE): простое — лёгкая, точное — из настроек
CODEX_LIGHT = "gpt-6-luna"
# поток кадров. Замер 29.12.2026 на 24 кадрах: с gpt-6.2-sol совпала 24 из 24, gpt-6-luna — 18 из 24
CODEX_FRAMES = "gpt-6.1-terra"
CODEX_SHEET = 12  # кадров на листе: решения те же, что по 6, а запросов вдвое меньше
CODEX_SMART = ("gpt-6.2-sol", "gpt-6.1-terra")


def codex_chain(tier: str) -> list[str]:
    from engine.core.config import load_config

    own = str(load_config().get("codex_model") or "").strip()
    smart = list(dict.fromkeys(m for m in (own, *CODEX_SMART) if m))[:2]
    return smart if tier == "smart" else list(dict.fromkeys((CODEX_LIGHT, smart[0])))


def chain(base_url: str, api_key: str, tier: str = "light") -> list[str]:
    """Порядок моделей для задачи: первая — основная, дальше — запасные по цене."""
    if base_url.startswith("codex:"):
        return codex_chain(tier)
    models = [i["model"] for i in sorted(pricing(base_url, api_key), key=_cost)]
    if tier == "smart":
        full = [m for m in models if not is_light(m)]
        return full + [m for m in models if is_light(m)] if full else models
    return models
