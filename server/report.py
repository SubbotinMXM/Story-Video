"""Итоговый отчёт по пачке задач: что сделано, что нет, почему и как исправить.

Пачка — всё, что очередь сделала с прошлого простоя. Когда очередь опустела, из снимков задач собирается отчёт
(build): по каждой задаче — конкретные результаты (на какой канал что выложено, сколько голосований и т. д.),
отдельно — «проблемы». У каждой проблемы есть понятная причина и способ исправить:
  auto   — программа исправит сама (кнопка «Исправить»: продолжить задачу с места падения / принять соавторства);
  wait   — пройдёт само (лимит YouTube, сеть) — сказано, когда;
  manual — нужен человек (вход в Google, пополнить счёт, запустить AdsPower): пошаговая инструкция.
Отчёты хранятся в data/reports.json (последние REPORTS_KEEP, не старше KEEP_DAYS) и показываются окном в приложении.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from engine.core.config import DATA_DIR
from engine.core.logutil import log
from engine.publish.youtube import COVER_NOT_SET

KIND_LABEL = {
    "broll": "Ролик с футажами", "slides_full": "Ролик со слайдами", "slides_resume": "Ролик со слайдами",
    "slides_voice": "Озвучка слайдов", "slides_media": "Подбор кадров", "slides_render": "Рендер слайдов",
    "copies": "Копии с ускорением", "rewrite": "Рерайт текста", "cover": "Обложка", "publish": "Выкладка",
    "comments": "Комментарии", "polls": "Голосования", "niches": "Поиск ниш", "competition": "Конкуренция по языкам", "analytics": "Аналитика",
    "collabs": "Соавторства", "fixvideo": "Доделать ролик", "scan": "Поиск каналов",
}
# тихие задачи: без ошибок отдельного окна не стоят (раз в сутки обновилась аналитика — не событие)
QUIET_KINDS = frozenset({"analytics", "scan", "niches", "competition", "collabs"})
REPORTS_KEEP = 30
KEEP_DAYS = 5
PREVIEW_SIDE = 960  # обложки в итогах: сторона уменьшенной копии

_FILE = (Path(os.environ["STORY_VIDEO_JOBS_FILE"]).with_name("reports.json")
         if os.environ.get("STORY_VIDEO_JOBS_FILE") else DATA_DIR / "reports.json")
_LOCK = threading.Lock()

_ROUTINE_NOTES = ("в заставку и подсказку взял", "комментарии:", "продолжил черновик", "плейлистов на канале")


# ---------- диагностика ----------


def _verify_steps(profile: str) -> list[str]:
    where = f"«{profile}»" if profile else "соавтора"
    return [
        f"Откройте профиль {where} в AdsPower (кнопка Open) — обычное окно браузера, не скрытое.",
        "Когда Google покажет «Verify it's you» — нажмите Next и пройдите проверку (пароль аккаунта). "
        "Программа пароли не вводит — это делает только человек.",
        "Убедитесь, что YouTube Studio открывается без окна проверки, и закройте профиль.",
        "Вернитесь сюда и нажмите «Принять соавторства сейчас» — программа сама примет все ждущие приглашения.",
    ]


def phone_channels(text: str) -> list[str]:
    """Каналы, на которых YouTube просит телефон, из итоговой строки выкладки «✗ Канал @имя (№…): шаг…: …по телефону…»."""
    out: list[str] = []
    for part in (text or "").split("✗ ")[1:]:
        if "подтвердить канал по телефону" not in part.lower():
            continue
        head = part.split(": ", 1)[0].strip()[:140]
        if head and head not in out:
            out.append(head)
    return out


def _phone_steps(text: str) -> list[str]:
    chans = phone_channels(text)
    where = ("Каналы: " + "; ".join(chans) + ".") if chans else "Канал указан в тексте ошибки."
    return [
        f"{where} Повторы сами здесь не помогут — YouTube пустит ролики длиннее 15 минут только после подтверждения номера.",
        "Откройте профиль канала в AdsPower → YouTube Studio → Create → Upload videos (или любой экран «Unlock more on YouTube») "
        "и нажмите Verify: введите номер телефона и код из SMS. Программа телефон не вводит — это делает только человек.",
        "Обновите страницу Studio и убедитесь, что окно «Unlock more on YouTube» больше не появляется. Закройте профиль.",
        "Вернитесь сюда и нажмите «Продолжить» — выкладка повторится только для каналов, где она не вышла.",
    ]


def diagnose(text: str, *, profile: str = "") -> dict[str, Any]:
    """Сырой текст ошибки → {tag, cause, mode, steps}. mode: auto | wait | manual."""
    low = (text or "").lower()

    def out(tag: str, cause: str, mode: str, steps: list[str] | None = None) -> dict[str, Any]:
        return {"tag": tag, "cause": cause, "mode": mode, "steps": steps or []}

    if "не осталось открытых роликов" in low or ("скрыл или удалил ролик" in low and "замены нет" in low):
        return out("donor", "Ролики донора скрыты или удалены автором — переписывать больше нечего", "manual", [
            "Найдите другой канал-донор и впишите его в шаблон: «Источник → Ссылки на каналы».",
            "Запустите шаблон заново. Эту задачу можно удалить.",
            *(["Обложку этого ролика поставьте в YouTube Studio или сделайте в разделе «Обложки»."] if "обложк" in low else [])])
    if "скрыл или удалил ролик" in low:
        return out("gone", "Автор скрыл ролик-донор: перерисовать обложку не с чего", "manual", [
            "Поставьте обложку в YouTube Studio или сделайте её в разделе «Обложки».", "Эту задачу можно удалить."])
    if "проверку портретов" in low:
        return out("portraits", "Лица на готовых вариантах обложки не прошли проверку", "manual", [
            "Посмотрите варианты в папке «обложки» ролика: подходящий поставьте в YouTube Studio.",
            "Не подходит ни один — сделайте новую в разделе «Обложки»."])
    if "подтвердить канал по телефону" in low:
        return out("phone", "YouTube просит подтвердить номер телефона на канале — без этого ролики длиннее 15 минут "
                   "не загрузить", "manual", _phone_steps(text))
    if any(w in low for w in ("verify it", "подтвердить вход", "подтвердите, что это", "выкладка ждёт тебя",
                              "не выполнен вход в google", "подтвердить канал по телефону")):
        return out("verify", "Google просит подтвердить вход в аккаунт (окно «Verify it's you»)", "manual",
                   _verify_steps(profile))
    if "adspower" in low and any(w in low for w in ("не отвечает", "etimedout", "econnrefused", "не запущен", "недоступен")):
        return out("adspower", "AdsPower не запущен или потерял связь с интернетом", "manual", [
            "Запустите приложение AdsPower и убедитесь, что оно вошло в аккаунт и видит интернет.",
            "Вернитесь сюда и нажмите «Исправить» — работа продолжится с того места, где остановилась.",
        ])
    if "занят другим процессом" in low or "помечен занятым" in low or "profile busy" in low:
        return out("busy", "Профиль AdsPower был занят другой работой", "auto")
    if any(w in low for w in ("лимит загрузок", "upload limit", "uploadlimit", "quota", "достигнут лимит", "лимит youtube")):
        return out("limit", "YouTube временно ограничил число загрузок", "wait", [
            "Ничего делать не нужно: очередь сама продолжит, когда лимит снимется."])
    if any(w in low for w in ("insufficient", "недостаточно средств", "не хватает денег", "мало денег", "баланс", "payment required", " 402")):
        return out("money", "На счёте сервиса закончились деньги", "manual", [
            "Пополните баланс сервиса, на котором остановилась работа (название — в тексте ошибки ниже).",
            "Вернитесь сюда и нажмите «Исправить» — задача продолжится."])
    if "unable to download video data" in low or ("http error 403" in low and "forbidden" in low):
        return out("ytdl", "YouTube не отдал файл ролика (ошибка 403) — ограничение с этого адреса или устаревший загрузчик", "wait", [
            "Ничего делать не нужно: программа уже пробовала другие способы скачивания и сама повторит позже.",
            "Если повторы не проходят несколько часов: смените сервер VPN (ограничение привязано к адресу) "
            "или перезапустите Story Video через run.sh — загрузчик yt-dlp обновляется при запуске раз в неделю.",
            "Это не ключ и не настройки: менять ничего в приложении не нужно."])
    if any(w in low for w in ("invalid api key", "unauthorized", "неверный ключ", "нужен ключ", " 401", " 403", "api key")):
        return out("key", "Ключ доступа к сервису не подошёл или не задан", "manual", [
            "Откройте «Настройки» и проверьте ключ сервиса (название — в тексте ошибки ниже).",
            "Сохраните настройки, вернитесь сюда и нажмите «Исправить»."])
    if any(w in low for w in ("нет места", "no space left", "недостаточно места")):
        return out("disk", "На диске не хватило места", "manual", [
            "Освободите место на диске (старые ролики из папок вывода, корзина).",
            "Вернитесь сюда и нажмите «Исправить»."])
    if "на бесплатном тарифе" in low:
        return out("plan", "Нейросеть для рерайта на бесплатном тарифе — лимитов не хватает на рассказ", "manual", [
            "Оформите платную подписку ChatGPT (Plus или выше) или Claude (Pro или выше).",
            "Или выберите другую нейросеть: «Исходник → Чем переписывать».",
            "Вернитесь сюда и нажмите «Исправить» — рерайт начнётся заново."])
    if "вместо рассказа ответ от себя" in low or "отказ нейросети" in low:
        return out("refused", "Ни одна нейросеть не написала рассказ по этому донору",
                   "manual", ["Нажмите «Исправить» — рерайт начнётся заново.", "Не поможет — возьмите другой ролик-донор."])
    if "рерайт короче нужного" in low or "текст короче нужного" in low:
        return out("short", "Нейросеть написала слишком короткий текст", "auto")
    if any(w in low for w in ("не нашлось речи", "почти нет речи", "не нашёл речи", "в аудио тишина")):
        return out("nospeech", "В исходном ролике нет речи, которую можно распознать (музыка, тишина или другой язык)",
                   "manual", ["Возьмите другой ролик-донор: в этом нечего переписывать.",
                              "Если речь в ролике есть — вставьте текст ролика в сценарий вручную."])
    from server.jobs import _TRANSIENT

    if any(k in low for k in _TRANSIENT):
        return out("net", "Временный сбой сети или сервиса", "auto")
    if any(w in low for w in ("нет элемента", "не дождался элемента", "вёрстк", "не открылось окно", "не сработало")):
        return out("studio", "YouTube Studio отреагировала не так, как ждала программа (сбой страницы или смена вёрстки)",
                   "auto")
    return out("other", "Причина не опознана — смотрите текст ошибки ниже", "auto")


# ---------- разбор результатов ----------


def _clean(s: Any, n: int = 400) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip()[:n]


def _is_routine(note: str) -> bool:
    return any(k in note.lower() for k in _ROUTINE_NOTES)


def _when(iso: str) -> str:
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})", iso or "")
    return f"{m.group(3)}.{m.group(2)} {m.group(4)}:{m.group(5)} МСК" if m else ""


def _label_lines(lines: list[Any]) -> list[dict[str, Any]]:
    """Строки результата вида «✓ …» / «✗ …» / «• …» → строки отчёта."""
    rows = []
    for ln in lines or []:
        t = _clean(ln, 300)
        if t[:1] in ("✓", "✗", "•"):
            rows.append({"ok": t[0] != "✗", "info": t[0] == "•", "text": t[1:].strip()})
    return rows


def _previews() -> Path:
    return _FILE.with_name("report_img")


def _preview(path: str) -> str:
    """Уменьшенная копия обложки рядом с отчётами → имя файла («» — картинки нет). Копия, а не ссылка: файл обложки
    потом могут перерисовать или убрать, а итоги должны показывать то, что вышло тогда."""
    try:
        src = Path(path) if path else None
        if src is None or not src.is_file():
            return ""
        st = src.stat()
        name = hashlib.sha256(f"{src}|{st.st_mtime_ns}|{st.st_size}".encode()).hexdigest()[:24] + ".jpg"
        dest = _previews() / name
        if not dest.is_file():
            from engine.publish.cover import to_jpeg

            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_suffix(f".{uuid.uuid4().hex[:6]}.tmp")
            tmp.write_bytes(to_jpeg(src.read_bytes(), PREVIEW_SIDE))
            tmp.replace(dest)
        return name
    except Exception as exc:  # noqa: BLE001 — без картинки отчёт всё равно нужен
        log(f"Итоги: обложку {path} показать не вышло ({str(exc)[:100]})")
        return ""


def preview_file(name: str) -> Path | None:
    """Файл картинки отчёта по имени — только из своей папки."""
    path = _previews() / name
    return path if re.fullmatch(r"[0-9a-f]{24}\.jpg", name or "") and path.is_file() else None


def _original(params: dict, state: dict) -> dict[str, str] | None:
    """Ролик-оригинал выкладки: ссылка, название и обложка — из запаса, сделанного при рерайте (без сети)."""
    url = str(params.get("donor_url") or params.get("source_url") or "")
    if not url:
        return None
    from engine.publish import donor_store

    m = re.search(r"(?:v=|youtu\.be/|shorts/|embed/)([\w-]{11})", url)
    vid = m.group(1) if m else ""
    title = next((str(x).split(": ", 1)[1] for x in (state.get("materials") or {}).get("lines") or []
                  if str(x).startswith("Название оригинала: ")), "") or donor_store.load(vid)[0]
    cover = _preview(str(donor_store.image_path(vid))) \
        or _preview(str(Path(str(params.get("folder") or "")) / "обложки" / "образец.jpg"))
    return {"url": url, "id": vid, "title": _clean(title, 200), "cover": cover}


def _fixed(snaps: list[dict]) -> dict[tuple[str, str], dict[str, str]]:
    """Что «Доделать ролик» поставил уже выложенным роликам: (канал, ссылка) → {cover, title}."""
    out: dict[tuple[str, str], dict[str, str]] = {}
    for s in sorted(snaps, key=lambda s: float(s.get("finished") or 0)):
        if s.get("kind") != "fixvideo" or s.get("status") != "done":
            continue
        p = s.get("params") or {}
        cover = p.get("cover") if isinstance(p.get("cover"), dict) else {}
        got = {"cover": str((s.get("state") or {}).get("thumbnail") or cover.get("file") or ""),
               "title": " ".join(str(p.get("title") or "").split())}
        out.setdefault((str(p.get("channel")), str(p.get("url"))), {}).update({k: v for k, v in got.items() if v})
    return out


def _publish_rows(snap: dict, names: Callable[[list[str]], list[str]],
                  fixed: dict[tuple[str, str], dict[str, str]] | None = None) -> tuple[list[dict], list[dict]]:
    """(что выложено, проблемы каналов) по состоянию задачи выкладки."""
    rows, problems = [], []
    channels = (snap.get("state") or {}).get("channels") or {}
    title = _clean(((snap.get("state") or {}).get("materials") or {}).get("title"), 120)
    for key, rec in channels.items():
        label = (names([key]) or [key])[0]
        if rec.get("status") == "done":
            notes = [_clean(n, 200) for n in rec.get("notes") or [] if n and not _is_routine(n)
                     and not str(n).lower().startswith("соавтор")]
            date_note = next((n for n in notes if "не вижу запланированной даты" in n), "")
            fix = (fixed or {}).get((key, str(rec.get("url") or "")), {})
            # обложка была, но в Studio не встала и не доделана — показываем её с пометкой, а не как поставленную
            unset = not fix.get("cover") and any(str(n).startswith(COVER_NOT_SET) for n in rec.get("notes") or [])
            rows.append({
                "ok": True, "channel": label, "title": _clean(fix.get("title") or rec.get("title"), 200) or title,
                "url": rec.get("url") or "",
                "cover": _preview(fix.get("cover") or str(rec.get("thumbnail") or "")), "cover_unset": unset,
                "when": _when(rec.get("publish_at", "")),
                "coauthors_ok": len(rec.get("coauthors_ok") or []),
                "coauthors_total": len(rec.get("coauthors_ok") or []) + len(rec.get("coauthors_failed") or []),
                "note": "Studio ещё обрабатывала видео и дату не показала — ролик сохранён, дату можно сверить позже"
                if date_note else "",
            })
        else:
            err = _clean(rec.get("error") or rec.get("stage") or "не выложено", 500)
            problems.append({"channel": label, "text": err, "title": title})
    return rows, problems


# ---------- сборка отчёта ----------


def _problem(*, scope: str, title: str, text: str, diag: dict, action: dict | None, job_id: str = "",
             severity: str = "bad") -> dict[str, Any]:
    return {"id": uuid.uuid4().hex[:8], "scope": scope, "title": title, "text": text, "job_id": job_id,
            "severity": severity, "tag": diag["tag"], "cause": diag["cause"], "mode": diag["mode"],
            "steps": diag["steps"], "action": action}


def build(snaps: list[dict[str, Any]], *, names: Callable[[list[str]], list[str]],
          pending_pairs: list[dict[str, Any]] | None = None, started: float = 0.0, finished: float = 0.0,
          waiting: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Снимки задач пачки (Job.stored()) + ждущие пары соавторств → отчёт."""
    items: list[dict[str, Any]] = []
    problems: list[dict[str, Any]] = []
    counts = {"jobs": 0, "ok": 0, "failed": 0, "videos": 0, "polls": 0, "comments": 0, "covers": 0, "texts": 0}
    pairs = pending_pairs or []
    fixed = _fixed(snaps)

    for snap in sorted(snaps, key=lambda s: float(s.get("finished") or 0)):
        kind = snap.get("kind", "")
        res = snap.get("result") or {}
        status = snap.get("status", "")
        counts["jobs"] += 1
        item: dict[str, Any] = {
            "job_id": snap.get("id", ""), "kind": kind, "kind_label": KIND_LABEL.get(kind, kind),
            "title": _clean(snap.get("title"), 160), "status": "ok" if status == "done" else "failed",
            "summary": _clean(res.get("summary") or snap.get("message"), 300), "rows": [], "details": [],
        }
        if status == "done":
            counts["ok"] += 1
        else:
            counts["failed"] += 1

        if kind == "publish":
            rows, ch_problems = _publish_rows(snap, names, fixed)
            item["rows"] = rows
            item["original"] = _original(snap.get("params") or {}, snap.get("state") or {}) if rows else None
            counts["videos"] += len(rows)
            for cp in ch_problems:
                d = diagnose(cp["text"])
                problems.append(_problem(
                    scope="publish", title=f"Не выложено: {cp['channel']}", text=cp["text"], diag=d, job_id=item["job_id"],
                    action={"type": "resume", "job_id": item["job_id"]} if status in ("failed", "cancelled") else None))
        elif kind in ("polls", "comments"):
            item["rows"] = _label_lines(res.get("lines") or [])
            ok_n = sum(1 for r in item["rows"] if r["ok"] and not r["info"])
            counts["polls" if kind == "polls" else "comments"] += ok_n
        elif kind == "cover":
            counts["covers"] += 1 if status == "done" else 0
            item["details"] = [_clean(x, 200) for x in (res.get("lines") or [])[:3]]
        elif kind == "rewrite":
            counts["texts"] += 1 if status == "done" else 0
            item["details"] = [_clean(x, 200) for x in (res.get("lines") or [])[:3]]
        elif status == "done":
            item["details"] = [_clean(x, 200) for x in (res.get("lines") or [])[:4]]
            if kind == "fixvideo" and any("обложка поставлена" in x for x in item["details"]):
                counts["covers"] += 1

        if status != "done" and not any(p["job_id"] == item["job_id"] for p in problems):
            err = _clean(snap.get("error") or snap.get("message") or "неизвестная ошибка", 600)
            d = diagnose(err)
            targets = names((snap.get("params") or {}).get("channels") or []) if kind in ("polls", "comments", "publish") else []
            where = f" · {', '.join(targets[:3])}" if targets else ""
            problems.append(_problem(
                scope="job", title=f"Не выполнено: {item['title'] or KIND_LABEL.get(kind, kind)}{where}", text=err, diag=d,
                job_id=item["job_id"], action={"type": "resume", "job_id": item["job_id"]}))
        # предупреждения готовой задачи, которых не покрывают другие разделы (соавторов ведёт журнал пар)
        if status == "done":
            for w in res.get("warnings") or []:
                w = _clean(w, 400)
                if not w or w.startswith("Соавтор ") or "соавтор" in w.lower()[:20]:
                    continue
                problems.append(_problem(
                    scope="warn", title=f"{KIND_LABEL.get(kind, kind)}: замечание", text=w,
                    diag={"tag": "warn", "cause": "Задача выполнена, но есть замечание", "mode": "wait", "steps": []},
                    job_id=item["job_id"], severity="warn", action=None))
        items.append(item)

    # соавторства: источник правды — журнал пар (принятое из него уже вычеркнуто)
    by_co: dict[str, list[dict]] = {}
    for p in pairs:
        by_co.setdefault(p["co"], []).append(p)
    for co_key, recs in by_co.items():
        co_name = (names([co_key]) or [co_key])[0]
        err = _clean(next((r.get("error") for r in recs if r.get("error")), ""), 400)
        videos = sum(max(1, len(r.get("videos") or [])) for r in recs)
        d = diagnose(err, profile=co_name)
        action = {"type": "collabs"}
        if d["tag"] == "other":
            d = {**d, "cause": "Соавторство ещё не принято", "mode": "auto"}
        problems.append(_problem(
            scope="collabs", title=f"Соавтор {co_name} ещё не принял приглашения ({videos})",
            text=err or "ещё не пробовали принять", diag=d, action=action))

    for w in waiting or []:  # задача ждёт повтора (лимит YouTube, сбой сети) — продолжится сама
        at = float(w.get("retry_at") or 0)
        hhmm = time.strftime("%d.%m в %H:%M", time.localtime(at)) if at else ""
        problems.append(_problem(
            scope="wait", title=f"Ждёт повтора: {_clean(w.get('title'), 120)}", text=_clean(w.get("message"), 300),
            diag={"tag": "wait", "cause": "Задача ждёт, когда можно будет продолжить",
                  "mode": "wait", "steps": [f"Ничего делать не нужно: очередь сама продолжит {hhmm}." if hhmm
                                            else "Ничего делать не нужно: очередь сама продолжит."]},
            severity="bad", action=None))

    problems.sort(key=lambda p: ({"manual": 0, "auto": 1, "wait": 2}.get(p["mode"], 3), p["severity"] != "bad"))
    manual = [p for p in problems if p["mode"] == "manual" and p["severity"] == "bad"]
    auto = [p for p in problems if p["mode"] == "auto" and p["action"]]
    fix_jobs = list(dict.fromkeys(p["action"]["job_id"] for p in auto if p["action"]["type"] == "resume"))
    fix_collabs = any(p["action"] and p["action"]["type"] == "collabs" and p["mode"] == "auto" for p in problems)

    total = counts["jobs"]
    if not problems and counts["failed"] == 0:
        tone, title = "ok", f"Всё готово: {counts['ok']} из {total}" if total > 1 else "Всё готово"
    elif counts["ok"] == 0 and counts["failed"]:
        tone, title = "bad", "Не получилось"
    else:
        tone, title = ("bad" if counts["failed"] else "warn"), f"Готово {counts['ok']} из {total}"
    bits = []
    if counts["videos"]:
        bits.append(f"выложено роликов: {counts['videos']}")
    if counts["polls"]:
        bits.append(f"голосований: {counts['polls']}")
    if counts["comments"]:
        bits.append(f"каналов с комментариями: {counts['comments']}")
    if counts["texts"]:
        bits.append(f"текстов: {counts['texts']}")
    if counts["covers"]:
        bits.append(f"обложек: {counts['covers']}")
    attention = [f"требуют вас: {len(manual)}"] if manual else []
    if auto:
        attention.append(f"можно исправить автоматически: {len(auto)}")
    text = "; ".join(bits + attention).capitalize() if (bits or attention) else "Все задачи завершены"
    return {
        "id": uuid.uuid4().hex[:10], "created": time.time(), "started": started, "finished": finished or time.time(),
        "tone": tone, "title": title, "text": text, "counts": counts, "items": items, "problems": problems,
        "fix": {"jobs": fix_jobs, "collabs": fix_collabs, "count": len(fix_jobs) + (1 if fix_collabs else 0)},
        "manual": len(manual), "seen": False,
    }


# ---------- хранилище ----------


def _load() -> list[dict[str, Any]]:
    try:
        data = json.loads(_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _save(reports: list[dict[str, Any]]) -> None:
    keep_after = time.time() - KEEP_DAYS * 86400
    reports = [r for r in reports if float(r.get("created") or 0) >= keep_after][-REPORTS_KEEP:]
    try:
        tmp = _FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(reports, ensure_ascii=False), encoding="utf-8")
        tmp.replace(_FILE)
        for p in _previews().glob("*.jpg"):  # картинки живут столько же, сколько отчёты
            if not any(p.name in json.dumps(r.get("items") or []) for r in reports):
                p.unlink(missing_ok=True)
    except OSError as exc:
        log(f"Отчёт не сохранён: {exc}")


CARRY_HOURS = 24  # непросмотренный отчёт не старше этого считается продолжением текущей пачки


def _pub(r: dict[str, Any] | None) -> dict[str, Any] | None:
    """Отчёт для окна: без служебных снимков задач."""
    return None if r is None else {k: v for k, v in r.items() if k != "snaps"}


def add(report: dict[str, Any], snaps: dict[str, Any] | None = None) -> None:
    """Сохранить отчёт. Снимки задач хранятся только у последнего непросмотренного отчёта: следующая пачка, пока
    отчёт не открыли, дополняет его (ночью очередь пустеет много раз — утром нужен ОДИН итог за всю ночь)."""
    with _LOCK:
        stale = time.time() - CARRY_HOURS * 3600
        # непросмотренный свежий отчёт вытесняется: новый включает его задачи (см. carry)
        reports = [r for r in _load() if r.get("seen") or float(r.get("created") or 0) < stale]
        for r in reports:
            r.pop("snaps", None)
        if snaps:
            report = {**report, "snaps": snaps}
        reports.append(report)
        _save(reports)


def carry() -> tuple[dict[str, Any], float]:
    """(снимки задач, начало пачки) последнего непросмотренного отчёта — чтобы новая пачка его продолжила."""
    with _LOCK:
        last = next((r for r in reversed(_load()) if not r.get("seen")), None)
    if not last or time.time() - float(last.get("created") or 0) > CARRY_HOURS * 3600:
        return {}, 0.0
    return dict(last.get("snaps") or {}), float(last.get("started") or 0)


def get(report_id: str) -> dict[str, Any] | None:
    with _LOCK:
        return _pub(next((r for r in _load() if r.get("id") == report_id), None))


def listing() -> list[dict[str, Any]]:
    """Короткий список (новые первыми): без тяжёлых строк."""
    with _LOCK:
        return [{k: r.get(k) for k in ("id", "created", "finished", "tone", "title", "text", "seen", "manual")}
                for r in reversed(_load())]


def mark_seen(report_id: str | None = None) -> None:
    with _LOCK:
        reports = _load()
        for r in reports:
            if report_id is None or r.get("id") == report_id:
                r["seen"] = True
                r.pop("snaps", None)
        _save(reports)


def unseen() -> dict[str, Any] | None:
    with _LOCK:
        return _pub(next((r for r in reversed(_load()) if not r.get("seen")), None))
