"""Ролик про конкретных людей — один герой или несколько (актёры, певцы, политики…). Работает в любом
режиме подбора («По смыслу», «Строго первые 2 минуты», «Строго весь ролик»): если ролик про людей,
кадры подбираются так, а не по фразам.

1. LLM читает текст и делит ролик на БЛОКИ — непрерывные куски по героям: «Никулин», «Миронов»,
   «Рыбников и Румянцева» (если кусок про их отношения). Вступление и заключение — единственные
   «общие» куски; посреди ролика общих кусков нет. Блоков немного (до 12 вместе со вступлением и
   заключением), каждый не короче ~1,5 минуты — иначе соседние склеиваются (shape_parts).
2. Названия блоков = главы в описании: «4:10 — Юрий Никулин».
3. На каждого героя — много его фото (Google/Bing, Wikimedia, кадры из его фильмов) и видео (YouTube CC),
   проверка по лицу: на кадре именно он. Коллажи, водяные знаки и крупный текст отсекает зрячая LLM.
4. В блоке героя — только его кадры, без повторов во всём ролике (повтор — только если материала
   не хватило, и тогда медленнее смена кадров, а не те же снимки подряд). Видео расставлены ровно.
5. Стоковых и AI-кадров в роликах про звёзд НЕТ ни при каких условиях (celebrity в разметке, people_guard):
   начало — видео с самим героем, если они нашлись, нет — сразу его лучшие фото. Не хватило фото — добор, потом
   остановка с понятной причиной, а не подбор «по теме».
"""

from __future__ import annotations

import json
import math
import random
import re
import shutil
from concurrent.futures import as_completed
from dataclasses import asdict, dataclass, field
from pathlib import Path

import httpx

from engine.core.jsonish import json_dict
from engine.core.cancel import CancelledError as CancelledErrorBase
from engine.core.cancel import CancelToken
from engine.core.chapters import _clock, timed_sentences
from engine.core.logutil import log
from engine.core.spread import spread
from engine.core.threads import ThreadPoolExecutor
from engine.slides import checkpoint as cp
from engine.slides.ffprobe_util import probe_duration
from engine.slides.hook import head_rank
from engine.slides.media_pipeline import MediaError, MediaRequest, MediaStageResult, _build_clients
from engine.slides.people_guard import CAST_VERSION, STARS_NAME
from engine.slides import pool_floor
from engine.slides.paths import AUDIO_NAME, SCRIPT_NAME, TIMELINE_NAME, TIMINGS_NAME
from engine.slides.story_context import StoryContext
from engine.slides.theme_plan import ThemePlan, ensure_theme_plan

IMAGE_HOLD = 4.5  # секунд на фото (если снимков много)
IMAGE_HOLD_TARGET = 6.0  # на сколько секунд фото рассчитан запас при подборе
IMAGE_HOLD_MAX = 8.0  # снимков мало — держим дольше, но не больше
VIDEO_MAX = 6.0
# начало ролика цепляет динамикой: первые OPEN_SEC — подряд видео с самим героем, сколько нашлось (до OPEN_VIDEOS).
# Нет ни одного — сразу его лучшие фото. Чужие и стоковые видео сюда не ставим никогда.
OPEN_SEC = 60.0
OPEN_VIDEOS = 8
TOPUP_ROUNDS = 4  # кругов добора фото: разные слова, имя латиницей
FEW_PHOTOS = 8  # у незнаменитого героя (бабушка звезды) фото меньше — блок дополняют фото главной звезды
MAX_CHAPTERS_TOTAL = 12  # блоков вместе со вступлением и заключением
EDGE_MIN_SEC = 15.0  # вступление/заключение короче — присоединяются к соседнему блоку
MIN_BLOCK_RANGE = (45.0, 100.0)  # самый короткий блок героя: длина ролика / 12, но в этих пределах
JUDGE_THREADS = 18
STAR_WORKERS = 5  # героев ищем одновременно (поиск картинок через браузер: больше — Bing рвёт соединение)
_MODEL_TRIES = 3
# слова в причине отказа LLM, из-за которых фото звезды не берём (лицо — проверено по лицу)
_BAD_LOOK = ("watermark", "logo", "text", "caption", "subtitle", "collage", "split", "meme", "screenshot", "poster")

Part = tuple[int, tuple[int, ...]]  # (номер фразы, где блок начинается; id героев блока — пусто = общий кусок)
Span = tuple[float, float, tuple[int, ...]]  # (начало, конец, id героев)

_SYSTEM = """\
Ты редактор документальных роликов о знаменитостях. По тексту ролика с пронумерованными фразами
определяешь, кто его герои, и делишь ролик на блоки по героям. Отвечаешь только JSON."""


def min_block_sec(duration: float) -> float:
    lo, hi = MIN_BLOCK_RANGE
    return max(lo, min(hi, duration / 12))


def _prompt(sents: list[tuple[float, str]], *, duration: float, hint: str = "") -> str:
    lines = [f"[{i}] {_clock(t)} {s[:170]}" for i, (t, s) in enumerate(sents)]
    min_sec = round(min_block_sec(duration))
    return (
        "Ролик о знаменитостях (актёры, певцы, политики, спортсмены…). Надо понять, кто его главные герои, "
        "и разделить ролик на БЛОКИ — по одному на героя. К каждому блоку потом подбираются фото ТОЛЬКО его героя, "
        "а названия блоков станут главами в описании видео.\n\n"
        "1. Герои — люди, которым посвящены отдельные большие куски рассказа (не те, кого упомянули мимоходом). "
        "Ролик про одного человека — один герой. Если ролик не о людях как личностях (их жизнь, карьера, отношения, "
        "скандалы), а о событии, войне, стране, открытии, природе — people=false и пустой список stars.\n"
        "   Скандал, суд, увольнение, закулисье, концерт или театр, где главные действующие лица — известные артисты, "
        "ведущие, продюсеры, — это ролик О ЛЮДЯХ: people=true, назови этих известных людей героями.\n"
        "   СОБЫТИЕ ВОКРУГ ИЗВЕСТНОГО ЧЕЛОВЕКА — тоже ролик о нём, даже если в тексте больше говорят о безымянных "
        "участниках, а его самого называют пару раз: «Толпа окружила Эрнста» — герой Эрнст; митинг, утечка, драка у дома "
        "звезды — герой эта звезда. Герои тогда — известные люди из названия, с обложки и те, из-за кого всё происходит "
        "(1–4 человека), и блоки целиком делятся между ними: безымянных людей, зевак и сотрудников героями не делай. "
        "people=false — только когда ролик вообще не держится на известных людях: страна, город, природа, техника, "
        "марка машин, война, быт. Знаменитость, упомянутая там для примера, героем не становится.\n"
        "2. Блок — НЕПРЕРЫВНЫЙ кусок текста, где рассказ именно про этого героя. Всё, что в нём сказано про других людей, "
        "остаётся внутри блока (они — фон, их фото не нужны). Если кусок целиком про отношения двух-трёх людей "
        "(дуэт, вражда, дружба, общая работа) и разделить по героям нельзя — это один блок со списком их id.\n"
        "   • Блоки идут по порядку текста и вместе покрывают весь ролик без дыр: каждая фраза — в каком-то блоке.\n"
        "   • «Общих» кусков (stars: []) посреди ролика НЕТ. Пока рассказ идёт про героя (переходы между историями, "
        "рассуждения, призыв подписаться) — это его блок. Пустой stars — только вступление в самом начале (тема ролика, "
        "до рассказа о первом герое) и заключение в самом конце.\n"
        f"   • Блоков НЕ БОЛЬШЕ {MAX_CHAPTERS_TOTAL} вместе с вступлением и заключением. Каждый блок героя — не короче "
        f"~{min_sec} секунд ролика (смотри метки времени): короткие эпизоды присоединяй к соседнему блоку, не дроби.\n"
        "   • Герои не «прыгают»: если рассказ про А на пару фраз упомянул Б и вернулся к А — всё это один блок А.\n"
        "   • Героев много (например 8) — блоков примерно столько же, по одному на героя. Герой один — блоки по этапам "
        "его жизни или сюжета (не больше 8), в каждом stars: [его id].\n"
        "3. Для каждого героя:\n"
        "- name — имя и фамилия в именительном падеже на языке текста («Юрий Никулин»);\n"
        "- latin — имя латиницей, как его пишут в мире («Yuri Nikulin»);\n"
        "- search — как его чаще всего ищут в поиске картинок (обычно полное имя на языке его страны; "
        "если так зовут и других известных людей — как ищут именно этого: «Баба Ванга»);\n"
        "- kind — photo, если есть его настоящие фотографии (жил после ~1840), иначе pre_photo;\n"
        "- years — годы жизни или эпоха («1921–1997»);\n"
        "- who — кто это, коротко: профессия и страна («советский актёр театра и кино», «болгарская ясновидящая»). "
        "По этим словам ищутся его фото, чтобы не попал тёзка — бери то, что следует из текста ролика;\n"
        "- works — до 5 фильмов, ролей, песен, спектаклей или событий, которые в ролике связаны именно с ним "
        "(по ним ищутся кадры из фильмов и со съёмок; названия как их знают зрители: «Д'Артаньян и три мушкетёра»). "
        "Только то, что действительно названо в тексте;\n"
        "- celebrity — true, если это публичная звезда: актёр, певец, музыкант, танцовщик, режиссёр, писатель, художник, "
        "телеведущий, продюсер, блогер, модель, спортсмен, современный политик; false — если нет: родственник звезды, "
        "сам не известный, инженер, учёный, изобретатель, военный, историческая личность;\n"
        "- doubt — пусто; заполняй, только если даже по тексту непонятно, какой из двух реальных людей с таким "
        "именем имеется в виду (перечисли обоих коротко).\n"
        "Тёзки и однофамильцы: ролик обычно однороден — если большинство героев советские артисты, то и этот герой "
        "советский артист той же эпохи, а не современный тёзка. Уточнения пользователя (если есть) — главнее всего.\n"
        + (f"{hint}\n" if hint else "")
        + '\nОтвет: {"people": true, "stars": [{"id": 1, "name": "...", "latin": "...", "search": "...", "kind": "photo", '
        '"years": "...", "who": "...", "works": ["..."], "celebrity": true, "doubt": ""}], '
        '"parts": [{"i": номер фразы, где блок начинается, "stars": [id героев блока; [] — вступление или заключение]}]}\n'
        "Блоки идут по порядку, первый — с фразы [0].\n\n"
        f"Фразы ролика (длительность {_clock(duration)}):\n" + "\n".join(lines)
    )


@dataclass
class Star:
    id: int
    name: str
    latin: str
    search: str
    kind: str = "photo"
    years: str = ""
    who: str = ""  # «советский актёр театра и кино» — поиск фото с уточнением (не тёзка)
    doubt: str = ""
    works: list[str] = field(default_factory=list)  # фильмы/роли/песни из рассказа — по ним ищутся кадры
    celebrity: bool = True  # публичная звезда; не ясно — считаем звездой: тогда никаких стоков


@dataclass
class Cast:
    stars: list[Star]
    parts: list[Part]
    people: bool = True  # ролик о людях как личностях (для тем «история»/«другое» это условие включения)

    @property
    def strict(self) -> bool:
        """Ролик про звёзд: только их фото и видео, запасного подбора «по теме» нет."""
        return any(s.celebrity for s in self.stars)


def doubt_message(doubts: list[str], where: str) -> str:
    return ("Не уверен, о ком именно речь — есть тёзки или однофамильцы:\n" + "\n".join(f"• {d}" for d in doubts)
            + f"\nУточни {where}, например «Андрей Миронов (советский актёр)», и запусти снова.")


class CastDoubt(MediaError):
    """Непонятно, какой из двух реальных людей имеется в виду — спрашиваем пользователя."""


def plan_cast(llm: tuple[str, str, str], sents: list[tuple[float, str]], *, duration: float = 0.0, hint: str = "",
              confirm_empty: bool = False) -> Cast:
    """Герои и блоки ролика. Не вышло — MediaError. confirm_empty — ролик точно о человеке: ответ «героев нет»
    должна подтвердить вторая модель (иначе ролик про звезду ушёл бы в подбор «по теме», со стоками)."""
    from engine.slides import llm_models
    from engine.slides.llm_client import LLMClient

    duration = duration or (sents[-1][0] + 20.0 if sents else 0.0)
    key, base, model = llm
    notes = stars_notes()
    user = _prompt(sents, duration=duration, hint=hint) + (
        f"\n\nУТОЧНЕНИЯ ПОЛЬЗОВАТЕЛЯ О ГЕРОЯХ (главнее всего):\n{notes[:3000]}" if notes else "")
    last = ""
    empty = 0
    for use in list(dict.fromkeys([m for m in [model, *llm_models.chain(base, key, "smart")] if m]))[:_MODEL_TRIES]:
        client = None
        try:
            client = LLMClient(key, use, base)
            raw = client.complete(label="stars_cast", system=_SYSTEM, user=user)
            cast = _parse_cast(raw, len(sents))
            if cast.stars and cast.parts:
                doubts = [f"{s.name}: {s.doubt}" for s in cast.stars if s.doubt]
                if doubts:
                    # спрашиваем, а не берём наугад: уточнение — в поле «Кто эти люди», потом «Продолжить»
                    raise CastDoubt(doubt_message(doubts, "в поле «Кто эти люди» (Стоковые слайды → «Подбор кадров»), "
                                                          "потом нажми «Продолжить»"))
                cast.parts = shape_parts(cast.parts, sents, duration)
                used = {i for _p, ids in cast.parts for i in ids}
                cast.stars = [s for s in cast.stars if s.id in used]
                log("Люди: " + "; ".join(f"{s.name} — {s.who or '?'} ({s.years})" for s in cast.stars))
                return cast
            if re.search(r'"stars"\s*:\s*\[\s*\]', raw or ""):
                empty += 1
                if confirm_empty and empty < 2:
                    log("Люди: модель не нашла героев в ролике о человеке — переспрашиваю другую")
                    last = "LLM не нашёл героев в тексте"
                    continue
                log("Люди: в тексте нет героев, которым посвящены части ролика")
                return Cast([], [], people=False)  # ответ «героев нет» — тоже ответ, другую модель не спрашиваем
            last = "LLM не нашёл героев в тексте"
        except MediaError:
            raise
        except Exception as exc:
            last = str(exc)[:200]
            log(f"Люди: модель {use} не разметила текст ({last})")
        finally:
            if client is not None:
                client.close()
    raise MediaError(f"Не удалось разобрать, о ком ролик: {last}")


def _ids_of(raw, known: set[int]) -> tuple[int, ...]:
    out: list[int] = []
    for x in raw if isinstance(raw, list) else [raw]:
        try:
            i = int(x)
        except (TypeError, ValueError):
            continue
        if i in known and i not in out:
            out.append(i)
    return tuple(out)


# Профессия публичного человека в «кто это». Пометке celebrity=false от нейросети у такого героя не верим: малоизвестная
# актриса без пометки ушла бы в подбор «по теме» — сток вместо неё
_ARTIST = re.compile(r"\b(?:актёр|актер|актрис|певец|певиц|певц|артист|музыкант|композитор|балерин|танцовщи|режисс[её]р|"
                     r"телеведущ|радиоведущ|ведущ(?:ий|ая)\b|продюсер|фигурист|спортсмен|футболист|хоккеист|гимнаст|модель\b|блогер|"
                     r"поэт|писател|юморист|комик|художник|художниц|живопис|портретист|скульптор|модельер|дизайнер|фотограф|журналист|"
                     r"критик|шоумен|шоувумен|светск|тиктокер|рэпер|диджей|actor|actress|singer|musician|dancer|film director|painter|"
                     r"artist|journalist|tv host|tv presenter)", re.I)
_RELATIVE = re.compile(r"^\W*(?:\w+\s+)?(?:муж|жена|сын|дочь|мать|отец|брат|сестра|вдова|вдовец|внук|внучка|супруг|супруга)\b", re.I)


def _is_artist(who: str) -> bool:
    """«российская актриса театра» — да; «муж актрисы, инженер» — нет (известен не он)."""
    return bool(_ARTIST.search(who)) and not _RELATIVE.search(who)


# известны делом, а не как публичные персоны: в роликах о технике, войне и истории нужны и другие кадры
_NOT_STAR = re.compile(r"инженер|конструктор|изобретат|уч[её]н|физик|химик|математик|биолог|врач|программист|основател|предпринимат|"
                       r"промышленн|военн|генерал|маршал|адмирал|офицер|солдат|л[её]тчик|пилот|полити|президент|диктатор|император|"
                       r"корол|царь|цариц|правител|революцион|полковод|ветеран|моряк|матрос|разведчик|вымышлен|fictional|veteran|sailor|soldier|engineer|inventor|scientist|founder|general|officer|pilot|"
                       r"ingenier|científ|inventor|politi", re.I)


def _low(text: str) -> str:
    return text.lower().replace("ё", "е")


def _said(name: str, text: str) -> int:
    """Сколько раз фамилия (или единственное имя) звучит в тексте, в любом падеже: Сафронов → Сафронова, Пугачёва → Пугачёвой."""
    last = (re.findall(r"\w+", _low(name)) or [""])[-1]
    if len(last) < 4:
        return 0
    stem = last[:max(4, len(last) - 2)]
    return sum(1 for w in re.findall(r"\w+", _low(text)) if w.startswith(stem) and len(w) <= len(last) + 3)


TEXT_SAID = 5  # столько раз названный в тексте герой, которому отдана заметная часть рассказа, — тот, о ком ролик
TEXT_SHARE = 0.4


def trust_signs(cast: Cast, cover: str, script: str, n_sents: int) -> None:
    """О ком ролик, решают название, обложка и сам текст, а не одна пометка нейросети celebrity. 23.12.2026: «художник-портретист»
    с пометкой «не звезда» ушёл в виды города. Любой признак — и герой в кадре. Исключение — люди, известные делом
    (инженеры, учёные, военные, политики): ролик может быть о самом деле, их решает прежнее правило."""
    share: dict[int, float] = {}
    starts = [p[0] for p in cast.parts] + [n_sents]
    for k, (_i, ids) in enumerate(cast.parts):
        for sid in ids:
            share[sid] = share.get(sid, 0.0) + max(0, starts[k + 1] - starts[k]) / max(1, n_sents)
    for s in cast.stars:
        if s.celebrity or s.kind != "photo" or _NOT_STAR.search(s.who) or _RELATIVE.search(s.who):
            continue
        signs = []
        if any(_said(n, cover) for n in (s.name, s.latin)):
            signs.append("в названии или на обложке")
        said = max(_said(s.name, script), _said(s.latin, script))
        if said >= TEXT_SAID and share.get(s.id, 0) >= TEXT_SHARE:
            signs.append(f"в тексте назван {said} раз")
        if signs:
            log(f"Люди: {s.name} — {', '.join(signs)}: ролик о нём, беру только его фото")
            s.celebrity = True


def lost_person(run_dir: Path, script: str, *, subject: str, people: list[str], known: list[Star], thing: bool) -> str:
    """Подбор уходит «по теме» (сток, виды), а ролик на деле о человеке? → кто потерялся; пусто — всё верно.
    Последняя проверка перед стоком, без нейросети: имена с обложки и из названия сверяются с текстом."""
    cover = _read_cover(run_dir)
    by_deed = [s for s in known if _NOT_STAR.search(s.who) and not _ARTIST.search(s.who)]  # инженер, полководец: ролик о самом деле — можно по теме
    if subject != "history" or _star_words(script):
        for name in cover.get("names") or []:
            if any(_said(s.name, name) or _said(s.latin, name) for s in by_deed):
                continue
            if _said(name, script) and (_said(name, str(cover.get("title") or "")) or (_said(name, script) >= TEXT_SAID and not thing)):
                return str(name)
    if subject == "person" and people and not by_deed:
        who = people[0]
        if _ARTIST.search(who) or (not _NOT_STAR.search(who) and _star_words(script)):
            return who
    return ""


def _read_cover(run_dir: Path) -> dict:
    try:
        raw = json.loads((run_dir / "cover_people.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _star_words(script: str) -> bool:
    """Текст держится на артистах: слова об их профессии встречаются часто."""
    return sum(1 for w in _ARTIST.findall(script) if not w.lower().startswith(("модель", "ведущ"))) >= 8  # «модель» — и про машины


def _parse_cast(raw: str, n_sents: int) -> Cast:
    data = json_dict(raw)
    stars: list[Star] = []
    for s in data.get("stars") or []:
        if not isinstance(s, dict):
            continue
        try:
            sid = int(s.get("id"))
        except (TypeError, ValueError):
            continue
        name = str(s.get("name") or "").strip()
        if sid <= 0 or not name or any(x.id == sid for x in stars):
            continue
        kind = "pre_photo" if str(s.get("kind") or "").strip().lower() == "pre_photo" else "photo"
        works = [" ".join(str(w).split())[:80] for w in (s.get("works") or []) if str(w).strip()] if isinstance(s.get("works"), list) else []
        stars.append(Star(sid, name, str(s.get("latin") or name).strip(), str(s.get("search") or name).strip(),
                          kind, str(s.get("years") or "").strip(), str(s.get("who") or "").strip(),
                          str(s.get("doubt") or "").strip(), works[:5], s.get("celebrity") is not False))
    if not any(x.celebrity for x in stars):  # «звёзд нет», а герой — актриса: ролик про неё, стокам дороги нет
        for x in stars:
            x.celebrity = _is_artist(x.who)
    known = {s.id for s in stars}
    parts: list[Part] = []
    for p in data.get("parts") or []:
        if not isinstance(p, dict):
            continue
        try:
            i = int(p.get("i"))
        except (TypeError, ValueError):
            continue
        if not 0 <= i < n_sents:
            continue
        ids = _ids_of(p["stars"], known) if "stars" in p else _ids_of(p.get("star") or [], known)  # старый формат — один герой
        parts.append((i, ids))
    parts.sort(key=lambda x: x[0])
    if parts and parts[0][0] != 0:
        parts.insert(0, (0, ()))
    # одна и та же фраза — последний ответ; подряд один и тот же состав — один блок
    merged: list[Part] = []
    for i, ids in parts:
        if merged and merged[-1][0] == i:
            merged[-1] = (i, ids)
        elif not merged or merged[-1][1] != ids:
            merged.append((i, ids))
    used = {sid for _i, ids in merged for sid in ids}
    people = data.get("people")
    return Cast([s for s in stars if s.id in used], merged, people=bool(stars) if people is None else bool(people))


# ---------- блоки: сколько их и какой длины ----------


def part_times(parts: list[Part], sents: list[tuple[float, str]], end: float) -> list[Span]:
    """Блоки по фразам → отрезки ролика (начало, конец, id героев)."""
    out: list[Span] = []
    for k, (i, ids) in enumerate(parts):
        t0 = 0.0 if k == 0 else sents[i][0]
        t1 = sents[parts[k + 1][0]][0] if k + 1 < len(parts) else end
        if t1 - t0 > 0.3:
            out.append((round(t0, 3), round(t1, 3), ids))
    return out


def _union(first: list[int], second: list[int]) -> list[int]:
    return [*first, *[x for x in second if x not in first]]


def shape_parts(parts: list[Part], sents: list[tuple[float, str]], end: float, *,
                max_total: int = MAX_CHAPTERS_TOTAL) -> list[Part]:
    """Блоки как их разметила LLM → блоки, пригодные для глав и подбора кадров:
    общих кусков посреди ролика нет (отходят предыдущему герою), совсем короткие блоки склеены с соседними
    (если рассказ про пару героев — это один блок на двоих), всего блоков не больше max_total."""
    if not parts or not sents:
        return parts
    min_sec = min_block_sec(end)
    # [номер фразы начала, [id], начало, конец]
    blocks: list[list] = []
    for k, (i, ids) in enumerate(parts):
        t0 = 0.0 if k == 0 else sents[i][0]
        t1 = sents[parts[k + 1][0]][0] if k + 1 < len(parts) else end
        blocks.append([i, list(ids), t0, max(t0, t1)])

    def same_ids(a, b) -> bool:
        return a[1] == b[1]

    def merge_equal() -> None:
        k = 1
        while k < len(blocks):
            if same_ids(blocks[k - 1], blocks[k]):
                blocks[k - 1][3] = blocks[k][3]
                del blocks[k]
            else:
                k += 1

    def absorb(k: int, into: int) -> None:
        """Блок k целиком присоединяется к соседнему into (k±1): состав героев — по порядку, границы — внешние."""
        a, b = (into, k) if into < k else (k, into)
        blocks[a][1] = _union(blocks[a][1], blocks[b][1])
        blocks[a][3] = blocks[b][3]
        del blocks[b]

    merge_equal()
    # 1) общие куски посреди ролика — часть предыдущего героя
    k = 1
    while k < len(blocks) - 1:
        if not blocks[k][1]:
            blocks[k - 1][3] = blocks[k][3]
            del blocks[k]
        else:
            k += 1
    merge_equal()
    # 2) слишком короткие вступление и заключение — к соседнему блоку
    if len(blocks) > 1 and not blocks[0][1] and blocks[0][3] - blocks[0][2] < EDGE_MIN_SEC:
        blocks[1][0], blocks[1][2] = blocks[0][0], blocks[0][2]
        del blocks[0]
    if len(blocks) > 1 and not blocks[-1][1] and blocks[-1][3] - blocks[-1][2] < EDGE_MIN_SEC:
        blocks[-2][3] = blocks[-1][3]
        del blocks[-1]

    def hero_idx() -> list[int]:
        return [k for k, b in enumerate(blocks) if b[1]]

    def merge_shortest(only_short: bool) -> bool:
        idx = hero_idx()
        if len(idx) < 2:
            return False
        k = min(idx, key=lambda j: blocks[j][3] - blocks[j][2])
        if only_short and blocks[k][3] - blocks[k][2] >= min_sec:
            return False
        near = [j for j in (k - 1, k + 1) if j in idx]
        if not near:
            return False
        # сосед, с которым есть общий герой, иначе более короткий — длины выравниваются
        into = max(near, key=lambda j: (len(set(blocks[j][1]) & set(blocks[k][1])), -(blocks[j][3] - blocks[j][2])))
        absorb(k, into)
        return True

    while merge_shortest(True):
        merge_equal()
    while len(blocks) > max_total and merge_shortest(False):
        merge_equal()
    blocks[0][0] = 0
    return [(int(b[0]), tuple(b[1])) for b in blocks]


# ---------- кадры героев ----------


def stars_notes() -> str:
    """Уточнения пользователя о героях («Андрей Миронов — советский актёр»): поле в разделе слайдов.
    Читаются свежими (не из снимка задачи): вписал уточнение — «Продолжить» сразу его учтёт."""
    from engine.core.config import load_config

    return str(load_config().get("stars_notes") or "").strip()


def anchor_queries(star: Star, name: str) -> list[str]:
    """Точные запросы: имя + кто это + годы жизни. По ним выдача — почти только нужный человек,
    тёзка или однофамилец (актёр вместо певца, мужчина вместо Ванги) туда не попадает."""
    out: list[str] = []
    if star.who:
        out += [f"{name} {star.who}", f"{name} {star.who} фото"]
    if star.years:
        out.append(f"{name} {star.years}")
    if star.who and star.years:
        out.append(f"{name} {star.who} {star.years}")
    return list(dict.fromkeys(out))


_RU_LOOKS = ("в молодости", "кадр из фильма", "на съёмках", "на сцене", "интервью", "с коллегами", "в зрелые годы", "портрет")
_EN_LOOKS = ("young", "film still", "on set", "on stage", "interview", "with colleagues", "older", "portrait")


def variant_queries(star: Star, name: str) -> list[str]:
    """Разные снимки одного героя: молодым и зрелым, на съёмках, на сцене, кадры из его фильмов.
    Фильмы и роли — из рассказа (works): «Боярский в фильме «Д'Артаньян…»» — это и есть «по смыслу»."""
    cyr = bool(re.search("[а-яё]", name, re.I))
    out: list[str] = []
    for w in star.works[:5]:
        out += [f"{name} {w}", f"{name} в фильме {w}" if cyr else f"{name} {w} film still"]
    out += [f"{name} {x}" for x in (_RU_LOOKS if cyr else _EN_LOOKS)]
    return list(dict.fromkeys(out))


_RU_TOPUP = ("", "фото", "актёр", "молодой", "в роли", "с женой", "с коллегами", "фотосессия", "архивное фото", "портрет",
             "на съёмочной площадке", "в театре", "старые фото", "редкие фото", "кадры из фильмов", "1960-е", "1970-е", "1980-е",
             "1990-е", "2000-е", "в зрелом возрасте")
_EN_TOPUP = ("", "photo", "actor", "young", "in role", "with wife", "with colleagues", "photoshoot", "archive photo", "portrait",
             "on set", "on stage", "rare photos", "film stills", "1960s", "1970s", "1980s", "1990s", "2000s", "older")


_RU_MORE = ("биография", "личная жизнь", "концерт", "на премьере", "крупный план", "в детстве", "с детьми", "с друзьями", "улыбается",
            "за кулисами", "на церемонии", "в студии", "чёрно-белое фото", "семейное фото", "последние фото", "2010-е", "2020-е")
_EN_MORE = ("biography", "personal life", "concert", "premiere", "close-up", "childhood", "with children", "with friends", "smiling",
            "backstage", "award ceremony", "in studio", "black and white photo", "family photo", "last photo", "2010s", "2020s")


def topup_queries(star: Star, name: str, more: bool = False) -> list[str]:
    """Добор фото, когда первого прохода не хватило: те же герои, другие слова — другие снимки."""
    cyr = bool(re.search("[а-яё]", name, re.I))
    if more:  # третий и четвёртый круг: первые слова уже искали
        return [f"{name} {x}" for x in (_RU_MORE if cyr else _EN_MORE)]
    out = [f"{name} {x}".strip() for x in (_RU_TOPUP if cyr else _EN_TOPUP)]
    for w in star.works[:5]:
        out += [f"{name} {w} фото" if cyr else f"{name} {w} photo"]
    return list(dict.fromkeys(out))


def _star_plan(plan: ThemePlan, star: Star, name: str, *, extra: bool = False, more_words: bool = False) -> ThemePlan:
    """Запросы на этого героя: его имя, его эпоха (не всего ролика); с уточнением «кто это» — первыми,
    чтобы в выдаче не преобладал тёзка."""
    ctx = StoryContext(era=star.years or plan.context.era, place="", characters=[name],
                       subject="person", person_era=star.kind)
    hinted = anchor_queries(star, name)
    more = topup_queries(star, name, more_words) if extra else variant_queries(star, name)
    return ThemePlan(context=ctx, summary=plan.summary, video_queries=hinted[:1], image_queries=[*hinted, *more])


def collect_star(
    http: httpx.Client,
    clients: dict,
    plan: ThemePlan,
    star: Star,
    *,
    seconds: float,
    run_dir: Path,
    cancel: CancelToken | None,
    heroes: int = 2,
) -> tuple[list[dict], list[dict]]:
    """Фото и видео одного героя (только с его лицом) → (videos, images), пути от run_dir.
    Мало фото — добор: имя латиницей, потом те же поиски другими словами."""
    target = photo_targets(seconds, heroes)[0]
    videos, images = _collect_by_name(http, clients, plan, star, star.search, seconds=seconds, run_dir=run_dir,
                                      cancel=cancel, heroes=heroes)
    if len(images) < target // 2 and star.latin and star.latin.lower() != star.search.lower():
        log(f"Люди: {star.name} — по «{star.search}» фото мало ({len(images)}), добираю по «{star.latin}»")
        v2, i2 = _collect_by_name(http, clients, plan, star, star.latin, seconds=seconds, run_dir=run_dir,
                                  cancel=cancel, heroes=heroes, subdir=f"s{star.id:02d}b")
        videos, images = [*videos, *v2], [*images, *i2]
    log(f"Люди: {star.name} — фото {len(images)}, видео {len(videos)} (на {seconds:.0f}с)")
    return videos, images


def top_up_star(http, clients, plan: ThemePlan, star: Star, *, seconds: float, run_dir: Path, cancel: CancelToken | None,
                heroes: int, round_no: int, missing: int) -> list[dict]:
    """Добор фото героя другими запросами (без кавычек, десятилетия, «с коллегами»…) → новые фото."""
    # круги 1 и 3 — имя как его ищут, 2 и 4 — латиницей (другая выдача); 3 и 4 — другие слова
    name = star.latin if round_no % 2 == 0 and star.latin else star.search
    _v, images = _collect_by_name(http, clients, plan, star, name, more_words=round_no > 2, seconds=seconds, run_dir=run_dir, cancel=cancel,
                                  heroes=heroes, subdir=f"s{star.id:02d}t{round_no}", extra=True, image_need=max(12, missing))
    return images


def photo_targets(seconds: float, heroes: int) -> tuple[int, int]:
    """Сколько фото и видео искать на героя. Фото — на всё время героя с запасом (меньше повторов): один герой —
    до 150, много героев — до 60 на каждого. Видео: на ролик в целом должно быть 10–15."""
    cap = 150 if heroes <= 1 else (70 if heroes <= 3 else 60)
    image_need = max(14, min(cap, math.ceil(seconds / IMAGE_HOLD_TARGET)))
    if seconds < 90:
        video_need = 0
    elif heroes <= 1:
        video_need = min(12, max(2, round(seconds / 120)))
    else:
        video_need = min(4, 1 + int(seconds // 180))
    return image_need, video_need


def _collect_by_name(http, clients, plan: ThemePlan, star: Star, name: str, *, seconds: float, run_dir: Path,
                     cancel: CancelToken | None, heroes: int = 2, subdir: str = "", extra: bool = False,
                     image_need: int | None = None, more_words: bool = False) -> tuple[list[dict], list[dict]]:
    from engine.slides.person_media import collect_person_pool

    pool = run_dir / "pool" / (subdir or f"s{star.id:02d}")
    trials, frames = pool / "_trials", pool / "_frames"
    shutil.rmtree(pool, ignore_errors=True)
    trials.mkdir(parents=True, exist_ok=True)
    frames.mkdir(parents=True, exist_ok=True)
    want, video_need = photo_targets(seconds, heroes)
    if extra:
        video_need = 0  # добор — только фото
    image_need = math.ceil((image_need or want) * 1.3)  # запас: коллажи и фото с надписями потом уберёт проверка LLM
    try:
        videos, images, _rv, _ri = collect_person_pool(
            http, clients, _star_plan(plan, star, name, extra=extra, more_words=more_words), name=name, anchors=anchor_queries(star, name),
            kind="photo" if star.kind == "photo" else "ancient",
            rng=random.Random(star.id), pool=pool, trials=trials, frames=frames, cancel=cancel,
            progress=lambda _p, m: log(f"{star.name}: {m}"), pct_lo=0.0, pct_hi=1.0,
            image_need=image_need, video_need=video_need,
            max_images_queries=26, max_cands=min(260, max(140, image_need * 3)), only_plan=extra, known_face_only=True,
        )
    finally:
        shutil.rmtree(trials, ignore_errors=True)
        shutil.rmtree(frames, ignore_errors=True)
    for it in [*videos, *images]:
        # collect_person_pool пишет путь от run_dir/pool — делаем от run_dir
        it["path"] = str((pool.parent / it["path"]).relative_to(run_dir))
        it["star"] = star.id
    return videos, images


# герой без единого своего фото: кадры без людей по теме «знаменитости», а не чужое лицо
_NEUTRAL_QUERIES = ("theater stage curtain spotlight", "vintage film camera", "old film reel", "empty cinema hall",
                    "stage lights concert", "microphone on stage", "film clapperboard", "red carpet event lights")

def neutral_media(http: httpx.Client, clients: dict, run_dir: Path, need: int = 8) -> list[dict]:
    """Нейтральные кадры без лиц — только для роликов НЕ про звёзд (учёные, исторические лица)."""
    from engine.slides import faces
    from engine.slides.media_pipeline import _download, _search_source

    dest = run_dir / "pool" / "neutral"
    dest.mkdir(parents=True, exist_ok=True)
    out: list[dict] = []
    for q in _NEUTRAL_QUERIES:
        if len(out) >= need:
            break
        for cand in _search_source(clients, "stocks", q, prefer_video=False, rng=random.Random(len(out)))[:3]:
            path = dest / f"n{len(out):02d}.jpg"
            if not _download(http, cand.download_url, path, retries=2):
                continue
            if faces.face_embeddings(path):
                path.unlink(missing_ok=True)  # на кадре человек — это может быть кто угодно
                continue
            out.append({"path": str(path.relative_to(run_dir)), "kind": "image", "provider": cand.provider,
                        "id": cand.id, "query": q, "star": 0})
            break
    log(f"Люди: нейтральных кадров без людей — {len(out)}")
    return out


def _clean_by_judge(judge, star: Star, items: list[dict], run_dir: Path) -> list[dict]:
    """Фото с крупным текстом, коллажи, водяные знаки — вон (лицо уже проверено по лицу).
    Что нейросеть уже проверяла в прошлых роликах (тот же файл) — не спрашиваем снова: токены и время."""
    if judge is None or not judge.enabled:
        return items
    from engine.slides import judge_cache

    def is_bad(why: str) -> bool:
        return bool(why) and any(w in why.lower() for w in _BAD_LOOK)

    keys: dict[int, str] = {}
    known: dict[int, str] = {}
    for n, it in enumerate(items):
        try:
            keys[n] = judge_cache.fingerprint(run_dir / it["path"])
        except OSError:
            continue
        cached = judge_cache.get(keys[n])
        if cached is not None:
            known[n] = cached

    def one(n: int) -> tuple[int, str]:
        it = items[n]
        try:
            v = judge.pool().rate(run_dir / it["path"], star.search)
        except CancelledErrorBase:
            raise
        except Exception as exc:  # проверка не ответила — фото остаётся (лицо уже сверено), а не теряем героя целиком
            log(f"Люди: {star.name} — проверка кадра не ответила ({str(exc)[:100]}), оставляю")
            return n, ""
        why = (v.reject or "") if v is not None else ""
        if v is not None and n in keys:  # ответ получен — запоминаем (только «плохой вид», не зависящий от героя)
            judge_cache.put(keys[n], why if is_bad(why) else "")
        return n, why

    verdict = dict(known)
    asked = [n for n in range(len(items)) if n not in known]
    # потоков много: листы по 6 кадров уходят в LLM параллельно (при 8 потоках в полёте был один запрос — ~70 с на героя)
    with ThreadPoolExecutor(max_workers=JUDGE_THREADS) as ex:
        for n, why in ex.map(one, asked):
            verdict[n] = why
    judge_cache.flush()
    if known:
        log(f"Люди: {star.name} — из памяти {len(known)} из {len(items)} кадров, нейросети отправлено {len(asked)}")

    keep: list[dict] = []
    for n, it in enumerate(items):
        why = verdict.get(n, "")
        if is_bad(why):
            log(f"Люди: {star.name} — убрал фото ({why})")
            (run_dir / it["path"]).unlink(missing_ok=True)
            continue
        keep.append(it)
    return keep


def _clean_videos(judge, star: Star, videos: list[dict], run_dir: Path) -> list[dict]:
    """Видео героя — только чистые: ни слайдов с цитатами, ни титров, ни рамок, ни коллажей. Видео желательны, но не
    обязательны, поэтому строго: проверка не ответила или нашла любой изъян — видео не берём, пойдут фото."""
    if not videos:
        return []
    if judge is None or not judge.enabled:
        log(f"Люди: {star.name} — видео проверить нечем, ставлю фото")
        for it in videos:
            (run_dir / it["path"]).unlink(missing_ok=True)
        return []
    from engine.slides.theme_media import _extract_frames

    def flaw(n: int) -> str:
        it = videos[n]
        frames = run_dir / "pool" / f"_look{star.id:02d}_{n:02d}"
        frames.mkdir(parents=True, exist_ok=True)
        try:
            shots = _extract_frames(run_dir / it["path"], frames, float(it.get("duration") or VIDEO_MAX))
            if not shots:
                return "кадры не извлеклись"
            for shot in shots:
                v = judge.pool().rate(shot, star.search)
                if v is None or v.reject:
                    return (v.reject if v is not None else "") or "проверка не ответила"
            return ""
        except CancelledErrorBase:
            raise
        except Exception as exc:
            return f"проверка не ответила: {str(exc)[:80]}"
        finally:
            shutil.rmtree(frames, ignore_errors=True)

    with ThreadPoolExecutor(max_workers=min(6, len(videos))) as ex:
        flaws = list(ex.map(flaw, range(len(videos))))
    keep: list[dict] = []
    for it, why in zip(videos, flaws):
        if why:
            log(f"Люди: {star.name} — убрал видео ({why})")
            (run_dir / it["path"]).unlink(missing_ok=True)
        else:
            keep.append(it)
    return keep


def dedupe_media(media: dict[int, list[dict]], run_dir: Path, order: list[int]) -> int:
    """Одна и та же фотография не должна попасть двум героям (групповой снимок, дубли с разных сайтов):
    остаётся у того, кто раньше в ролике. → сколько убрано."""
    from engine.slides.look import DUP_BITS, hamming, image_hash

    kept: list[int] = []
    dropped = 0
    for sid in order:
        fresh: list[dict] = []
        for it in media.get(sid, []):
            if it.get("kind") == "video":
                fresh.append(it)
                continue
            h = image_hash(run_dir / it["path"])
            if h is not None and any(hamming(h, k) <= DUP_BITS for k in kept):
                (run_dir / it["path"]).unlink(missing_ok=True)
                dropped += 1
                continue
            if h is not None:
                kept.append(h)
            fresh.append(it)
        media[sid] = fresh
    return dropped


# ---------- ряд кадров ----------


def _slot(it: dict, t: float, dur: float, names: dict[int, str]) -> dict:
    return {
        "kind": it.get("kind", "image"), "path": it["path"], "start": round(t, 3), "end": round(t + dur, 3),
        "duration": round(dur, 3), "query": it.get("query", ""), "text": "", "provider": it.get("provider", ""),
        "id": it.get("id", ""), "source_title": it.get("source_title", ""),
        "source_author": it.get("source_author", ""), "fit": 10, "score": 1.0, "weak": False,
        "fallback": False, "phase": "stars", "star": names.get(it.get("star"), ""),
    }


def _round_robin(lists: list[list[dict]]) -> list[dict]:
    out: list[dict] = []
    for k in range(max((len(x) for x in lists), default=0)):
        out += [x[k] for x in lists if k < len(x)]
    return out


def _interleave(photos: list[dict], videos: list[dict]) -> list[dict]:
    """Видео — ровно по ряду фото, а не кучкой."""
    out = list(photos)
    if not videos:
        return out
    step = len(out) / (len(videos) + 1)
    for j, v in enumerate(videos, 1):
        out.insert(min(len(out), int(round(j * step)) + (j - 1)), v)
    return out


def _vid_len(it: dict) -> float:
    return min(VIDEO_MAX, float(it.get("duration") or VIDEO_MAX))


def _block_plan(photos: list[dict], videos: list[dict], seconds: float) -> tuple[list[dict], float]:
    """Какие кадры взять на seconds секунд и сколько держать фото. Видео — не больше трети времени,
    фото — столько, чтобы без повторов хватило при выдержке IMAGE_HOLD_TARGET…IMAGE_HOLD_MAX."""
    vids: list[dict] = []
    spent = 0.0
    for v in videos:
        if spent + _vid_len(v) > seconds * 0.34:
            break
        vids.append(v)
        spent += _vid_len(v)
    room = max(IMAGE_HOLD, seconds - spent)
    want = max(1, math.ceil(room / IMAGE_HOLD_TARGET))
    take = photos[:want]
    hold = room / max(1, len(take))
    return _interleave(take, vids), max(IMAGE_HOLD, min(IMAGE_HOLD_MAX, hold))


def _lay(seq: list[dict], t0: float, t1: float, hold: float, names: dict[int, str], rng: random.Random,
         recycle: list[dict]) -> list[dict]:
    """Кадры по порядку на отрезок [t0, t1]. Кадров не хватило — докладываем из recycle (повтор последним средством)."""
    slots: list[dict] = []
    t = t0
    queue = list(seq)
    extra = list(recycle)
    while t < t1 - 0.05:
        if not queue:
            if not extra:
                break
            queue = spread(extra, key=lambda it: it["path"], rng=rng, avoid_first=slots[-1]["path"] if slots else None)
        it = queue.pop(0)
        dur = _vid_len(it) if it.get("kind") == "video" else hold
        dur = min(dur, t1 - t)
        if t1 - (t + dur) < 1.5:
            dur = t1 - t  # хвостик — дотягиваем этот кадр до конца блока
        slots.append(_slot(it, t, dur, names))
        t += dur
    return slots


Said = tuple[float, tuple[int, ...]]  # (начало фразы, id героев, названных в ней)
SPEECH_MIN_SEC = 12.0  # короче — кадры не переключаем: герои замелькали бы


def _name_stems(stars: list[Star]) -> dict[int, list[tuple[str, int]]]:
    """Слова имени, по которым героя не спутать с другим: у Валерия и Ирины Меладзе — только имена."""
    def words(s: Star) -> list[str]:
        return [w for w in re.findall(r"[^\W\d_]+", f"{s.name} {s.latin}".lower().replace("ё", "е")) if len(w) > 2]

    def stem(w: str) -> tuple[str, int]:
        return (w[:-1] if len(w) > 3 and w[-1] in "аеиоуыэюяйьaeiouy" else w), len(w) + 2

    all_words = {s.id: words(s) for s in stars}
    out: dict[int, list[tuple[str, int]]] = {}
    for sid, own in all_words.items():
        other = [w for k, ws in all_words.items() if k != sid for w in ws]
        out[sid] = [st for st in map(stem, dict.fromkeys(own))
                    if not any(w.startswith(st[0]) and len(w) <= st[1] for w in other)]
    return out


def who_is_said(sents: list[tuple[float, str]], stars: list[Star]) -> list[Said]:
    """Кого из героев называет каждая фраза (по имени или фамилии в любом падеже)."""
    stems = _name_stems(stars)
    out: list[Said] = []
    for t, text in sents:
        said = re.findall(r"[^\W\d_]+", text.lower().replace("ё", "е"))
        out.append((t, tuple(sid for sid, ss in stems.items()
                             if any(w.startswith(st) and len(w) <= top for w in said for st, top in ss))))
    return out


def widen_parts(times: list[Span], speech: list[Said]) -> list[Span]:
    """Блок размечен на одного героя, а в тексте заметно чаще назван другой (разметка нейросети ошиблась) — кадры
    этого блока пойдут за рассказом, как в общем. На главы ролика не влияет."""
    out: list[Span] = []
    for t0, t1, ids in times:
        n: dict[int, int] = {}
        for t, said in speech:
            if t0 <= t < t1:
                for i in said:
                    n[i] = n.get(i, 0) + 1
        own = max((n.get(i, 0) for i in ids), default=0)
        extra = [i for i in n if ids and i not in ids and n[i] >= max(3, 2 * own)]
        out.append((t0, t1, (*ids, *extra)))
    return out


def speech_spans(speech: list[Said], t0: float, t1: float, ids: tuple[int, ...],
                 media: dict[int, list[dict]]) -> list[Span]:
    """Общий блок → куски «о ком речь сейчас». Имени во фразе нет — рассказ всё ещё о том же. Названы оба — кадры обоих.
    Незнаменитый герой с парой фото показывается вместе с остальными: крутить одно фото минутами нельзя."""
    have = tuple(i for i in ids if media.get(i)) or ids
    rich = {i for i in have if sum(1 for it in media.get(i, []) if it.get("kind") != "video") >= FEW_PHOTOS}

    def frames_for(who: tuple[int, ...]) -> tuple[int, ...]:
        who = tuple(i for i in who if i in have)
        return who if who and set(who) & rich else tuple([*who, *(i for i in have if i not in who)])

    spans: list[list] = [[t0, t1, have]]
    for t, said in speech:
        who = tuple(i for i in said if i in ids)
        if not who or t >= t1:
            continue
        who = frames_for(who)
        if t <= t0 + 0.05:
            spans[0][2] = who
        elif set(who) != set(spans[-1][2]):
            if t - spans[-1][0] < SPEECH_MIN_SEC:  # прошлый кусок мелькнул бы — его время уходит новому герою
                spans[-1][2] = who
            else:
                spans[-1][1] = t
                spans.append([t, t1, who])
    if len(spans) > 1 and t1 - spans[-1][0] < SPEECH_MIN_SEC:
        spans.pop()
        spans[-1][1] = t1
    out: list[Span] = []
    for a, b, who in spans:
        if out and set(out[-1][2]) == set(who):
            out[-1] = (out[-1][0], b, out[-1][2])
        else:
            out.append((a, b, who))
    return out


def build_slots(
    parts: list[Span],
    media: dict[int, list[dict]],
    stars: list[Star],
    *,
    rng: random.Random,
    neutral: list[dict] | None = None,
    speech: list[Said] | None = None,
) -> list[dict]:
    """Блоки героев — только их кадры, ни один не повторяется во всём ролике (если хватило материала);
    вступление и заключение — из того, что осталось. Герой без своих кадров — нейтральные кадры без людей.
    Стоковых видео здесь нет вообще. speech — о ком каждая фраза: в общем блоке (Хабенский и Собчак) кадры идут
    за рассказом, а не вперемешку."""
    names = {s.id: s.name for s in stars}
    shown_at: dict[str, float] = {}  # когда кадр показан последний раз — повторяем самые давние
    used: set[str] = set()
    slots_by_part: dict[int, list[dict]] = {}
    first = min(range(len(parts)), key=lambda k: parts[k][0]) if parts else -1

    def unused(sid: int) -> tuple[list[dict], list[dict]]:
        items = [it for it in media.get(sid, []) if it["path"] not in used]
        ph = [it for it in items if it.get("kind") != "video"]
        vd = [it for it in items if it.get("kind") == "video"]
        rng.shuffle(ph)
        rng.shuffle(vd)
        return ph, vd

    def recycle_pool(ids: tuple[int, ...]) -> list[dict]:
        out = [it for sid in (ids or tuple(media)) for it in media.get(sid, [])]
        return out or list(neutral or [])

    def _open_part(k: int, t0: float, t1: float, ids: tuple[int, ...]) -> float:
        """Первые OPEN_SEC начала — подряд видео с самим героем, сколько есть. Ни одного — начало соберётся из его
        лучших фото. Возвращает, откуда продолжать блок."""
        own = [s.id for s in stars if media.get(s.id)]
        ids = ids or (tuple(own) if len(own) == 1 else ())  # герой один — вступление тоже про него
        vids = _round_robin([[it for it in media.get(sid, []) if it.get("kind") == "video" and it["path"] not in used]
                             for sid in ids])
        room = min(OPEN_SEC, t1 - t0)
        seq: list[dict] = []
        spent = 0.0
        for v in vids:
            if len(seq) >= OPEN_VIDEOS or spent + _vid_len(v) > room + 0.01:
                continue
            seq.append(v)
            spent += _vid_len(v)
        while seq and 0.05 < t1 - (t0 + spent) < 1.5:  # не оставлять огрызок блока меньше полутора секунд
            spent -= _vid_len(seq.pop())
        if not seq:
            return t0
        end = t0 + spent
        lay = _lay(seq, t0, end, IMAGE_HOLD, names, rng, [])
        for sl in lay:
            used.add(sl["path"])
        slots_by_part[k] = lay
        log(f"Люди: начало ролика — {len(lay)} видео с героем подряд ({spent:.0f}с)")
        return lay[-1]["end"] if lay else t0

    def _lay_by_speech(t0: float, t1: float, ids: tuple[int, ...]) -> list[dict]:
        """Общий блок: на каждом куске рассказа — кадры того, о ком он. Своих не хватило — его же самые давние."""
        out: list[dict] = []
        spent = 0.0
        for a, b, who in speech_spans(speech or [], t0, t1, ids, media):
            lists = [unused(sid) for sid in who]
            photos = _round_robin([ph for ph, _v in lists])
            videos = _round_robin([v for _p, v in lists])
            seq: list[dict] = []
            room = b - a
            if videos and spent + _vid_len(videos[0]) <= (b - t0) * 0.34 and _vid_len(videos[0]) <= room:
                seq.append(videos[0])
                spent += _vid_len(videos[0])
                room -= _vid_len(videos[0])
            want = max(1, math.ceil(room / IMAGE_HOLD_TARGET)) if room > 0.05 else 0
            take = photos[:want]
            need = max(0, math.ceil(room / IMAGE_HOLD_MAX) - len(take)) if room > 0.05 else 0
            if need:
                fresh = {it["path"] for it in take}
                old = [it for sid in who for it in media.get(sid, []) if it.get("kind") != "video" and it["path"] not in fresh]
                take += sorted(old, key=lambda it: shown_at.get(it["path"], -1.0))[:need]
            seq = [*seq, *take]
            hold = max(IMAGE_HOLD, min(IMAGE_HOLD_MAX, room / max(1, len(take))))
            pool = recycle_pool(who)
            last = out[-1]["path"] if out else ""
            if not seq or seq[0]["path"] == last:
                seq = [it for it in seq if it["path"] != last] or [it for it in pool if it["path"] != last][:1]
            lay = _lay(seq, a, b, hold, names, rng, pool)
            for sl in lay:
                used.add(sl["path"])
                shown_at[sl["path"]] = sl["end"]
            out += lay
        return out

    # сначала блоки героев (в порядке ролика), потом вступление/заключение из остатка
    order = sorted(range(len(parts)), key=lambda k: (not parts[k][2], k))
    # начало — раньше всех: иначе видео героя уже разошлись бы по середине ролика
    opened = _open_part(first, *parts[first]) if first >= 0 else 0.0
    for k in order:
        t0, t1, ids = parts[k]
        if k == first:
            t0 = opened
            if t1 - t0 < 0.05:
                continue
        seconds = t1 - t0
        if speech and len(ids) > 1 and any(media.get(i) for i in ids):
            slots_by_part.setdefault(k, []).extend(_lay_by_speech(t0, t1, ids))
            continue
        if ids:
            lists = [unused(sid) for sid in ids]
            photos = _round_robin([p for p, _v in lists])
            videos = _round_robin([v for _p, v in lists])
            if not any(media.get(i) for i in ids):  # свои просто кончились — ниже повторятся они же
                log(f"Люди: у «{', '.join(names.get(i, str(i)) for i in ids)}» нет своих фото — ставлю нейтральные кадры без людей")
                photos = [it for it in (neutral or []) if it["path"] not in used] or list(neutral or [])
        else:
            lists = [unused(s.id) for s in stars if media.get(s.id)]
            photos = _round_robin([p for p, _v in lists])
            videos = _round_robin([v for _p, v in lists])
        if k == first:
            photos = sorted(photos, key=lambda it: -head_rank(it))  # начало — лучшие по качеству фото
        seq, hold = _block_plan(photos, videos, seconds)
        lay = _lay(seq, t0, t1, hold, names, rng, recycle_pool(ids))
        for sl in lay:
            used.add(sl["path"])
        slots_by_part.setdefault(k, []).extend(lay)
    return [sl for k in range(len(parts)) for sl in slots_by_part.get(k, [])]


# ---------- стадия целиком ----------


def _cover_hint(run_dir: Path, req: MediaRequest) -> str:
    """Кто изображён на обложке оригинала — подсказка, о скольких и каких людях ролик. Нет ссылки/обложки — пусто."""
    from engine.slides.paths import SOURCE_NAME

    f = run_dir / SOURCE_NAME
    try:
        url = str(json.loads(f.read_text(encoding="utf-8")).get("url") or "").strip()
    except (OSError, ValueError, AttributeError):
        return ""
    if not url:
        return ""
    cache = run_dir / "cover_people.json"
    try:
        saved = json.loads(cache.read_text(encoding="utf-8"))
        if isinstance(saved.get("names"), list):
            return _cover_line(saved["names"], str(saved.get("title") or ""))
    except (OSError, ValueError, AttributeError):
        pass
    title = ""
    try:
        from engine.publish.cover import _ask_image, youtube_original

        title, image, _lang = youtube_original(url)
        if not image:
            return _cover_line([], title)
        data = _ask_image(
            (req.llm_api_key, req.llm_base_url or "", req.llm_model or ""), "stars_cover",
            "Ты опознаёшь известных людей на обложке видео. Отвечаешь только JSON.",
            f"Название ролика: «{title}».\nКто из известных людей изображён на обложке? Называй только тех, "
            'кого уверенно узнаёшь по лицу или кто подписан на обложке. Ответ: {"names": ["Имя Фамилия", …]}',
            image)
        names = [" ".join(str(n).split())[:60] for n in (data.get("names") or []) if str(n).strip()][:15]
        cache.write_text(json.dumps({"names": names, "title": title}, ensure_ascii=False), encoding="utf-8")
        return _cover_line(names, title)
    except Exception as exc:  # подсказка — не повод ронять подбор
        log(f"Люди: обложку оригинала не разобрал ({str(exc)[:120]})")
        return _cover_line([], title)  # «Сын Елены Яковлевой…»: название само говорит, о ком ролик


def _title_person(run_dir: Path, script: str) -> bool:
    """Тема не назвала людей, но имя и фамилия из названия донора звучат в тексте («Обыск у Никаса Сафронова») — разметку по
    героям всё же спросить. Без нейросети: только название ролика."""
    from engine.publish.cover import youtube_original
    from engine.slides.paths import SOURCE_NAME

    try:
        url = str(json.loads((run_dir / SOURCE_NAME).read_text(encoding="utf-8")).get("url") or "").strip()
        title = str(_read_cover(run_dir).get("title") or "") or (youtube_original(url, with_image=False)[0] if url else "")
    except Exception as exc:  # noqa: BLE001 — подсказка, не повод ронять подбор
        log(f"Люди: название донора не прочиталось ({str(exc)[:100]})")
        return False
    text = _low(script)
    for first, last in re.findall(r"\b([A-ZА-ЯЁ][a-zа-яё]{2,})\s+(?=([A-ZА-ЯЁ][a-zа-яё]{3,})\b)", title):
        a, b = _low(first)[:-1], _low(last)[:max(4, len(last) - 2)]
        if len(re.findall(rf"\b{re.escape(a)}\w{{0,3}}\s+{re.escape(b)}\w{{0,4}}\b", text)) >= 2:
            return True
    return False


def _cover_line(names: list, title: str = "") -> str:
    names = [str(n) for n in names if str(n).strip()]
    head = f"Название оригинального ролика: «{title}». " if title else ""
    if not names:
        return head.strip()
    return head + (f"ПОДСКАЗКА: на обложке оригинального ролика изображены {len(names)} чел.: {', '.join(names)}. "
            "Обычно это и есть главные герои ролика — сверь с текстом и сделай блоки по ним.")


def collect_people_timeline(
    req: MediaRequest,
    *,
    cancel: CancelToken | None = None,
    on_progress=None,
) -> MediaStageResult | None:
    """Ролик про конкретных людей (любой режим подбора) — на блок про каждого только его фото.
    None — ролик не про людей, героев в тексте нет или ни одного их фото не нашлось: подбор идёт
    по выбранному режиму как обычно. Не ясно, кто из тёзок, — CastDoubt (спрашиваем пользователя)."""

    def progress(pct: float, msg: str) -> None:
        log(msg)
        if on_progress:
            on_progress(pct, msg)

    run_dir = req.run_dir
    script = (run_dir / SCRIPT_NAME).read_text(encoding="utf-8") if (run_dir / SCRIPT_NAME).is_file() else ""
    if not (req.llm_api_key or "").strip() or not script.strip() or not (run_dir / TIMINGS_NAME).is_file():
        return None
    from engine.core.chapters import read_words
    from engine.slides.source_mix import subject_of
    from engine.slides.theme_media import _llm

    voice = run_dir / AUDIO_NAME
    words = read_words(run_dir / TIMINGS_NAME)
    end = probe_duration(voice) if voice.is_file() else float((words or [{}])[-1].get("end") or 0)
    sents = timed_sentences(script, words, end)
    llm = (req.llm_api_key, req.llm_base_url or "", req.llm_model or "")

    progress(0.03, "Тема ролика…")
    client = _llm(req)
    if cancel:
        cancel.register(client)
    try:
        plan = ensure_theme_plan(run_dir, script, client)
    finally:
        client.close()
    ctx = plan.context
    subject = subject_of(ctx.subject, visual_style=ctx.visual_style, historical=ctx.historical)
    named = [c for c in ctx.characters if str(c).strip()]
    # «человек» — основная тема; но ролик о съёмках/скандалах знаменитостей LLM нередко метит «история» —
    # если в нём несколько людей, разметку по героям всё равно запрашиваем (решит people и число героев)
    from engine.slides.story_context import focus_of

    # вещь + её создатель (изобретение, здание): блоков по героям нет, люди идут в общем подборе по теме. Но так же LLM
    # метит и скандалы со звёздами («выгнали из театра», «тайна группы») — решает разметка: есть звезда — только она
    thing = focus_of(ctx) == "mixed" and len(ctx.key_people) <= 3
    # план темы имена иногда теряет: ролик о Ларисе Долиной с темой «другое» и пустым списком людей ушёл в сток.
    # Поэтому «не про людей» — только если и текст не держится на артистах; иначе решает разметка по героям
    unnamed = subject != "person" and not named and not ctx.key_people
    if unnamed and not _star_words(script) and not _title_person(run_dir, script):
        return None  # виды, животные, техника — разметка по героям не нужна (и LLM не спрашиваем)

    cast_file = run_dir / STARS_NAME
    cached = _load_cast(cast_file, len(sents))
    if cached is not None:
        cast = cached
    else:
        progress(0.06, "Ролик про людей: кто герои и о ком каждый блок текста…")
        cover = _cover_hint(run_dir, req)
        hint = " ".join(x for x in (cover, (
            "По теме ролика возможные герои: " + ", ".join(named[:12]) + "." if named else "")) if x)
        try:
            cast = plan_cast(llm, sents, duration=end, hint=hint, confirm_empty=subject == "person" or bool(ctx.key_people)
                             or "ПОДСКАЗКА" in cover or _star_words(script))
        except CastDoubt:
            raise
        except MediaError as exc:
            if subject == "person" or named or ctx.key_people:
                # ролик точно про людей: молча подобрать «по теме» — это и есть плохой ролик (чужие лица, мало фото).
                # Останавливаемся с понятной причиной; «Продолжить» повторит разметку.
                raise MediaError(f"Ролик про людей, но не удалось разметить героев ({exc}). Нажми «Продолжить» — "
                                 "разметка повторится; ролик по теме без героев не собираю.") from exc
            if _star_words(script):
                raise MediaError(f"Ролик, похоже, про артистов, но разметить героев не удалось ({exc}). Нажми «Продолжить» — "
                                 "разметка повторится; ролик по теме без героев не собираю.") from exc
            log(f"Люди: разметка по героям не вышла ({exc}) — подбираю по выбранному режиму")
            return None
        trust_signs(cast, cover, script, len(sents))
        found = list(cast.stars)
        if unnamed and not cast.strict:
            cast = Cast([], [], people=False)
        if not cast.strict and (thing or subject != "person") and (thing or not cast.people or sum(s.kind == "photo" for s in cast.stars) < 2):
            log("Люди: ролик не про личностей нескольких людей — подбираю по выбранному режиму")
            cast = Cast([], [], people=False)
        if not cast.stars and (who := lost_person(run_dir, script, subject=subject, people=named, known=found, thing=thing)):
            raise MediaError(f"Ролик о человеке ({who}), но разметка увела его в подбор «по теме» — стоком и видами вместо него "
                             "не собираю. Нажми «Продолжить» — разметка повторится; если не поможет, назови героя в поле "
                             "«Кто эти люди» (Стоковые слайды → «Подбор кадров»).")
        cast_file.write_text(json.dumps(
            {"v": CAST_VERSION, "stars": [asdict(s) for s in cast.stars], "parts": [[i, list(ids)] for i, ids in cast.parts],
             "n": len(sents), "people": cast.people}, ensure_ascii=False, indent=1), encoding="utf-8")
    stars, parts = cast.stars, cast.parts
    if not stars:
        return None
    strict = cast.strict

    def no_photos(why: str) -> MediaError:
        shutil.rmtree(run_dir / "pool", ignore_errors=True)
        return MediaError(f"Ролик про звёзд: {why}. Чужие и стоковые кадры вместо звезды не ставлю, ролик не собираю. "
                          "Нажми «Продолжить» — поиск фото повторится.")

    times = part_times(parts, sents, end)
    seconds: dict[int, float] = {}
    general = 0.0
    for t0, t1, ids in times:
        if not ids:
            general += t1 - t0
        for sid in ids:
            seconds[sid] = seconds.get(sid, 0.0) + (t1 - t0) / len(ids)
    log("Люди: " + "; ".join(f"{s.name} — {seconds.get(s.id, 0):.0f}с" for s in stars)
        + f"; вступление/заключение — {general:.0f}с; блоков {len(times)}")
    progress(0.1, f"Люди: героев {len(stars)}, блоков {len(times)} — ищу фото каждого")

    from engine.slides.judge import make_judge

    judge = make_judge(req.llm_api_key, req.llm_model or "", req.llm_base_url or "", plan)
    if judge is not None and cancel:
        cancel.register(judge.client)
    clients = _build_clients(req.keys)
    http = httpx.Client(timeout=120.0, trust_env=False, follow_redirects=True)
    media: dict[int, list[dict]] = {}
    try:
        def work(s: Star) -> tuple[list[dict], list[dict]]:
            """Один герой целиком: поиск, проверка по лицу и проверка нейросетью (коллажи, надписи) — в своём потоке."""
            videos, images = collect_star(
                http, clients, plan, s, seconds=max(30.0, end if len(stars) == 1 else seconds.get(s.id, 0.0) + general / len(stars)),
                run_dir=run_dir, cancel=cancel, heroes=len(stars))
            return _clean_videos(judge, s, videos, run_dir), _clean_by_judge(judge, s, images, run_dir)

        with ThreadPoolExecutor(max_workers=STAR_WORKERS) as ex:
            # ролик про одного героя — его фото и на вступление с заключением; про многих — доля общих кусков
            futs = {ex.submit(work, s): s for s in stars}
            done = 0
            for fut in as_completed(futs):
                if cancel:
                    cancel.check()
                star = futs[fut]
                try:
                    videos, images = fut.result()
                except CancelledErrorBase:
                    raise
                except Exception as exc:  # сбой одного героя не должен ронять сборку: добор и нейтральные кадры выручат
                    log(f"Люди: {star.name} — поиск фото не удался ({str(exc)[:160]}), попробую добрать")
                    videos, images = [], []
                media[star.id] = [*({**v, "kind": "video"} for v in videos), *({**i, "kind": "image"} for i in images)]
                done += 1
                progress(0.1 + 0.75 * done / len(stars), f"Люди: {star.name} — {len(images)} фото, {len(videos)} видео ({done}/{len(stars)})")

        if strict and not any(media.values()):
            raise no_photos("не нашёл ни одного фото героев")
        if not any(media.values()):
            log("Люди: не нашёл фото ни одного героя — подбираю по выбранному режиму")
            shutil.rmtree(run_dir / "pool", ignore_errors=True)
            return None
        order = [sid for _t0, _t1, ids in times for sid in ids]
        dropped = dedupe_media(media, run_dir, list(dict.fromkeys(order or [s.id for s in stars])))
        if dropped:
            log(f"Люди: одинаковых снимков у разных героев убрано {dropped}")
        need_total = photo_floor(end)
        for round_no in range(1, TOPUP_ROUNDS + 1):
            have = sum(1 for v in media.values() for it in v if it.get("kind") != "video")
            # два круга — до цели с запасом, дальше — только если нет и обязательного минимума
            if have >= (need_total if round_no <= 2 else frames_floor(end)):
                break
            # героям с наименьшей долей от нужного добираем в первую очередь
            weak = sorted((s for s in stars if seconds.get(s.id)),
                          key=lambda s: len([1 for it in media.get(s.id, []) if it.get("kind") != "video"])
                          / max(1, photo_targets(max(30.0, seconds[s.id]), len(stars))[0]))[:6]
            progress(0.86, f"Фото мало ({have} из {need_total}) — добор, круг {round_no}: {', '.join(s.name for s in weak)}")
            with ThreadPoolExecutor(max_workers=STAR_WORKERS) as ex:
                futs2 = {}
                for s in weak:
                    cur = len([1 for it in media.get(s.id, []) if it.get("kind") != "video"])
                    sec = max(30.0, end if len(stars) == 1 else seconds[s.id])
                    miss = max(12, photo_targets(sec, len(stars))[0] - cur)
                    futs2[ex.submit(top_up_star, http, clients, plan, s, seconds=sec, run_dir=run_dir, cancel=cancel,
                                    heroes=len(stars), round_no=round_no, missing=miss)] = s
                for fut in as_completed(futs2):
                    if cancel:
                        cancel.check()
                    s = futs2[fut]
                    try:
                        more = _clean_by_judge(judge, s, fut.result(), run_dir)
                    except CancelledErrorBase:
                        raise
                    except Exception as exc:
                        log(f"Люди: добор {s.name} не вышел ({str(exc)[:120]})")
                        continue
                    media.setdefault(s.id, []).extend({**i, "kind": "image"} for i in more)
                    log(f"Люди: добор {s.name} — ещё {len(more)} фото")
            dropped = dedupe_media(media, run_dir, list(dict.fromkeys(order or [s.id for s in stars])))
        have_photos = sum(1 for v in media.values() for it in v if it.get("kind") != "video")
        if not strict and have_photos < MIN_PHOTOS_PER_VIDEO * min(1.0, end / 1200.0) // 2:
            # героев мало в сети (инженер, учёный): ролик из 4 фото на 40 минут — брак. Режим «люди» не годится
            log(f"Люди: фото героев всего {have_photos} (нужно не меньше {round(MIN_PHOTOS_PER_VIDEO * min(1.0, end / 1200.0) / 2)}) — "
                "ролик не про знаменитостей, подбираю по теме, как обычно")
            shutil.rmtree(run_dir / "pool", ignore_errors=True)
            cast_file.write_text(json.dumps(
                {"v": CAST_VERSION, "stars": [], "parts": [], "n": len(sents), "people": False}, ensure_ascii=False),
                encoding="utf-8")
            return None
        speech = who_is_said(sents, stars)
        show = _lend_star(widen_parts(times, speech), media, stars, seconds) if strict else times
        lost = [s.name for s in stars if s.celebrity and not media.get(s.id) and seconds.get(s.id)]
        if strict and lost:
            raise no_photos(f"не нашёл фото — {', '.join(lost)}")
        missing = [s.name for s in stars if not media.get(s.id) and seconds.get(s.id)]
        neutral = neutral_media(http, clients, run_dir) if missing and not strict else []
        if missing:
            log(f"Люди: не нашёл фото — {', '.join(missing)}")
        own_videos = sum(1 for v in media.values() for it in v if it.get("kind") == "video")
        log(f"Люди: видео с героями — {own_videos}")
    finally:
        http.close()
        for c in clients.values():
            try:
                c.close()
            except Exception:
                pass
        if judge is not None:
            judge.close()

    unique = (sum(1 for v in media.values() for it in v) + len(neutral))
    need_unique = frames_floor(end)
    if strict and unique < pool_floor.MIN_STAR_FRAMES:
        raise no_photos(f"разных фото и видео героев всего {unique}, нужно хотя бы {pool_floor.MIN_STAR_FRAMES}")
    if unique < need_unique:
        # 80 — ориентир, а не запрет: больше хороших кадров нет — ролик выходит с тем, что есть. Найденные фото героя
        # не выбрасываем НИКОГДА: ролики о Дымной (78 фото) и Болтневой (77) из-за этого целиком ушли в сток
        log(f"Люди: разных фото и видео героев {unique} из желаемых {need_unique} — больше не нашлось, собираю из того, что есть")
    slots = build_slots(show, media, stars, rng=random.Random(req.seed), neutral=neutral,
                        speech=speech)
    wrong = foreign_slots(slots, show, stars)
    if wrong:  # так быть не должно: лучше остановиться, чем показать Никулина на рассказе про Миронова
        raise MediaError(f"Внутренняя ошибка раскладки: {len(wrong)} кадров не того героя в блоке ({wrong[0]['star']})")
    report = _report(stars, media, slots, times, end)
    (run_dir / "stars_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    for w in report["warnings"]:
        log(f"Люди: ВНИМАНИЕ — {w}")

    payload = {
        "mode": "strict_sync",
        "variant": "stars",
        "summary": plan.summary,
        "fade_sec": 0.5,
        "story_context": plan.context.to_dict(),
        "slots": slots,
        "loop_block": [],
        "stars": [asdict(s) for s in stars],
        "people": True,
        "parts": [{"start": t0, "end": t1, "star": ids[0] if ids else 0, "stars": list(ids)} for t0, t1, ids in times],
    }
    timeline = run_dir / TIMELINE_NAME
    timeline.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    preview = run_dir / "timeline_preview.txt"
    names = {s.id: s.name for s in stars}
    preview.write_text(
        "\n".join(f"{t0:7.1f}-{t1:7.1f}  {', '.join(names.get(i, '?') for i in ids) or 'вступление/заключение'}"
                  for t0, t1, ids in times) + "\n", encoding="utf-8")
    chk = cp.load(run_dir)
    cp.mark_media_done(
        run_dir, language=chk.language, voice_id=chk.voice_id, text_chars=chk.text_chars, audio_bytes=chk.audio_bytes,
        desktop_audio=chk.desktop_audio, word_count=chk.word_count, duration=chk.duration,
        desktop_preview=chk.desktop_preview, chunk_count=chk.chunk_count, desktop_chunks=chk.desktop_chunks,
        selected_media=len(slots), desktop_timeline="",
    )
    progress(1.0, f"Ролик про людей: героев {len(stars)}, блоков {len(times)}, уникальных фото {report['photos_unique']}, "
                  f"видео {report['videos_unique']}")
    notes = [f"Люди: героев {len(stars)}, глав {len(times)}, уникальных фото {report['photos_unique']}, видео {report['videos_unique']}",
             *[f"Люди — мало материала: {w}" for w in report["warnings"]]]
    return MediaStageResult(run_dir=run_dir, timeline_file=timeline, preview_file=preview, desktop_preview=None,
                            selected=len(slots), skipped=0, weak=0, notes=notes)


# сколько уникальных кадров на ролик считаем достаточным (требование к качеству): 80–100. Видео с героем — сколько нашлось
MIN_PHOTOS_PER_VIDEO = 80
WANT_PHOTOS_PER_VIDEO = 100


def frames_floor(end: float) -> int:
    """Разных кадров в ролике — ориентир (короткий ролик — пропорционально)."""
    return round(MIN_PHOTOS_PER_VIDEO * min(1.0, end / 1200.0))


def _lend_star(times: list[Span], media: dict[int, list[dict]], stars: list[Star], seconds: dict[int, float]) -> list[Span]:
    """Блок про незнаменитого человека (бабушка, муж звезды), чьих фото нет или единицы, — показываем в нём и
    главную звезду ролика. Блоки самих звёзд не трогаем: там только они."""
    famous = [s.id for s in stars if s.celebrity and media.get(s.id)]
    if not famous:
        return times
    main = max(famous, key=lambda i: seconds.get(i, 0.0))
    known = {s.id for s in stars if s.celebrity}
    out: list[Span] = []
    for t0, t1, ids in times:
        few = ids and not known & set(ids) and sum(len(media.get(i, [])) for i in ids) < FEW_PHOTOS
        out.append((t0, t1, tuple([*(i for i in ids if media.get(i)), main]) if few else ids))
    return out


def photo_floor(end: float) -> int:
    """Сколько фото на весь ролик набрать (до этого — добор). Короткий ролик столько не требует."""
    return max(30, round(WANT_PHOTOS_PER_VIDEO * min(1.0, end / 1200.0)))


def foreign_slots(slots: list[dict], times: list[Span], stars: list[Star]) -> list[dict]:
    """Кадры, чей герой не из этого блока (в блоках героев — только свои; вступление/заключение и
    нейтральные кадры — без героя — не в счёт)."""
    names = {s.id: s.name for s in stars}
    bad: list[dict] = []
    for t0, t1, ids in times:
        if not ids:
            continue
        own = {names.get(i) for i in ids}
        bad += [sl for sl in slots if t0 <= sl["start"] < t1 - 1e-6 and sl.get("star") and sl["star"] not in own]
    return bad


def _report(stars: list[Star], media: dict[int, list[dict]], slots: list[dict], times: list[Span], end: float) -> dict:
    """Итог подбора — сколько чего и где недобрали. Видно в логе и в stars_report.json."""
    shown_p = {s["path"] for s in slots if s["kind"] == "image"}
    shown_v = {s["path"] for s in slots if s["kind"] == "video"}
    own_v = {it["path"] for v in media.values() for it in v if it.get("kind") == "video"}
    per = {s.name: {"photos": sum(1 for it in media.get(s.id, []) if it.get("kind") != "video"),
                    "videos": sum(1 for it in media.get(s.id, []) if it.get("kind") == "video")} for s in stars}
    warnings: list[str] = []
    scale = min(1.0, end / 1200.0)  # короткий ролик столько не требует
    if len(shown_p) < MIN_PHOTOS_PER_VIDEO * scale:
        warnings.append(f"уникальных фото {len(shown_p)} (ориентир — от {round(MIN_PHOTOS_PER_VIDEO * scale)})")
    for name, c in per.items():
        if c["photos"] < 8:
            warnings.append(f"у «{name}» мало фото: {c['photos']}")
    repeats = len([s for s in slots]) - len(shown_p) - len(shown_v)
    return {"heroes": per, "blocks": len(times), "photos_unique": len(shown_p), "videos_unique": len(shown_v),
            "own_videos": len(shown_v & own_v), "repeated_slots": max(0, repeats), "slots": len(slots),
            "warnings": warnings}


def _load_cast(path: Path, n_sents: int) -> Cast | None:
    """Разметка уже есть (продолжение после сбоя) — LLM второй раз не спрашиваем.
    Записанное «героев нет» — тоже ответ: Cast([], [])."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if raw.get("n") != n_sents or raw.get("v") != CAST_VERSION:
            return None
        stars = [Star(**s) for s in raw["stars"]]
        parts = [(int(i), tuple(int(x) for x in ids)) for i, ids in raw["parts"]]
        if not stars:
            return Cast([], [], people=False)
        return Cast(stars, parts, people=bool(raw.get("people", True))) if parts else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


# ---------- главы по героям ----------

_INTRO = {"ru": "Вступление", "uk": "Вступ", "en": "Introduction", "es": "Introducción", "de": "Einleitung",
          "fr": "Introduction", "pl": "Wstęp", "it": "Introduzione", "ro": "Introducere"}
_OUTRO = {"ru": "Заключение", "uk": "Висновок", "en": "Conclusion", "es": "Conclusión", "de": "Fazit",
          "fr": "Conclusion", "pl": "Zakończenie", "it": "Conclusione", "ro": "Încheiere"}
_AND = {"ru": "и", "uk": "і", "en": "and", "es": "y", "de": "und", "fr": "et", "pl": "i", "it": "e", "ro": "și"}
_OTHERS = {"ru": "и другие", "uk": "та інші", "en": "and others", "es": "y otros", "de": "und andere", "fr": "et autres",
           "pl": "i inni", "it": "e altri", "ro": "și alții"}


def _block_title(names: list[str], code: str) -> str:
    """Один герой — полное имя; двое — «А и Б»; трое — по фамилиям; больше — «А, Б и другие»."""
    if len(names) == 1:
        return names[0]
    if len(names) == 2:
        return f"{names[0]} {_AND.get(code, _AND['en'])} {names[1]}"
    sur = [n.split()[-1] for n in names]
    if len(names) == 3:
        return f"{sur[0]}, {sur[1]} {_AND.get(code, _AND['en'])} {sur[2]}"
    return f"{sur[0]}, {sur[1]} {_OTHERS.get(code, _OTHERS['en'])}"


def star_chapters(timeline: dict, language: str = "") -> list[tuple[float, str]]:
    """Главы по блокам: «4:10 — Юрий Никулин», «9:30 — Рыбников и Румянцева». Общие части: в начале — «Вступление»,
    в конце — «Заключение»."""
    code = (language or "ru").split("-")[0].lower()
    latin = code not in ("ru", "uk", "be", "")
    stars = {int(s["id"]): (s.get("latin") if latin else s.get("name")) or s.get("name") for s in timeline.get("stars") or []}
    parts = timeline.get("parts") or []
    out: list[tuple[float, str]] = []
    for k, p in enumerate(parts):
        ids = [int(x) for x in (p.get("stars") if p.get("stars") is not None else [p.get("star")] if p.get("star") else [])]
        t0 = float(p.get("start") or 0)
        names = [stars[i] for i in ids if stars.get(i)]
        if names:
            title = _block_title(names, code)
        elif not out:
            title = _INTRO.get(code, _INTRO["en"])
        elif k == len(parts) - 1:
            title = _OUTRO.get(code, _OUTRO["en"])
        else:
            continue  # общая вставка посередине — часть текущей главы
        if title and (not out or out[-1][1] != title):
            out.append((t0, title))
    return out
