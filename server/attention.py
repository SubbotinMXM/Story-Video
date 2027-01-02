"""«Требует внимания»: проблемы, которые висят, пока их не решат, — итоги работы закрыли и забыли, а список остаётся.

Запись открывается и закрывается сама по итогам задач (observe): ролик не выложен → задачу продолжили и он вышел;
обложка не встала → «Доделать ролик» её поставил; в профиль не войти → аналитика его снова прочитала. Что исправили
мимо программы (в Studio) — закрывает человек («Решено», с отметкой кто и когда).

Краткие сбои сюда не попадают: очередь повторяет их сама, и запись появится, только если повторы кончились.
Накопилось LIMIT нерешённых проблем с роликами (по всем каналам вместе: с десятью каналами лимит «на канал» пропустил бы
тридцать) — новая генерация не запускается (blocked), пока их не исправят; обойти нельзя. Всё, что уже в очереди,
доделывается, исправления, обложки и выкладка готовых роликов работают. Сеть, VPN, AdsPower, лимиты YouTube и профили без
доступа (EXTERNAL) видны в списке, но запуск не держат: ролик в них не виноват.
"""

from __future__ import annotations

import getpass
import json
import os
import threading
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from engine.core.config import DATA_DIR
from engine.core.logutil import log

LIMIT = 3  # столько нерешённых проблем с роликами — новые не ставим
URGENT_SEC = 24 * 3600  # до выхода ролика без обложки осталось меньше — срочно
STALE_SEC = 36 * 3600  # профиль не открывается дольше (две утренние аналитики подряд) — это уже не краткий сбой
KEEP_CLOSED_DAYS = 30

# задачи, которые делают ролик: упали — ролика на канале не будет
MAKE_KINDS = frozenset({"rewrite", "broll", "slides_full", "slides_resume", "slides_voice", "slides_media", "slides_render"})
NEW_KINDS = frozenset({"rewrite", "broll", "slides_full", "slides_voice"})  # новая генерация; остальное — доделка начатого
EXTERNAL = frozenset({"net", "ytdl", "adspower", "busy", "limit"})  # сбой связи или чужого сервиса, а не ролика (report.diagnose)

_FILE = (Path(os.environ["STORY_VIDEO_JOBS_FILE"]).with_name("attention.json")
         if os.environ.get("STORY_VIDEO_JOBS_FILE") else DATA_DIR / "attention.json")
_LOCK = threading.RLock()

Names = Callable[[list[str]], list[str]]


# ---------- хранилище ----------


def _load() -> dict[str, Any]:
    try:
        data = json.loads(_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    data = data if isinstance(data, dict) else {}
    data.setdefault("items", {})
    return data


def _save(data: dict[str, Any]) -> None:
    old = time.time() - KEEP_CLOSED_DAYS * 86400
    data["items"] = {k: v for k, v in data["items"].items() if not v.get("closed") or v["closed"] >= old}
    tmp = _FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(_FILE)


def _who() -> str:
    try:
        return getpass.getuser()
    except Exception:  # noqa: BLE001 — имя пользователя Mac узнать не вышло
        return ""


def _open(items: dict[str, Any], pid: str, when: float, **fields: Any) -> None:
    cur = items.get(pid) or {}
    if cur.get("closed") and cur["closed"] >= when:
        return  # решили уже после этой задачи
    opened = when if not cur or cur.get("closed") else cur["opened"]
    items[pid] = {"id": pid, **fields, "opened": opened, "closed": None, "closed_by": ""}


def _close(items: dict[str, Any], pid: str, by: str = "auto", when: float | None = None) -> None:
    cur = items.get(pid)
    if cur and not cur.get("closed"):
        cur.update(closed=when or time.time(), closed_by=by)


# ---------- что случилось ----------


def _diag(text: str) -> dict[str, Any]:
    from server.report import diagnose

    return diagnose(text)


def _cause(what: str, d: dict[str, Any]) -> str:
    if d["tag"] == "other":
        return what  # причина — в тексте ошибки под заголовком
    text = str(d["cause"])
    named = text.startswith(("YouTube", "Google", "AdsPower"))  # имена — с большой буквы
    return f"{what}: {text if named else text[:1].lower() + text[1:]}"


def targets(kind: str, params: dict[str, Any], cfg: dict[str, Any] | None = None) -> list[str]:
    """Каналы («профиль/канал»), на которые в итоге уйдёт ролик этой задачи (пусто — без выкладки)."""
    if kind == "publish":
        return [str(k) for k in params.get("channels") or []]
    if kind not in MAKE_KINDS:
        return []
    section = str(params.get("section") or "broll") if kind == "rewrite" else "broll" if kind == "broll" else "slides"
    cfg = cfg if cfg is not None else params.get("_settings") or {}
    return [str(k) for k in cfg.get(f"{section}_publish_channels") or []] if cfg.get(f"{section}_publish") else []


def _no_cover(params: dict[str, Any], state: dict[str, Any], rec: dict[str, Any]) -> bool:
    """Ролик вышел без обложки, хотя она должна была быть (галочку «делать обложку» сняли — это не проблема)."""
    from engine.publish.materials import COVER_MISSING
    from engine.publish.slides_materials import COVER_FAILED
    from engine.publish.youtube import COVER_NOT_SET
    from server.runners import _redraws_cover

    notes = [str(n) for n in rec.get("notes") or []]
    if any(n.startswith((COVER_NOT_SET, COVER_FAILED)) for n in notes):
        return True
    if not any(n.startswith("без обложки") for n in notes):
        return False
    warned = (state.get("materials") or {}).get("warnings") or []
    return _redraws_cover(params) or any(str(w).startswith(COVER_MISSING) for w in warned)


def _observe_publish(items: dict[str, Any], snap: dict[str, Any], when: float) -> None:
    params, state, job = snap.get("params") or {}, snap.get("state") or {}, str(snap.get("id"))
    records = state.get("channels") or {}
    title = str((state.get("materials") or {}).get("title") or snap.get("title") or "")
    for key in dict.fromkeys([*targets("publish", params), *records]):
        rec = records.get(key) or {}
        status, url = rec.get("status"), str(rec.get("url") or "")
        base = {"channels": [key], "title": str(rec.get("title") or title), "url": url,
                "publish_at": str(rec.get("publish_at") or ""), "job_id": job}
        if status == "done":
            _close(items, f"upload:{job}:{key}", when=when)
            # закрытое не открываем: обложку могли поставить, пока выкладка ещё шла на другие каналы
            if url and f"cover:{url}" not in items and _no_cover(params, state, rec):
                _open(items, f"cover:{url}", when, kind="cover", tag="cover", cause="Ролик выложен без обложки",
                      text="", steps=["Поставьте обложку в YouTube Studio и нажмите «Решено».",
                                      "Готовые варианты лежат в папке «обложки» ролика, новую можно сделать в разделе «Обложки»."],
                      **base)
            if url and f"date:{url}" not in items and any("не вижу запланированной даты" in str(n) for n in rec.get("notes") or []):
                _open(items, f"date:{url}", when, kind="date", tag="date", cause="Studio не показала дату выхода",
                      text="", steps=["Откройте ролик в YouTube Studio, проверьте дату выхода и нажмите «Решено»."], **base)
        elif status != "skipped" and snap.get("status") in ("failed", "done"):
            err = str(rec.get("error") or snap.get("error") or snap.get("message") or "")
            d = _diag(err)
            _open(items, f"upload:{job}:{key}", when, kind="upload", tag=d["tag"], cause=_cause("Ролик не выложен", d), text=err[:400],
                  steps=d["steps"], **base)


def _observe_fix(items: dict[str, Any], snap: dict[str, Any], when: float) -> None:
    params, url = snap.get("params") or {}, str((snap.get("params") or {}).get("url") or "")
    if not params.get("cover") or not url:
        return
    pid = f"cover:{url}"
    if snap.get("status") == "done":
        items.setdefault(pid, {"id": pid, "kind": "cover", "opened": when, "closed": None})
        _close(items, pid, when=when)
    elif snap.get("status") == "failed":
        d, cur = _diag(str(snap.get("error") or "")), items.get(pid) or {}
        _open(items, pid, when, kind="cover", tag="cover", cause=_cause("Ролик без обложки", d),
              text=str(snap.get("error") or "")[:400], steps=d["steps"] or cur.get("steps") or [],
              channels=[str(params.get("channel") or "")], title=cur.get("title") or str(snap.get("title") or ""), url=url,
              publish_at=cur.get("publish_at") or "", job_id=str(snap.get("id")))


def _observe_make(items: dict[str, Any], snap: dict[str, Any], when: float) -> None:
    pid = f"job:{snap.get('id')}"
    if snap.get("status") == "done":
        _close(items, pid, when=when)
    elif snap.get("status") == "failed":
        err = str(snap.get("error") or snap.get("message") or "")
        d = _diag(err)
        _open(items, pid, when, kind="job", tag=d["tag"], cause=_cause("Ролик не собран", d), text=err[:400], steps=d["steps"],
              channels=targets(str(snap.get("kind")), snap.get("params") or {}), title=str(snap.get("title") or ""),
              url="", publish_at="", job_id=str(snap.get("id")))


def _observe_accounts(items: dict[str, Any], when: float) -> None:
    """Профили, которые не читаются: не выполнен вход — сразу; не открывается — если это длится дольше STALE_SEC."""
    from engine.publish import analytics, registry

    stats = analytics.load()
    for entry in registry.load().values():
        pid = f"account:{entry.id}"
        mine = [stats[c.id] for c in entry.channels if c.id in stats and stats[c.id].profile_id == entry.id]
        broken = [s for s in mine if s.error]
        if entry.missing or not broken or len(broken) < len(mine):
            _close(items, pid, when=when)
            continue
        text = broken[0].error
        login = "не выполнен вход" in text.lower()
        if not login and any(when - float(s.synced_at or 0) < STALE_SEC for s in broken):
            continue
        cause = "В профиле не выполнен вход в Google" if login else "YouTube в профиле не открывается"
        steps = ["Откройте профиль в AdsPower и войдите в аккаунт Google."] if login else \
            ["Проверьте прокси профиля в AdsPower: YouTube должен открываться."]
        _open(items, pid, when, kind="account", tag=f"account:{entry.id}", cause=cause, text=text[:400],
              steps=[*steps, "Обновите каналы профиля в «Аналитике» — запись закроется сама."],
              channels=[registry.key(entry.id, c.id) for c in entry.channels], title=entry.label(), url="",
              publish_at="", job_id="")


def _apply(items: dict[str, Any], snap: dict[str, Any]) -> None:
    kind, when = snap.get("kind"), float(snap.get("finished") or 0) or time.time()
    if snap.get("status") not in ("done", "failed"):
        return  # ждёт повтора или остановлена руками
    if kind == "publish":
        _observe_publish(items, snap, when)
    elif kind == "fixvideo":
        _observe_fix(items, snap, when)
    elif kind in MAKE_KINDS:
        _observe_make(items, snap, when)
    elif kind == "analytics" and snap.get("status") == "done":
        _observe_accounts(items, when)


def observe(snap: dict[str, Any]) -> None:
    """Задача закончилась (Job.stored()): открыть или закрыть записи. Учёт не должен ронять саму очередь."""
    try:
        with _LOCK:
            data = _load()
            before = json.dumps(data["items"], sort_keys=True, ensure_ascii=False)
            _apply(data["items"], snap)
            if json.dumps(data["items"], sort_keys=True, ensure_ascii=False) != before:
                _save(data)
    except Exception as exc:  # noqa: BLE001
        log(f"«Требует внимания»: задачу не учёл ({type(exc).__name__}: {str(exc)[:150]})")


def backfill(snaps: list[dict[str, Any]]) -> None:
    """Первый запуск после обновления: список собирается по журналу задач."""
    if _FILE.exists():
        return
    with _LOCK:
        data = _load()
        for snap in sorted(snaps, key=lambda s: float(s.get("finished") or 0)):
            try:
                _apply(data["items"], snap)
            except Exception as exc:  # noqa: BLE001 — одна старая задача не должна мешать остальным
                log(f"«Требует внимания»: старую задачу {snap.get('id')} не учёл ({str(exc)[:120]})")
        _save(data)


def forget_job(job_id: str) -> None:
    """Упавшую задачу убрали из журнала руками — продолжать нечего."""
    with _LOCK:
        data = _load()
        mine = [i for i in data["items"].values() if i.get("job_id") == job_id and i["kind"] in ("job", "upload") and not i.get("closed")]
        for i in mine:
            _close(data["items"], i["id"], by=f"{_who()} — задачу удалили")
        if mine:
            _save(data)


def resolve(problem_id: str) -> bool:
    """«Решено» — исправили мимо программы."""
    with _LOCK:
        data = _load()
        cur = data["items"].get(problem_id)
        if not cur or cur.get("closed"):
            return False
        _close(data["items"], problem_id, by=_who() or "вручную")
        _save(data)
    log(f"«Требует внимания»: отмечено решённым — {cur['cause']}: {cur['title'][:80]}")
    return True


# ---------- показать и проверить ----------


def _hours_left(item: dict[str, Any], now: float) -> float | None:
    try:
        return (datetime.fromisoformat(item["publish_at"]).timestamp() - now) / 3600
    except (KeyError, TypeError, ValueError):
        return None


def _in_work(item: dict[str, Any], jobs: list[dict[str, Any]]) -> str:
    """Чинит ли программа проблему прямо сейчас: running — идёт или вот-вот пойдёт, waiting — ждёт своего повтора."""
    for j in jobs:
        same = j.get("id") == item.get("job_id") or (
            item["kind"] == "cover" and j.get("kind") == "fixvideo" and (j.get("params") or {}).get("url") == item["url"])
        if same and j.get("status") in ("queued", "running"):
            return "waiting" if j.get("status") == "queued" and j.get("retry_at") else "running"
    return ""


def snapshot(jobs: list[dict[str, Any]], names: Names = list) -> dict[str, Any]:
    """Открытые проблемы (срочные первыми) и остановлен ли запуск новых роликов. jobs — Job.public()."""
    now = time.time()
    with _LOCK:
        data = _load()
    resumable = {j["id"] for j in jobs if j.get("resumable")}
    items = []
    for item in data["items"].values():
        if item.get("closed"):
            continue
        work, left = _in_work(item, jobs), _hours_left(item, now)
        urgent = item["kind"] == "cover" and left is not None and left * 3600 <= URGENT_SEC and work != "running"
        counts = item["kind"] != "account" and item.get("tag") not in EXTERNAL
        items.append({**item, "counts": counts, "labels": names(item["channels"]), "work": work, "urgent": urgent, "hours_left": left,
                      "can_fix": not work and item.get("job_id") in resumable})
    items.sort(key=lambda i: (not i["urgent"], bool(i["work"]), -float(i["opened"])))
    count = sum(1 for i in items if i["counts"])  # исправляется — ещё не исправлено
    return {"items": items, "count": count, "limit": LIMIT, "blocked": count >= LIMIT,
            "urgent": sum(1 for i in items if i["urgent"])}


def blocked_text(jobs: list[dict[str, Any]]) -> str:
    """Почему новые ролики не ставятся («» — можно)."""
    now = snapshot(jobs)
    if not now["blocked"]:
        return ""
    return (f"Новые ролики запустить нельзя: не исправлены проблемы с прошлыми ({now['count']}). Откройте «Требует внимания» "
            f"и исправьте их: должно остаться меньше {LIMIT}. Ролики, которые уже в очереди, программа доделает.")
