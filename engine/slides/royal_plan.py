"""Подписка RoyalTechno: сколько генераций осталось по тарифу (на сегодня / на период).

Только для сведения: показать остаток в программе, предупредить при запуске, что лимита может
не хватить, и объяснить ошибку, когда лимит кончился. Сама генерация от этого не меняется.

Данные — GET /v1/account того же ключа (пробных генераций нет):
  plans:   [{plan_id, name, family, expires_at, days_left}]
  daily:   [{kind, label, limit, used_today, remaining_today, reset_at}]
  allowances: лимиты на период (месяц) — поля разбираем гибко (limit/remaining/used)
"""

from __future__ import annotations

import os
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

CACHE_SEC = 60.0
# «мало осталось» — подсветка: не больше 10% лимита или 25 генераций
LOW_SHARE = 0.10
LOW_MIN = 25
# подписка кончается — предупреждать за столько дней
PLAN_DAYS_WARN = 3
# семейство моделей картинок (обложки и AI-кадры — Nano Banana)
IMAGE_FAMILY = "nano_banana"

_lock = threading.Lock()
_cache: dict[str, tuple[float, "PlanStatus"]] = {}


@dataclass
class Quota:
    kind: str
    label: str
    period: str  # day | month
    limit: int
    used: int
    remaining: int
    reset_at: str = ""  # ISO UTC

    @property
    def level(self) -> str:
        if self.remaining <= 0:
            return "out"
        if self.remaining <= max(LOW_MIN, self.limit * LOW_SHARE):
            return "low"
        return "ok"

    def reset_local(self) -> str:
        """Когда лимит обновится — по часам этого компьютера («00:00», «15 янв 00:00»)."""
        try:
            t = datetime.fromisoformat(self.reset_at.replace("Z", "+00:00")).astimezone()
        except (ValueError, AttributeError):
            return ""
        soon = (t - datetime.now().astimezone()).total_seconds() < 24 * 3600
        return t.strftime("%H:%M") if soon else t.strftime("%d.%m %H:%M")

    def phrase(self) -> str:
        """«500 из 500 на сегодня» / «1200 из 15000 до конца периода»."""
        when = "на сегодня" if self.period == "day" else "до конца периода"
        return f"{self.remaining} из {self.limit} {when}"


@dataclass
class PlanStatus:
    ok: bool = False
    error: str = ""
    balance_cents: int = 0
    plans: list[dict] = field(default_factory=list)  # name, family, days_left, expires_at
    quotas: list[Quota] = field(default_factory=list)
    unlimited: list[str] = field(default_factory=list)
    checked_at: float = 0.0

    def quota(self, family: str = IMAGE_FAMILY) -> Quota | None:
        """Самый тесный лимит семейства (дневной или на период) — его и показываем."""
        mine = [q for q in self.quotas if q.kind.startswith(family)]
        return min(mine, key=lambda q: q.remaining) if mine else None

    def plan(self, family: str = IMAGE_FAMILY) -> dict | None:
        return next((p for p in self.plans if str(p.get("family") or "").startswith(family)), None)

    def exhausted(self) -> list[Quota]:
        return [q for q in self.quotas if q.remaining <= 0]

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        q = self.quota()
        p = self.plan()
        out["quotas"] = [{**asdict(x), "level": x.level, "reset_local": x.reset_local()} for x in self.quotas]
        out["image"] = ({**asdict(q), "level": q.level, "reset_local": q.reset_local(), "plan": (p or {}).get("name", ""),
                         "days_left": (p or {}).get("days_left")} if q else None)
        out["level"] = level(self)
        out["text"] = summary(self)
        out["warnings"] = warnings(self)
        return out


def _int(v: Any, default: int = 0) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def parse(acc: dict) -> PlanStatus:
    """Ответ /v1/account → PlanStatus. Незнакомые поля не ломают разбор."""
    st = PlanStatus(ok=True, checked_at=time.time())
    st.balance_cents = _int(acc.get("balance_usd_cents"))
    for p in acc.get("plans") or []:
        if isinstance(p, dict):
            st.plans.append({"name": str(p.get("name") or p.get("plan_id") or ""), "family": str(p.get("family") or ""),
                             "days_left": p.get("days_left"), "expires_at": str(p.get("expires_at") or "")})
    for d in acc.get("daily") or []:
        if not isinstance(d, dict):
            continue
        limit = _int(d.get("limit"))
        used = _int(d.get("used_today", d.get("used")))
        rem = _int(d.get("remaining_today", d.get("remaining")), max(0, limit - used))
        st.quotas.append(Quota(str(d.get("kind") or ""), str(d.get("label") or d.get("kind") or ""), "day",
                               limit, used, rem, str(d.get("reset_at") or "")))
    for a in acc.get("allowances") or []:
        if not isinstance(a, dict):
            continue
        limit = _int(a.get("limit", a.get("total", a.get("granted"))))
        used = _int(a.get("used", a.get("used_total")))
        rem = _int(a.get("remaining", a.get("left")), max(0, limit - used))
        if not limit and not rem:
            continue
        st.quotas.append(Quota(str(a.get("kind") or a.get("family") or ""), str(a.get("label") or a.get("kind") or ""),
                               "month", limit, used, rem, str(a.get("reset_at") or a.get("expires_at") or "")))
    for u in acc.get("unlimited") or []:
        st.unlimited.append(str(u.get("label") or u.get("kind")) if isinstance(u, dict) else str(u))
    return st


def level(st: PlanStatus) -> str:
    """Цвет подсказки: none (подписки нет) | ok | low | out | error."""
    if not st.ok:
        return "error"
    q = st.quota()
    if not q:
        return "none"
    p = st.plan()
    days = (p or {}).get("days_left")
    if q.level == "ok" and isinstance(days, int) and days <= PLAN_DAYS_WARN:
        return "low"
    return q.level


def summary(st: PlanStatus) -> str:
    """Одна строка: «Nano Banana 500: осталось 480 из 500 на сегодня, подписка ещё 29 дн.»."""
    if not st.ok:
        return f"RoyalTechno: лимиты не узнать ({st.error})" if st.error else ""
    q = st.quota()
    if not q:
        return f"RoyalTechno: подписки нет, баланс ${st.balance_cents / 100:.2f}"
    p = st.plan() or {}
    name = p.get("name") or q.label
    tail = f", подписка ещё {p['days_left']} дн." if isinstance(p.get("days_left"), int) else ""
    return f"{name}: осталось {q.phrase()}{tail}"


def warnings(st: PlanStatus) -> list[str]:
    """Что подсветить: лимит кончился / мало осталось / подписка скоро кончится."""
    out: list[str] = []
    if not st.ok:
        return out
    bal = f"${st.balance_cents / 100:.2f}"
    for q in st.quotas:
        when = f", обновится в {q.reset_local()}" if q.reset_local() else ""
        if q.level == "out":
            what = "на сегодня" if q.period == "day" else "на период"
            out.append(f"Лимит подписки RoyalTechno ({q.label}) {what} исчерпан: {q.used} из {q.limit}{when}. "
                       f"Дальше генерации идут с баланса ({bal}).")
        elif q.level == "low":
            out.append(f"Лимит подписки RoyalTechno ({q.label}) почти кончился: осталось {q.phrase()}{when}.")
    for p in st.plans:
        days = p.get("days_left")
        if isinstance(days, int) and days <= PLAN_DAYS_WARN:
            out.append(f"Подписка RoyalTechno «{p['name']}» кончается через {days} дн. — продли в боте.")
    return out


def limit_error(st: PlanStatus) -> str:
    """Текст ошибки, когда генерацию не приняли из-за кончившегося лимита (пусто — дело не в лимите)."""
    gone = [q for q in st.exhausted() if q.kind.startswith(IMAGE_FAMILY)] or st.exhausted()
    if not gone:
        return ""
    q = gone[0]
    what = "на сегодня" if q.period == "day" else "на период"
    when = f", обновится в {q.reset_local()}" if q.reset_local() else ""
    return (f"лимит подписки RoyalTechno ({q.label}) {what} исчерпан: {q.used} из {q.limit}{when}; "
            f"сверх лимита — с баланса, а там ${st.balance_cents / 100:.2f}")


def status(api_key: str, *, fresh: bool = False, timeout: float = 10.0) -> PlanStatus:
    """Лимиты ключа (кэш CACHE_SEC). Без связи — ok=False с причиной; генерацию это не останавливает."""
    key = (api_key or "").strip()
    if not key:
        return PlanStatus(error="нет ключа")
    if os.environ.get("STORY_VIDEO_ROYAL_OFFLINE"):  # тесты в сеть не ходят
        return PlanStatus(error="нет связи")
    with _lock:
        hit = _cache.get(key)
        if hit and not fresh and time.monotonic() - hit[0] < CACHE_SEC:
            return hit[1]
    from engine.slides.ai_gen import RoyalClient

    client = RoyalClient(key)
    try:
        import httpx

        client._http.timeout = httpx.Timeout(timeout)
        st = parse(client.account())
    except Exception as exc:  # noqa: BLE001 — сведения необязательны
        st = PlanStatus(error=str(exc)[:160] or type(exc).__name__)
    finally:
        client.close()
    with _lock:
        _cache[key] = (time.monotonic(), st)
    return st


def forget() -> None:
    """Сбросить кэш (после генераций — цифры поменялись)."""
    with _lock:
        _cache.clear()
