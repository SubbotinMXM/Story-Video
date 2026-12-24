"""Ролик YouTube → уникальный текст: субтитры → переписывание выбранным способом → файлы.

Папка рерайта (data/rewrites/<id ролика>): оригинал, рассказ, пакет (названия, описание…)
и state.json (план и готовые части — для продолжения после сбоя).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from engine.core.cancel import CancelToken
from engine.core.config import DATA_DIR, PICKABLE_ENGINES
from engine.core.logutil import log
from engine.rewrite.engines import SUB_ENGINES, Result, RewriteError, rewrite_claude, rewrite_llm
from engine.rewrite import length
from engine.rewrite.prompts import DEFAULT_WORDS, FACTS_RULE, donor_title, fill, word_range
from engine.rewrite.refusal import BY_ORIGINAL, FACTS_HEAD, StoryCheck, message, refusal
from engine.rewrite.source import Source, fetch_source

ProgressCb = Callable[[float, str], None]
REWRITES_DIR = DATA_DIR / "rewrites"
ENGINES = {"llm": "Встроенная нейросеть, частями", "claude_code": "Claude через подписку",
           "codex": "Codex через подписку ChatGPT"}
PICKABLE = {k: ENGINES[k] for k in PICKABLE_ENGINES}


@dataclass
class RewriteRequest:
    url: str
    prompt: str  # текст промпта (с переменными)
    language: str = ""  # код языка рерайта; пусто — язык оригинала
    words: str = DEFAULT_WORDS
    engine: str = "llm"
    llm: tuple[str, str, str] | None = None
    claude_model: str = ""
    codex_model: str = ""
    # Claude недоступен / кончился лимит / оборвался — дописать встроенной нейросетью
    fallback: bool = True
    section: str = "broll"  # broll — рассказы; slides — документальные (страны, звёзды): проверка фактов
    # вместо ссылки — расшифровка, скопированная руками (с таймкодами YouTube / .srt): url тогда не нужен
    source_text: str = ""
    source_name: str = ""  # имя файла — название рерайта
    # для каких каналов (ключ): тот же донор для других каналов переписывается заново, в своей папке
    variant: str = ""
    legacy_engine: str = ""  # для продолжения старой задачи без регенерации готового сценария
    # проверенные факты о героях: утверждения донора, которых на деле не было, заменяются ими (см. refusal.BY_ORIGINAL)
    facts: str = ""


@dataclass
class RewriteOutput:
    source: Source
    story_file: Path
    package_file: Path | None
    words: int
    language: str
    folder: Path
    engine_note: str = ""  # кто писал: «Claude», «встроенная нейросеть (у Claude лимит)»…
    review: str = ""  # итог проверки рерайта
    corrected: bool = False  # негодные утверждения донора заменены настоящими — проверка сверяет текст с ними


def text_source(raw: str, name: str = "") -> Source:
    """Расшифровка из файла/вставки → исходник: таймкоды и служебные пометки прочь, сеть не нужна."""
    from engine.core.langdetect import detect_language
    from engine.rewrite.source import SourceError
    from engine.rewrite.transcript import clean_transcript

    text = clean_transcript(raw)
    if len(text.split()) < 50:
        raise SourceError("В тексте почти нет речи (меньше 50 слов после удаления таймкодов) — переписывать нечего")
    stem = Path(name).stem.strip() if name else ""
    title = stem or " ".join(text.split()[:6])
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
    log(f"Исходник из текста «{title}»: {len(text.split())} слов (таймкоды убраны)")
    return Source(url="", video_id=f"text-{digest}", title=title, channel="", language=detect_language(text) or "",
                  text=text, origin="text")


def safe_name(text: str, limit: int = 70) -> str:
    s = re.sub(r'[\\/:*?"<>|\n\r\t]+', " ", text or "")
    s = re.sub(r"\s+", " ", s).strip(" .")
    return (s[:limit].rstrip(" .") or "рассказ")


def rewrite_video(req: RewriteRequest, *, cancel: CancelToken | None = None, progress: ProgressCb | None = None) -> RewriteOutput:
    def step(p: float, msg: str) -> None:
        log(msg)
        if progress:
            progress(p, msg)

    src = text_source(req.source_text, req.source_name) if req.source_text.strip() else \
        fetch_source(req.url, cancel=cancel, progress=lambda p, m: step(p * 0.15, m))
    folder = REWRITES_DIR / (src.video_id or safe_name(src.title))
    if req.variant:
        folder = folder.with_name(f"{folder.name}~{req.variant}")
    folder.mkdir(parents=True, exist_ok=True)
    if req.variant:
        _reuse_analysis(folder)
    (folder / "оригинал.txt").write_text(src.text, encoding="utf-8")
    (folder / "source.json").write_text(json.dumps({"url": src.url, "title": src.title, "channel": src.channel,
                                                    "language": src.language, "origin": src.origin}, ensure_ascii=False),
                                        encoding="utf-8")
    language = req.language or src.language or "ru"
    prompt = fill(req.prompt, language=language, words=req.words)
    story_file = folder / f"{safe_name(src.title)}.txt"
    package_path = folder / "описание.txt"
    sig = hashlib.sha256("\u241f".join([src.text, prompt, req.words, req.legacy_engine or req.engine]).encode("utf-8")).hexdigest()[:16]
    if req.facts.strip():
        sig = hashlib.sha256(f"{sig}\u241f{req.facts.strip()}".encode("utf-8")).hexdigest()[:16]
    done = folder / "done.json"
    ready: dict = {}
    try:
        ready = json.loads(done.read_text(encoding="utf-8"))
        same = ready.get("sig") == sig and story_file.is_file()
    except (OSError, ValueError, AttributeError):
        same = False
    if same and refusal(story_file.read_text(encoding="utf-8")):
        same = False  # готовый «текст» — отказ нейросети (до 0.4.70 такие сохранялись): не берём
        for f in (done, folder / "state.json"):
            f.unlink(missing_ok=True)
    if same:
        # повтор задачи после сбоя дальше по цепочке: текст уже переписан — заново не тратим время и лимит
        words = len(story_file.read_text(encoding="utf-8").split())
        step(1.0, f"Рерайт уже готов: {words} слов")
        return RewriteOutput(src, story_file, package_path if package_path.is_file() else None, words, language, folder,
                             corrected=bool(ready.get("corrected")))
    # sig выше — по заданному разбросу; дальше пишем под цель этого ролика
    asked = req.words
    req = replace(req, words=length.pick(folder.parent, f"{folder.name}:{sig}", asked, req.variant))
    note_words = req.words if req.words == asked else f"{req.words} (случайная цель из разброса {asked})"
    prompt = fill(req.prompt, language=language, words=req.words)
    step(0.2, f"Исходник: {src.words} слов → рерайт на «{language}», {note_words} слов ({SUB_ENGINES.get(req.engine, 'встроенная нейросеть')})")
    # пошаговый промпт (строка «===ШАГ===»): сначала отдельный разбор исходника, потом рерайт с этим разбором
    from engine.rewrite.analysis import FILE as ANALYSIS_FILE, analyze, split_steps, with_analysis

    auxiliary = _auxiliary_engine(req)
    task, prompt = split_steps(prompt)
    title = src.title if src.origin != "text" else ""  # у своего текста название — имя файла
    if task:
        task += donor_title(title)
        step(0.2, "Шаг 1: разбираю исходник — что мешает удержанию, фактические ошибки…")
        found = analyze(task, src.text, folder, engine=auxiliary, llm=req.llm, claude_model=req.claude_model,
                        codex_model=req.codex_model, fallback=req.fallback, cancel=cancel)
        prompt = with_analysis(prompt, found)
        step(0.22, f"Шаг 2: рерайт с учётом разбора ({ANALYSIS_FILE})" if found else "Шаг 2: рерайт (разбор не получился)")
    if req.section == "slides":
        prompt = prompt.rstrip() + "\n\n" + FACTS_RULE
    prompt = prompt.rstrip() + donor_title(title)
    if req.facts.strip():
        prompt = prompt.rstrip() + BY_ORIGINAL + FACTS_HEAD + req.facts.strip()
    plan_check = None
    if req.section == "broll":
        # «Рассказы»: рерайт — та же история в другой обёртке. Каркас оригинала (жанр, роли, повороты, финал) —
        # отдельным коротким запросом; он уходит в рерайт, а готовый план сверяется с ним
        from engine.rewrite import skeleton

        step(0.21, "Каркас оригинала: жанр, герои по ролям, повороты, финал…")
        skel = skeleton.extract(src.text, folder, engine=auxiliary, llm=req.llm, claude_model=req.claude_model,
                                codex_model=req.codex_model, fallback=req.fallback, cancel=cancel)
        if skel:
            prompt = skeleton.with_skeleton(prompt, skel)

            def plan_check(plan_text: str) -> str:
                ok, problem = skeleton.check_plan(skel, plan_text, llm=req.llm, subs=_review_subs(req), cancel=cancel)
                return "" if ok else problem

    from engine.rewrite.review import _ask

    has_llm = bool(req.llm and req.llm[0])
    asks = None if os.environ.get("STORY_VIDEO_STORY_CHECK_OFF") else \
        lambda system, user: _ask(system, user, req.llm if has_llm else None, _review_subs(req), cancel,
                                  label="rewrite_check", what="проверка «это рассказ»")
    check = StoryCheck(asks)
    unchecked = folder / "не проверено.txt"

    def llm(prefix: str = "") -> Result:
        if not req.llm or not req.llm[0]:
            raise RewriteError("Нет ключа встроенной нейросети (Настройки → LLM)")
        return rewrite_llm(prompt, src.text, words=req.words, llm=req.llm, state_file=folder / "state.json",
                           cancel=cancel, progress=lambda p, m: step(0.2 + 0.75 * p, m), prefix=prefix,
                           plan_check=plan_check, check=check)

    note = "встроенная нейросеть"
    if req.engine in SUB_ENGINES:
        res, note = _rewrite_claude_or_fallback(req, prompt, src.text, folder, sig, llm, step, cancel,
                                                plan_check=plan_check, check=check)
    else:
        res = llm()
    lo, _hi = word_range(req.words)
    if check.unsure:
        unchecked.touch()  # переживает повтор задачи: готовые части второй раз не пишутся
    if unchecked.is_file():
        from engine.rewrite.review import _parts

        check.unsure = False
        phrase = next(filter(None, map(check, _parts(res.story))), "")
        if check.unsure and not phrase:
            raise RewriteError("Не удалось проверить, что весь текст — рассказ: встроенная нейросеть не отвечает. Нажми "
                               "«Продолжить» — готовый текст сохранён, повторится только проверка")
        unchecked.unlink(missing_ok=True)
        if phrase:
            _drop_drafts(folder, sig)
            raise RewriteError(message(phrase), kind="refused")
    _check_story(res.story, lo, folder, sig)
    # быстрая проверка: путаница имён, грубые ошибки, сила хука — точечными правками
    from engine.rewrite.review import review_story

    step(0.96, "Проверяю рерайт: имена, смысл, хук…")
    corrected = bool(req.facts.strip()) or res.corrected
    rv = review_story(res.story, section=req.section, llm=req.llm, source=src.text, cast=_cast(folder), cancel=cancel,
                      subs=_review_subs(req), hook_subs=_hook_subs(req), truth=req.facts.strip() if corrected else None,
                      title="" if corrected else title)
    res.story = rv.text
    from engine.rewrite.review import fix_foreign

    res.story, _foreign = fix_foreign(res.story, language=language, llm=req.llm, subs=_review_subs(req), cancel=cancel)
    if language == "ru":
        from engine.rewrite.review import fix_yo

        res.story, yo = fix_yo(res.story)
        if yo:
            log(f"Рерайт: поставил «ё» в {yo} словах (ещё, её) — диктор читает верно")
    # заданный разброс соблюдён, и ролик не выходит одной длины с последними (по символам — их и озвучивает диктор)
    res.story = length.finish(folder.parent, f"{folder.name}:{sig}", asked, res.story.strip(),
                              lambda system, user: _ask(system, user, req.llm if (req.llm and req.llm[0]) else None,
                                                        _review_subs(req), cancel, label="rewrite_length"),
                              req.variant)
    _check_story(res.story, lo, folder, sig)  # правки проверки тоже пишет нейросеть — смотрим и готовый текст
    story_file.write_text(res.story + "\n", encoding="utf-8")
    package_file = None
    if res.package.strip():
        package_file = package_path
        package_file.write_text(res.package.strip() + "\n", encoding="utf-8")
    done.write_text(json.dumps({"sig": sig, "corrected": corrected}), encoding="utf-8")
    for eng in SUB_ENGINES:
        try:
            _parts_file(folder, eng, sig).unlink(missing_ok=True)
        except OSError:
            pass
    words = len(res.story.split())
    step(1.0, f"Рерайт готов: {words} слов ({note}). {rv.summary()}")
    return RewriteOutput(src, story_file, package_file, words, language, folder, note, review=rv.summary(), corrected=corrected)


def _check_story(story: str, lo: int, folder: Path, sig: str) -> None:
    """Последняя проверка перед озвучкой: отказ или обрывок — ошибка, а не ролик (раньше — только строка в журнале)."""
    phrase, words = refusal(story), len(story.split())
    if not phrase and words >= lo * 0.6:
        return
    _drop_drafts(folder, sig)
    if phrase:
        raise RewriteError(message(phrase), kind="refused")
    raise RewriteError(f"Рерайт короче нужного: {words} слов при цели от {lo}. Такой ролик не собираю")


def _drop_drafts(folder: Path, sig: str) -> None:
    """Испорченные заготовки не берём и при повторе — иначе он вернёт то же самое."""
    for f in (folder / "state.json", folder / f"claude_partial_{sig}.txt", *(_parts_file(folder, e, sig) for e in SUB_ENGINES)):
        f.unlink(missing_ok=True)


def _reuse_analysis(folder: Path) -> None:
    """Разбор и каркас — про сам ролик донора, а не про наш канал: другой набор каналов берёт готовые и не тратит на
    них нейросеть снова (тот ли это исходник и задание — analyze проверяет по подписи в файле)."""
    from engine.rewrite import skeleton
    from engine.rewrite.analysis import FILE as ANALYSIS_FILE

    base = folder.name.split("~")[0]
    others = [folder.with_name(base), *sorted(folder.parent.glob(f"{base}~*"))]
    for name in (ANALYSIS_FILE, skeleton.FILE):
        if (folder / name).is_file():
            continue
        ready = next((o / name for o in others if o != folder and (o / name).is_file()), None)
        if ready is not None:
            (folder / name).write_bytes(ready.read_bytes())


def _auxiliary_engine(req: RewriteRequest) -> str:
    """Подписка (Claude / Codex) пишет только сценарий; разбор, каркас и проверка при наличии ключа LLM идут через
    встроенную нейросеть — лимит подписки уходит на сам текст."""
    return "llm" if req.engine in SUB_ENGINES and req.llm and req.llm[0] else req.engine


def _review_subs(req: RewriteRequest) -> list[tuple[str, str]]:
    """Кто проверяет рерайт: подписки по приоритету (с выбранной), без тех, у кого лимит или нет входа."""
    import time

    from engine.core import switches

    if _auxiliary_engine(req) not in SUB_ENGINES:
        return []
    chain = switches.order_from(req.engine) if req.fallback else [req.engine]
    return [(e, _model_for(req, e)) for e in chain
            if claude_blocked_until(e) <= time.time() and (e == req.engine or _sub_ready(e))]


def _hook_subs(req: RewriteRequest) -> list[tuple[str, str]]:
    """Кто проверяет хук (решение владельца 10.12.2026): Claude, потом Codex — всегда в этом порядке, без тех, у кого
    лимит или нет входа (быстрая проверка, без запроса к модели); не смогли — встроенная нейросеть."""
    import time

    from engine.core import switches

    return [(e, _model_for(req, e)) for e in switches.SUB_ORDER
            if claude_blocked_until(e) <= time.time() and _sub_ready(e)]


def _cast(folder: Path) -> list[str]:
    """Герои из плана встроенной нейросети (если писала она) — для сверки имён."""
    try:
        plan = json.loads((folder / "state.json").read_text(encoding="utf-8")).get("plan") or {}
    except (OSError, ValueError):
        return []
    out = []
    for c in plan.get("characters") or []:
        if isinstance(c, dict) and c.get("name"):
            out.append(", ".join(str(c[k]) for k in ("name", "role", "age") if c.get(k)))
    return out


LIMIT_FILE = REWRITES_DIR / "claude_limit.json"
LIMIT_DEFAULT_SEC = 60 * 60  # сервис не сказал, когда лимит снимется — пробуем снова через час


def _limit_file(engine: str = "claude_code") -> Path:
    return LIMIT_FILE if engine == "claude_code" else REWRITES_DIR / f"{engine}_limit.json"


def claude_blocked_until(engine: str = "claude_code") -> float:
    try:
        return float(json.loads(_limit_file(engine).read_text(encoding="utf-8")).get("until") or 0)
    except (OSError, ValueError):
        return 0.0


def _block_claude(until: float | None, engine: str = "claude_code") -> None:
    import time

    f = _limit_file(engine)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"until": until or time.time() + LIMIT_DEFAULT_SEC}), encoding="utf-8")


def _parts_file(folder: Path, engine: str, sig: str) -> Path:
    """Готовые части сценария подписки: повтор задачи берёт их, лимит второй раз не тратится."""
    return folder / f"{'codex' if engine == 'codex' else 'claude'}_parts_{sig}.json"


def _model_for(req: RewriteRequest, engine: str) -> str:
    return req.codex_model if engine == "codex" else req.claude_model


def _sub_ready(engine: str) -> bool:
    """Запасная подписка готова: установлена и выполнен вход (быстрая проверка, без запроса к модели)."""
    from engine.rewrite.engines import sub_ready

    return sub_ready(engine)


def _why(exc: RewriteError) -> str:
    """Почему подписка не смогла — коротко, для уведомления о смене."""
    import time

    if exc.kind == "limit":
        return "кончился лимит подписки" + (f" до {time.strftime('%H:%M', time.localtime(exc.until))}" if exc.until else "")
    if exc.kind == "auth":
        return "не выполнен вход в аккаунт"
    if exc.kind == "install":
        return "программа не установлена"
    if exc.kind == "refused":
        return "вместо рассказа ответила от себя"
    return f"ошибка: {str(exc)[:120]}"


def _rewrite_claude_or_fallback(req: RewriteRequest, prompt: str, source: str, folder: Path, sig: str, llm, step, cancel,
                                task: str = "рерайт", plan_check=None, check=None):
    """Подписки по приоритету (Claude → Codex, начиная с выбранной), затем встроенная нейросеть. Подписка без входа,
    без установки, на бесплатном тарифе или с исчерпанным лимитом пропускается.
    Оборвалась на середине — её начало остаётся, встроенная дописывает с места обрыва. О каждой смене —
    уведомление (что, на что, почему). → (результат, кто писал)."""
    import time

    from engine.core import switches

    who = SUB_ENGINES.get(req.engine, "Claude")
    partial = folder / f"claude_partial_{sig}.txt"
    if partial.is_file() and refusal(partial.read_text(encoding="utf-8")):
        partial.unlink()
    if partial.is_file() and req.fallback:
        # повтор задачи: начало уже написано — дописываем, подписку второй раз не тратим
        return llm(prefix=partial.read_text(encoding="utf-8")), f"{who} + продолжение встроенной нейросетью"
    chain = switches.order_from(req.engine) if req.fallback else [req.engine]
    prev, reason, first_reason = "", "", ""
    notes: list[str] = []  # почему не подошла каждая подписка — в итоговое уведомление
    for n, engine in enumerate(chain):
        name = SUB_ENGINES.get(engine, engine)
        until = claude_blocked_until(engine)
        if until > time.time():
            why = f"лимит подписки до {time.strftime('%H:%M', time.localtime(until))}"
            if not req.fallback:
                raise RewriteError(f"{name}: {why} — включи запасной вариант или подожди")
            step(0.2, f"У {name} {why}")
            prev, reason = engine, why
            first_reason = first_reason or why
            notes.append(f"{name}: {why}")
            continue
        if not _sub_ready(engine):
            from engine.rewrite.engines import plan_problem

            why = "бесплатный тариф" if plan_problem(engine) else "не установлен или не выполнен вход"
            if not req.fallback:
                raise RewriteError(f"{name}: {why} — включи запасной вариант или выбери другую нейросеть")
            log(f"Рерайт: {name} — {why}, пропускаю")
            step(0.2, f"{name}: {why} — беру следующий инструмент")
            prev, reason = engine, why
            first_reason = first_reason or why
            notes.append(f"{name}: {why}")
            continue
        if prev:
            switches.report(task, prev, engine, reason)
            step(0.22, f"Пишу через {name}: у {SUB_ENGINES.get(prev, prev)} {reason}")
        try:
            res = rewrite_claude(prompt, source, words=req.words, model=_model_for(req, engine), cancel=cancel,
                                 progress=lambda p, m: step(0.2 + 0.75 * p, m), engine=engine, plan_check=plan_check,
                                 state_file=_parts_file(folder, engine, sig), documentary=req.section == "slides",
                                 check=check)
        except RewriteError as exc:
            if exc.kind == "limit":
                _block_claude(exc.until, engine)
            if not req.fallback:
                raise
            prev, reason = engine, _why(exc)
            first_reason = first_reason or reason
            notes.append(f"{name}: {reason}")
            step(0.25, f"{name}: {reason} — беру следующий инструмент")
            continue
        if isinstance(res.error, RewriteError) and res.error.kind == "limit":
            _block_claude(res.error.until, engine)
        if not res.complete:
            # сорвался между частями (лимит, сеть) — у текста нет финала: начало сохраняем, дописываем
            partial.write_text(res.story, encoding="utf-8")
            if not req.fallback:
                raise RewriteError(f"{name} оборвал текст на {res.words} словах — включи дописывание встроенной нейросетью")
            cut = _why(res.error) if isinstance(res.error, RewriteError) else "ответ оборвался"
            switches.report(task, engine, "llm", f"{name} оборвался на {res.words} словах ({cut}) — "
                                                 "встроенная дописывает с места обрыва")
            step(0.6, f"{name} оборвался на {res.words} словах — дописываю встроенной нейросетью с места обрыва")
            rest = llm(prefix=res.story)
            rest.corrected = rest.corrected or res.corrected
            return rest, f"{name} + продолжение встроенной нейросетью"
        return res, name if engine == req.engine else f"{name} (у {who} {first_reason})"
    if prev:
        switches.report(task, prev, "llm", "; ".join(notes) or reason)
    step(0.25, "Подписки недоступны — переписываю встроенной нейросетью")
    return llm(), f"встроенная нейросеть (у {who} {first_reason or reason or 'нет доступа'})"
