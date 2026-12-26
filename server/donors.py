"""Каналы-доноры по нашим каналам: привязка старых записей журнала и предупреждение «ролики кончаются».

Наборы «наши каналы ← доноры» берутся из шаблонов запуска и текущих настроек разделов.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from engine.core.config import load_config
from engine.core.logutil import log
from engine.rewrite import channels as ch

SECTIONS = ("broll", "slides")


def _links(text: str) -> list[str]:
    from engine.rewrite.inputs import classify, tokens

    return [u for u in tokens(text) if classify(u) == "channel"]


def setups() -> list[dict[str, Any]]:
    """Что чем кормится: [{name (шаблон; "" — текущие настройки), section, targets: [«профиль/UC…»], donors}].
    Только с выкладкой на каналы и с донорами; повторы одного набора — раз (имя шаблона важнее)."""
    from server import templates as tp

    cfg = load_config()
    sources = [(t["name"], t["section"], tp.merged(cfg, t)) for t in tp.listing()]
    sources += [("", sec, cfg) for sec in SECTIONS]
    out, seen = [], set()
    for name, section, conf in sources:
        if not conf.get(f"{section}_publish"):
            continue
        targets = [c for c in conf.get(f"{section}_publish_channels") or [] if c]
        donors = _links(str((conf.get("rewrite_channels") or {}).get(section) or ""))
        key = (section, tuple(ch.channel_ids(targets)), tuple(sorted(ch._cache_key(u) for u in donors)))
        if targets and donors and key not in seen:
            seen.add(key)
            out.append({"name": name, "section": section, "targets": targets, "donors": donors})
    return out


def _channel_names() -> Callable[[str], str]:
    from engine.publish import registry

    known = {c.id: (c.handle or c.name) for p in registry.load().values() for c in p.channels}
    return lambda cid: known.get(cid) or cid


def low(jobs: dict | None = None) -> list[dict[str, Any]]:
    """Наборы, где подходящих роликов на всех донорах вместе осталось LOW_LEFT или меньше.
    Донора ещё ни разу не читали — сколько там роликов, неизвестно, такой набор не пугаем."""
    names = _channel_names()
    out = []
    for item in setups():
        stock = ch.stock(item["donors"], section=item["section"], targets=item["targets"], jobs=jobs)
        if not stock or any(d["left"] is None for d in stock):
            continue
        left = sum(d["left"] for d in stock)
        if left <= ch.LOW_LEFT:
            out.append({"name": item["name"], "section": item["section"], "left": left,
                        "channels": [names(c) for c in ch.channel_ids(item["targets"])],
                        "donors": [{"url": d["url"], "title": d["title"], "left": d["left"],
                                    "empty": bool(d.get("empty"))} for d in stock]})
    return sorted(out, key=lambda r: r["left"])


def warning(row: dict) -> str:
    who = f"«{row['name']}»" if row["name"] else ", ".join(row["channels"])
    donors = ", ".join(d["title"] + (" — автор скрыл или удалил все ролики" if d.get("empty") else "") for d in row["donors"])
    head = "роликов для рерайта БОЛЬШЕ НЕТ" if not row["left"] else f"роликов для рерайта осталось всего {row['left']}"
    return f"⚠ {who}: {head} (доноры: {donors}). Найди и добавь ещё канал-донор."


def backfill(jobs: list[dict[str, Any]]) -> None:
    """Старые записи журнала не знали, для каких каналов делался ролик. Восстанавливаем один раз: точно — по задачам
    очереди; иначе — по шаблонам с этим донором (всем сразу: лишний раз тот же ролик на канал не выйдет)."""
    exact: dict[str, set[str]] = {}
    for j in jobs:
        p = j.get("params") or {}
        if j.get("kind") == "publish":
            for v in p.get("versions") or [p]:
                vid = ch.video_id(str(v.get("donor_url") or p.get("donor_url") or p.get("source_url") or ""))
                if vid and p.get("channels"):
                    exact.setdefault(vid, set()).update(p["channels"])
        elif j.get("kind") == "rewrite":
            snap = p.get("_settings") or {}
            vid = ch.video_id(str(p.get("url") or ""))
            targets = ch.targets_of(snap, str(p.get("section") or "broll"))
            if vid and targets:
                exact.setdefault(vid, set()).update(targets)
    stats = ch.channel_stats()
    cache = ch.read_json(ch.CACHE_FILE, {}) or {}
    titles = {ch._cache_key(str(r.get("url") or "")): r.get("title") for r in stats.values()}
    titles.update({k: r.get("title") for k, r in cache.items()})
    by_donor: dict[tuple[str, str], set[str]] = {}
    for item in setups():
        for url in item["donors"]:
            title = titles.get(ch._cache_key(url))
            if title:
                by_donor.setdefault((item["section"], title), set()).update(ch.channel_ids(item["targets"]))

    def infer(vid: str, rec: dict) -> list[str]:
        return list(exact.get(vid) or by_donor.get((str(rec.get("section")), str(rec.get("channel")))) or [])

    found = ch.backfill_targets(infer)
    if found:
        log(f"Доноры: журнал переписанного привязан к каналам ({found} записей)")
