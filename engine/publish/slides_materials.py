"""Материалы выкладки «Стоковых слайдов»: всё готовится под конкретный ролик.

- Название: по ссылке на оригинал (рерайт) — его название, переписанное синонимично с тем же крючком;
  без ссылки — придумывает нейросеть по тексту ролика. Язык — язык ролика.
- Обложка: по обложке оригинала (образец → наш вариант, см. engine.publish.cover); без ссылки — по сюжету.
- Описание: сначала крупный призыв подписаться, потом главы с тайм-кодами и авторы нарезок (файл «главы.txt»).
  У каждой копии скорости свои тайм-коды — описание своё для каждого файла.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from weakref import WeakValueDictionary

from engine.core.cancel import CancelledError, CancelToken
from engine.core.logutil import log
from engine.publish import cover as cv, donor_store
from engine.rewrite.channels import video_id
from engine.rewrite.source import VideoGone

ProgressCb = Callable[[float, str], None]

DESC_MAX = 4900  # YouTube — до 5000 символов
COVER_DIR = "обложки"
DEFAULT_DESC_CTA = "🔔 ПОДПИШИТЕСЬ НА КАНАЛ И ВКЛЮЧИТЕ КОЛОКОЛЬЧИК — новые истории выходят каждый день!"
_CTA_CACHE = "description_cta_translations.json"
_CTA_LOCKS = WeakValueDictionary()  # один перевод одного текста за раз, разные языки не ждут друг друга


def chapters_file(folder: Path, video: str, pct: int) -> Path:
    from engine.core.chapters import CHAPTERS_NAME
    from engine.slides.speed_copies import copy_filename

    return folder / (CHAPTERS_NAME if int(pct) == 100 else copy_filename(int(pct), CHAPTERS_NAME))


def description(cta: str, chapters: str) -> str:
    """Призыв (отдельным абзацем, крупно — ЗАГЛАВНЫМИ и с эмодзи) + главы. Длинное — режем хвост по строкам."""
    text = "\n\n".join(x.strip() for x in (cta, chapters) if x and x.strip())
    text = text.replace("<", "‹").replace(">", "›")  # YouTube не принимает угловые скобки в описании
    if len(text) <= DESC_MAX:
        return text
    lines = text.splitlines()
    while lines and len("\n".join(lines)) > DESC_MAX:
        lines.pop()
    return "\n".join(lines)


def localize_cta(cta: str, language: str, llm, cache: Path) -> str:
    """Призыв на язык ролика (готовый перевод переиспользуется между роликами)."""
    from engine.core.langdetect import detect_language
    from engine.publish.store import LOCK, read_json, write_json

    code = (language or "").split("-")[0].lower()
    if not cta.strip() or not code or detect_language(cta) == code:
        return cta
    system = "Ты переводчик текстов YouTube-канала. Отвечай только JSON."
    user = (f"Переведи призыв на язык {cv.lang_label(code)}. Сохрани ЗАГЛАВНЫЕ буквы, эмодзи и тон. "
            f'Ответ — JSON: {{"text": "..."}}\nПризыв: {cta}')
    # Ключ API не пишем на диск. Смена текста, инструкции, языка или настройки модели требует нового перевода.
    key = hashlib.sha256(json.dumps([system, user, (llm or ())[1:]], ensure_ascii=False).encode()).hexdigest()
    old_key = f"{code}:{cta}"
    with LOCK:
        lock = _CTA_LOCKS.get(key)
        if lock is None:
            lock = _CTA_LOCKS[key] = threading.Lock()
    with lock:
        with LOCK:
            old = _cta_file(cache).get(old_key)  # сохраняем перевод уже подготовленного ролика
            if isinstance(old, str) and old.strip() and old != cta:
                return old
            out = read_json(_CTA_CACHE, {}).get(key)
        if not isinstance(out, str) or not out.strip() or out == cta:
            try:
                data = cv._ask_text(llm, "desc_cta", system, user)
            except Exception as exc:
                log(f"Описание: призыв не перевёлся ({exc}) — оставляю как есть")
                return cta
            value = data.get("text")
            out = value.strip() if isinstance(value, str) else ""
            if not out or out == cta:
                return cta
            found = detect_language(out)
            if found and found != code:
                # Сомнительный перевод не переносим в другие ролики и дадим повторить.
                return out
            with LOCK:
                stored = read_json(_CTA_CACHE, {})
                stored[key] = out
                try:
                    write_json(_CTA_CACHE, stored)
                except OSError as exc:
                    log(f"Описание: не записал общий кэш призывов ({exc})")
        with LOCK:
            stored = _cta_file(cache)
            stored[old_key] = out
            try:
                cache.parent.mkdir(parents=True, exist_ok=True)
                tmp = cache.with_suffix(".tmp")
                tmp.write_text(json.dumps(stored, ensure_ascii=False, indent=1), encoding="utf-8")
                tmp.replace(cache)
            except OSError as exc:
                log(f"Описание: не записал кэш призыва ролика ({exc})")
        return out


def _cta_file(cache: Path) -> dict:
    try:
        data = json.loads(cache.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


COVER_FAILED = "⚠ Обложка не сгенерировалась"


DONOR_GONE = "автор скрыл или удалил ролик-донор"


def donor_gone_message(url: str) -> str:
    """Ролик донора скрыт, его обложки в запасе нет. Заодно перечитываем канал: может, роликов там больше нет вовсе."""
    from engine.core.config import load_config
    from engine.rewrite import channels as ch
    from engine.slides.stocks_base import parse_keys

    cfg = load_config()
    try:
        empty = ch.recheck(ch.video_id(url), parse_keys(cfg.get("youtube_api_keys") or cfg.get("youtube_api_key")))
    except Exception as exc:  # noqa: BLE001 — только уточнение к сообщению
        log(f"Донор {url}: канал не перечитался ({str(exc)[:120]})")
        empty = ""
    return (f"Обложку перерисовать не с чего: {DONOR_GONE} ({url}). Сам не повторяю — поставь обложку в Studio "
            "или сделай её в разделе «Обложки»" + (f". Кроме того, {ch.empty_note(empty)}" if empty else ""))


def cover_failed_warning(exc: BaseException, source_url: str) -> str:
    """Понятная строка «ролик без обложки»: почему и где оригинал — чтобы сделать обложку самому."""
    from engine.slides.ai_fill import reason_of

    why = reason_of(str(exc))
    tries = getattr(exc, "tries", 0)
    if tries:  # сколько раз пробовали — чтобы было видно, что это не один случайный отказ
        low = str(getattr(exc, "reason", "")).lower()
        if "filter" in low or "policy" in low or "moderat" in low or "safety" in low:
            why = f"все {tries} попыток отклонены фильтром генератора картинок"
        else:
            why = f"не получилась ни одна из {tries} попыток: {why if not why.startswith('ошибка RoyalTechno') else str(exc.reason)[:160]}"
    elif why.startswith("ошибка RoyalTechno"):  # не узнали причину — как есть (может быть и сбой нейросети)
        why = str(exc)[:200]
    where = (f" Оригинал (обложку смотри тут): {source_url}" if source_url
             else " Оригинала нет (ролик не из рерайта) — придумай обложку по теме.")
    return (f"{COVER_FAILED} ({why}) — ролик выложен БЕЗ обложки, поставь её сам в Studio или сгенерируй "
            f"в разделе «Обложки».{where}")


def warnings_of(lines: list[str]) -> list[str]:
    return [x for x in lines if x.startswith(COVER_FAILED)]


def _wait_net_or(exc: BaseException, what: str) -> None:
    """Сбой при подготовке материалов — из-за обрыва связи (VPN)? Тогда не делаем хуже (без обложки, название не по
    оригиналу): ролик ещё не загружен, выкладка подождёт связь (сторож переподключит VPN) и подготовит всё заново.
    21.11 ночью так ушли без обложки и с названием «по тексту» 3 ролика. Связь есть — решает вызывающий (запасной путь)."""
    from engine.core import netguard

    if not netguard.check_now():
        raise RuntimeError(f"нет связи — {what} ({str(exc)[:120]}); выкладка подождёт связь и подготовит "
                           "материалы заново") from exc


def title_and_cover(*, folder: Path, source_url: str, language: str, story: str, cover: cv.CoverSettings,
                    make_cover: bool = True, base: dict | None = None, cancel: CancelToken | None = None,
                    progress: ProgressCb | None = None) -> tuple[str, str, list[str], list[str]]:
    """Название и обложка «по конкуренту»: оригинал рерайта (source_url) — его название переписывается,
    обложка ПЕРЕРИСОВЫВАЕТСЯ с обложки оригинала (и только так: по тексту обложка не придумывается — нет образца,
    нет обложки, пометка и доделка). Название без оригинала — по тексту ролика.
    base — материалы основной версии (эта — перевод): название заново на языке версии, обложка — та же
    с переведёнными надписями. → (название, файл обложки, надписи обложки, строки для итогов)."""
    from engine.core.langdetect import detect_language

    lang = (language or "").split("-")[0].lower() or detect_language(story) or "ru"
    work = folder / COVER_DIR
    lines: list[str] = []
    orig_title, image = "", None
    donor_cover_missing = donor_gone = False
    if source_url and (not make_cover or base is not None):
        try:  # без обложки нужно только название оригинала
            orig_title = cv.youtube_original(source_url, with_image=False)[0]
        except Exception as exc:
            _wait_net_or(exc, "оригинал не открылся")
            log(f"Выкладка: оригинал не открылся ({exc}) — название придумаю по тексту")
            lines.append(f"оригинал не открылся ({str(exc)[:120]}) — название по тексту ролика")
    elif source_url:
        try:
            orig_title, image, _ = cv.youtube_original(source_url)
        except VideoGone:
            donor_gone = True
            orig_title = donor_store.load(video_id(source_url))[0]  # название помним с рерайта
            log(f"Выкладка: {DONOR_GONE} ({source_url})")
        except Exception as exc:
            _wait_net_or(exc, "оригинал не открылся")
            log(f"Выкладка: оригинал не открылся ({exc}) — обложку и название придумаю по тексту")
            lines.append(f"оригинал не открылся ({str(exc)[:120]}) — обложка и название по тексту ролика")
        if image is None and orig_title and not donor_gone:
            time.sleep(5)  # обложка донора — единственный образец: ещё одна попытка
            try:
                image = cv.youtube_original(source_url)[1]
            except Exception as exc:  # noqa: BLE001
                _wait_net_or(exc, "обложка ролика-донора не скачалась")
        donor_cover_missing = image is None
    if orig_title:
        title = cv.rewrite_title(cover.llm, orig_title, lang, story=story, variants=cover.title_variants,
                                 prompts=cover.prompts, notes=lines, wish=cover.wish)
        lines.append(f"Название оригинала: {orig_title}")
    else:
        title = cv.title_from_story(cover.llm, story, lang, variants=cover.title_variants, prompts=cover.prompts,
                                     notes=lines, wish=cover.wish)
    if cover.wish.strip():
        lines.append(f"Пожелание к обложке и названию: {cover.wish.strip()}")
    log(f"Выкладка: название — {title}")
    thumbnail, cover_text = "", []
    if base is not None:
        from engine.publish.localize import cover_for

        thumbnail = cover_for(cover, cover.llm, str(base.get("thumbnail") or ""), base.get("cover_text"), lang, work,
                              lines) if base.get("thumbnail") else ""
    elif make_cover and not source_url:
        # обложка делается ТОЛЬКО перерисовкой обложки конкурента; по тексту не придумываем (такого режима нет)
        lines.append("Обложка не делалась: у ролика нет ролика-донора (обложка делается только по обложке конкурента)")
    elif make_cover and donor_gone:
        lines.append(f"{COVER_FAILED} ({DONOR_GONE}: {source_url}) — ролик выйдет без обложки, поставь её сам в Studio "
                     "или сделай в разделе «Обложки»")
    elif make_cover and source_url and donor_cover_missing:
        # обложка — это перерисованная обложка донора; без неё по тексту не придумываем: выходим без обложки,
        # «Доделать ролик» перерисует её с донора, когда та скачается
        log(f"Выкладка: обложку ролика-донора {source_url} скачать не вышло — без обложки, доделка перерисует её")
        lines.append(f"{COVER_FAILED} (обложку ролика-донора скачать не вышло: {source_url}) — ролик выйдет без "
                     "обложки; «Доделать ролик» будет пробовать скачать и перерисовать её. Если и там не выйдет — "
                     "доделай обложку сам")
    elif make_cover:
        try:
            res = cv.make_cover(cover, work, reference=image, language=lang, story=story, title=orig_title,
                                cancel=cancel,
                                progress=progress)
        except CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — нет денег, генератор упал: ролик выходит без обложки
            _wait_net_or(exc, "обложка не сделалась")
            log(f"Выкладка: обложка не сгенерировалась ({exc}) — выкладываю без обложки")
            lines.append(cover_failed_warning(exc, source_url))
        else:
            thumbnail, cover_text = str(res.path), list(res.text)
            origin = (f"перерисована с обложки ролика-донора {source_url}" if image is not None else
                      "придумана по тексту ролика (обложки донора нет)")
            log(f"Выкладка: обложка {origin}")
            lines += [f"Обложка: {origin}; {cv.model_label(res.model)}, лучший из {len(res.variants)} вариантов, все — "
                      f"в папке «{COVER_DIR}»", *res.notes]
    else:
        lines.append("Обложка не генерировалась (выключено) — поставишь сам в Studio")
    return title, thumbnail, cover_text, lines


def ensure_chapters(folder: Path, files: list[tuple[str, int]], run_dir: Path, *, story: str, language: str,
                    llm, translated: bool = False) -> bool:
    """Перед выкладкой проверяем каждую скорость. После сбоя повторяем только разметку, один раз на все копии."""
    from engine.core import chapters as ch
    from engine.slides.render_pipeline import _people_limits, _preset_chapters

    meta = folder / ".chapters.json"
    if meta.is_file():
        info = json.loads(meta.read_text(encoding="utf-8"))
    elif not translated and (run_dir / "checkpoint.json").is_file():
        # Папки прежних версий: там вместо глав мог остаться только список авторов.
        data = json.loads((run_dir / "checkpoint.json").read_text(encoding="utf-8"))
        info = {"voice_duration": data.get("duration") or 0}
    else:
        return False
    duration = float(info["voice_duration"])
    if duration < 60 or not files:
        return False
    total = float(info.get("total") or duration)
    paths = [(chapters_file(folder, Path(f).name, pct), pct / 100) for f, pct in files]

    def ready() -> bool:
        return all(p.is_file() and ch.has_chapters(p.read_text(encoding="utf-8"), total / rate) for p, rate in paths)

    if ready():
        return True
    if not story.strip():
        raise ValueError("Главы: нет сценария для восстановления таймкодов — выкладку остановил")
    cache = Path(info.get("cache") or run_dir / "chapters.json")
    timings = Path(info.get("timings") or cache.parent / "timings.json")
    if not cache.resolve().is_relative_to(run_dir.resolve()) or not timings.resolve().is_relative_to(run_dir.resolve()):
        raise ValueError("Главы: файлы разметки не из папки запуска")
    if translated and cache == run_dir / "chapters.json":
        raise ValueError("Главы: нет отдельной разметки перевода")
    original = run_dir / "script.txt"
    footer = info.get("footer")
    if footer is None:
        from engine.slides.publish import attribution_block

        footer = attribution_block(run_dir, language)
        main = folder / ch.CHAPTERS_NAME
        if main.is_file() and not footer:
            saved = main.read_text(encoding="utf-8")
            if "CC BY" in saved:
                footer = saved.split("\n\n")[-1]
    log("Главы: нет пригодных таймкодов — восстанавливаю перед выкладкой")
    ch.write_chapters(folder, text=story, words=ch.read_words(timings), voice_duration=duration,
                      language=language, llm=llm, offset=float(info.get("offset") or 0), total=total,
                      copies=[(p.name, rate) for p, rate in paths if rate != 1], cache=cache, footer=footer,
                      preset=_preset_chapters(run_dir, language),
                      base_text=original.read_text(encoding="utf-8") if translated and original.is_file() else "",
                      **_people_limits(run_dir))
    if not ready():
        raise RuntimeError("Главы: не удалось восстановить таймкоды — ролик сохранён, выкладку без глав остановил")
    return True


def prepare(*, folder: Path, files: list[tuple[str, int]], source_url: str, language: str, story: str,
            cover: cv.CoverSettings, desc_cta: str, run_dir: Path | None = None,
            cached: dict | None = None, make_cover: bool = True, base: dict | None = None,
            cancel: CancelToken | None = None, progress: ProgressCb | None = None) -> dict[str, Any]:
    """→ материалы выкладки (как materials.pick().as_dict()) + описания по файлам и строки для итогов.
    base — материалы основной версии (эта — перевод): обложка та же (надписи — переводом), название —
    заново на языке этой версии, описание — из её глав."""
    from engine.core.langdetect import detect_language

    lang = (language or "").split("-")[0].lower() or detect_language(story) or "ru"
    work = folder / COVER_DIR
    required = run_dir is not None and ensure_chapters(
        folder, files, run_dir, story=story, language=lang, llm=cover.llm, translated=base is not None)
    if cached is not None:
        if not required:
            return cached
        lines = list(cached.get("lines") or [])
    else:
        title, thumbnail, cover_text, lines = title_and_cover(
            folder=folder, source_url=source_url, language=lang, story=story, cover=cover, make_cover=make_cover,
            base=base, cancel=cancel, progress=progress)
    cta = localize_cta(desc_cta, lang, cover.llm, work / "cta.json")
    descs: dict[str, str] = {}
    for f, pct in files:
        ch = chapters_file(folder, Path(f).name, pct)
        chapters = ch.read_text(encoding="utf-8") if ch.is_file() else ""
        if not chapters:
            lines.append(f"нет файла глав для {Path(f).name} — в описании только призыв")
        descs[str(f)] = description(cta, chapters)
        if required:
            from engine.core.chapters import has_chapters

            if not has_chapters(descs[str(f)]):
                raise ValueError("В описание не помещаются таймкоды — сократи призыв к подписке")
    main = descs.get(str(files[0][0])) if files else description(cta, "")
    if cached is not None:
        return {**cached, "description": main, "descriptions": descs}
    return {"title": title, "thumbnail": thumbnail, "cover_text": cover_text, "description": main or "", "descriptions": descs,
            "lines": [re.sub(r"\s+", " ", x) for x in lines], "warnings": warnings_of(lines)}
