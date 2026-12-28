"""Рерайт «по каналам конкурентов»: самые залетевшие ролики канала — по очереди, без повторов.

Список роликов канала — через YouTube Data API (ключи из настроек; ~40 единиц квоты даже на тысячу роликов),
нет ключей / API не ответил — запасной путь через yt-dlp (без дат публикации — тогда только по отрыву от уровня
канала). Отсев: Shorts, трансляции и премьеры, короче минимума раздела (из короткого не выйдет нужный объём).

«Залётность» = просмотры ÷ возраст в степени AGE_POWER: чем больше просмотров к сегодняшнему дню и чем ролик
свежее, тем выше, без границы по дате. Ролик в 10 раз старше должен набрать в 4 раза больше, чтобы обогнать
(200 тыс. за 3 дня сильнее 500 тыс. за месяц, а 500 тыс. за месяц — сильнее 2 млн за год). Одна мерка для всех
доноров — как будто все ролики лежат на одном канале. Ролики моложе MIN_AGE_DAYS дней считаются как
MIN_AGE_DAYS-дневные: первые часы ещё ничего не говорят. Рейтинг каждый раз считается заново.

Экономия запросов: список роликов канала кэшируется (CACHE_FRESH_SEC — берётся как есть); позже — дочитываются
только новые ролики, а просмотры обновляются у новых и недавних (младше REFRESH_DAYS), у старых — раз в
CACHE_FULL_SEC (их цифры почти не меняются).

Журнал переписанного: связь «ролик донора → каналы, для которых его переписали». Для тех же каналов выкладки
ролик второй раз не берётся, для других — берётся (один донор может кормить разные каналы). Переписан без
выкладки или каналы неизвестны (старые записи) — не берётся ни для кого. Взят = поставлен в очередь; задачу
удалили или отменили до конца рерайта — ролик возвращается в пул. Чёрный список (нет речи) — общий.
"""

from __future__ import annotations

import re
import time
import unicodedata
from dataclasses import asdict, dataclass

import httpx

from engine.core.logutil import log
from engine.publish.store import LOCK, read_json, write_json

FILE = "rewrite_ledger.json"
WINDOW_DAYS = 30  # моложе — «свежий»
MIN_AGE_DAYS = 3  # моложе считаем как такой возраст
AGE_POWER = 0.6  # насколько возраст «обесценивает» просмотры (1 — просмотры в день, 0 — только просмотры)
LOW_LEFT = 5  # подходящих роликов осталось столько или меньше — яркое предупреждение «найди ещё донора»
MIN_SEC = {"broll": 10 * 60, "slides": 8 * 60}  # короче — не хватит исходника на нужный объём
MAX_VIDEOS = 1500  # столько последних роликов канала смотрим (страниц API — MAX_VIDEOS / 50)
CACHE_FILE = "rewrite_channel_cache.json"
IDS_FILE = "donor_channel_ids.json"  # @имя → ID канала: чтобы узнать один канал в двух разных ссылках
NO_ANSWER_SEC = 60  # YouTube не ответил — столько не переспрашиваем
CACHE_VERSION = 2  # 2: записи прямых эфиров больше не считаются «идёт эфир» (см. is_live_now) — старый кэш читается заново
ARCHIVE_MAX_SEC = 4 * 3600  # запись эфира длиннее — бесконечная трансляция, не рассказ: не берём
CACHE_FRESH_SEC = 6 * 3600  # список канала моложе — без запросов
CACHE_FULL_SEC = 7 * 86400  # просмотры старых роликов обновляем не чаще
REFRESH_DAYS = 90  # у роликов младше — просмотры обновляем при каждом дочитывании
API = "https://www.googleapis.com/youtube/v3"
_VID = re.compile(r"(?:v=|youtu\.be/|/shorts/|/live/|/embed/)([\w-]{11})")


class ChannelError(RuntimeError):
    pass


class KeysExhausted(ChannelError):
    """Ни один ключ YouTube API не может ответить (квота кончилась / доступ запрещён) — не сбой запроса."""


@dataclass
class Video:
    id: str
    title: str
    views: int = 0
    published: float = 0.0  # unix; 0 — неизвестно (запасной путь)
    duration: float = 0.0  # секунд; 0 — неизвестно
    live: bool = False
    score: float = 0.0
    recent: bool = False

    @property
    def url(self) -> str:
        return f"https://www.youtube.com/watch?v={self.id}"


def video_id(url: str) -> str:
    m = _VID.search(url or "")
    return m.group(1) if m else ""


# ---------- журнал ----------


def ledger() -> dict:
    return read_json(FILE, {}).get("videos") or {}


def channel_ids(targets) -> list[str]:
    """Каналы выкладки («профиль/UC…» или просто UC…) → ID каналов: один канал в двух профилях — один канал."""
    return sorted({str(t).rsplit("/", 1)[-1] for t in targets or [] if str(t).strip()})


def targets_of(cfg: dict, section: str) -> list[str]:
    """Для каких каналов делается ролик по настройкам cfg (выкладка выключена — неизвестно, пусто)."""
    return channel_ids(cfg.get(f"{section}_publish_channels")) if cfg.get(f"{section}_publish") else []


def _uses(rec: dict) -> list[dict]:
    """Кому брали ролик: [{"targets": [UC…] | None (для всех), "job", "done"}]. Старая запись — одно такое."""
    if isinstance(rec.get("uses"), list):
        return rec["uses"]
    if not rec.get("job") and rec.get("status") not in ("done", "queued"):
        return []
    return [{"targets": rec.get("targets"), "job": rec.get("job"), "done": rec.get("status") == "done"}]


def _use_alive(use: dict, jobs: dict | None) -> bool:
    """Переписан, или стоит в очереди и задача жива (не удалена и не отменена)."""
    if use.get("done") or jobs is None:
        return True
    st = jobs.get(str(use.get("job") or ""))
    return st is not None and st != "cancelled"


def _holds(rec: dict, jobs: dict | None, targets: list[str]) -> bool:
    """Ролик занят для каналов targets (пусто — каналы неизвестны: занят, если его брал хоть кто-то)."""
    if rec.get("status") == "blocked":  # чёрный список — для всех, удалением задачи не снимается
        return True
    return any(_use_alive(u, jobs) and (not targets or not u.get("targets") or set(u["targets"]) & set(targets))
               for u in _uses(rec))


def taken(jobs: dict | None = None, targets=None) -> dict[str, dict]:
    """Ролики, занятые для каналов выкладки targets (id → запись). jobs — {id задачи: статус} из очереди: записи
    удалённых и отменённых до конца рерайта задач — не держат ролик."""
    wanted = channel_ids(targets)
    return {vid: rec for vid, rec in ledger().items() if _holds(rec, jobs, wanted)}


def reserve(vid: str, *, title: str, channel: str, section: str, job: str, targets=None) -> None:
    wanted = channel_ids(targets) or None
    with LOCK:
        data = read_json(FILE, {})
        videos = data.setdefault("videos", {})
        old = videos.get(vid) or {}
        uses = [u for u in _uses(old) if u.get("job") != job]
        uses.append({"targets": wanted, "job": job, "done": False, "at": time.time()})
        videos[vid] = {**old, "title": title or old.get("title", ""), "channel": channel or old.get("channel", ""),
                       "section": section, "job": job, "uses": uses,
                       "status": old.get("status") if old.get("status") in ("done", "blocked") else "queued",
                       "at": time.time(), "times": int(old.get("times") or 0) + (1 if old.get("status") == "done" else 0)}
        write_json(FILE, data)


def backfill_targets(infer) -> int:
    """Один раз: старым записям (без каналов) проставить, для каких каналов они делались. infer(id, запись) →
    [каналы] или пусто (неизвестно — ролик остаётся занятым для всех). Прежний журнал сохраняется рядом."""
    with LOCK:
        data = read_json(FILE, {})
        if data.get("targets_ready"):
            return 0
        videos = data.get("videos") or {}
        if videos:
            write_json("rewrite_ledger.before-channels.json", data)
        found = 0
        for vid, rec in videos.items():
            if "uses" in rec or rec.get("status") == "blocked":
                continue
            wanted = channel_ids(infer(vid, rec))
            if wanted:
                rec["targets"] = wanted
                found += 1
        data["targets_ready"] = True
        write_json(FILE, data)
    return found


def block(vid: str, *, title: str = "", reason: str = "", channel: str = "") -> None:
    """Чёрный список доноров: ролик без речи (и подобное) не годится для рерайта — с канала больше не берётся,
    по ссылке не принимается. Один раз и навсегда; снять — unblock()."""
    if not vid:
        return
    with LOCK:
        data = read_json(FILE, {})
        rec = data.setdefault("videos", {}).setdefault(vid, {})
        rec.update(status="blocked", reason=reason, blocked_at=time.time(),
                   **({"title": title} if title and not rec.get("title") else {}),
                   **({"channel": channel} if channel and not rec.get("channel") else {}))
        write_json(FILE, data)
    log(f"Чёрный список доноров: {vid} «{title or rec.get('title') or ''}» — {reason}")


def unblock(vid: str) -> bool:
    with LOCK:
        data = read_json(FILE, {})
        rec = (data.get("videos") or {}).get(vid)
        if not rec or rec.get("status") != "blocked":
            return False
        del data["videos"][vid]
        write_json(FILE, data)
    return True


def blocked() -> list[dict]:
    """Чёрный список: [{id, title, channel, reason, at}], новые первыми."""
    rows = [{"id": vid, "title": rec.get("title") or vid, "channel": rec.get("channel") or "",
             "reason": rec.get("reason") or "", "at": rec.get("blocked_at") or 0}
            for vid, rec in ledger().items() if rec.get("status") == "blocked"]
    return sorted(rows, key=lambda r: -float(r["at"]))


def mark_done(vid: str, *, title: str = "", job: str = "") -> None:
    if not vid:
        return
    with LOCK:
        data = read_json(FILE, {})
        rec = data.setdefault("videos", {}).setdefault(vid, {})
        if rec.get("status") == "blocked":
            return
        uses = _uses(rec)
        mine = [u for u in uses if job and u.get("job") == job]
        for u in mine or uses:
            u["done"] = True
        if not uses:
            uses = [{"targets": None, "job": job, "done": True, "at": time.time()}]
        rec.update(status="done", done_at=time.time(), uses=uses,
                   **({"title": title} if title and not rec.get("title") else {}))
        write_json(FILE, data)


def duplicates(urls: list[str], jobs: dict | None = None, targets=None) -> list[dict]:
    """Ссылки на ролики, которые уже переписывались (или стоят в очереди) для этих каналов — для предупреждения."""
    held = taken(jobs, targets)
    out = []
    for url in urls:
        vid = video_id(url)
        if vid and vid in held:
            rec = held[vid]
            out.append({"url": url, "id": vid, "title": rec.get("title") or vid,
                        "status": ("в чёрном списке: " + (rec.get("reason") or "не годится для рерайта")
                                   if rec.get("status") == "blocked"
                                   else "переписан" if rec.get("status") == "done" else "уже в очереди")})
    return out


def channel_stats() -> dict:
    return read_json(FILE, {}).get("channels") or {}


def _save_channel(cid: str, **values) -> None:
    with LOCK:
        data = read_json(FILE, {})
        data.setdefault("channels", {}).setdefault(cid, {}).update(values)
        write_json(FILE, data)


# ---------- список роликов канала ----------


def _iso_duration(raw: str) -> float:
    m = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", raw or "")
    if not m:
        return 0.0
    d, h, mi, s = (int(x or 0) for x in m.groups())
    return float(d * 86400 + h * 3600 + mi * 60 + s)


def _iso_time(raw: str) -> float:
    from datetime import datetime

    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError):
        return 0.0


class _Api:
    def __init__(self, keys: list[str]) -> None:
        from engine.slides.stocks_base import KeyPool

        # у поиска свой суточный лимит: исчерпан он — ключ всё ещё годен для channels / videos / playlistItems,
        # поэтому «негодные» ключи помним отдельно для поиска и для остальных запросов
        self.pools = {"search": KeyPool(keys), "other": KeyPool(keys)}
        self.http = httpx.Client(timeout=30.0, trust_env=False)
        self.units = 0  # сколько единиц квоты потрачено этим клиентом (поиск — 100, остальное — 1)
        self.cached = 0  # сколько поисков взято из кэша (квоту не тратили)

    def close(self) -> None:
        self.http.close()

    def get(self, path: str, params: dict) -> dict:
        from engine.slides import youtube_cache, youtube_errors as yerr

        cacheable = path == "search"  # поиск стоит 100 единиц — повторный такой же запрос берём из кэша
        if cacheable and (hit := youtube_cache.get(params)) is not None:
            self.cached += 1
            return hit
        pool = self.pools["search" if cacheable else "other"]
        problems: dict[str, str] = {}  # ключ → почему не работает (для понятного сообщения)
        while True:
            key = pool.next()
            if not key:
                raise KeysExhausted(yerr.exhausted_message(problems))
            resp = self.http.get(f"{API}/{path}", params={**params, "key": key})
            if resp.status_code in (403, 429):
                kind, why = yerr.classify(resp)
                if kind == "quota":
                    yerr.note_quota_spent(key)
                problems[key] = why
                pool.mark_bad(key)
                continue
            if resp.status_code >= 400:
                raise ChannelError(f"YouTube API {resp.status_code}: {resp.text[:150]}")
            data = resp.json()
            self.units += 100 if cacheable else 1
            if cacheable:
                youtube_cache.put(params, data)
            return data


def _channel_query(url: str) -> dict:
    u = (url or "").strip()
    m = re.search(r"(UC[\w-]{22})", u)
    if m:
        return {"id": m.group(1)}
    m = re.search(r"(?:youtube\.com/)?(@[^/?#\s]+)", u)
    if m:
        from urllib.parse import unquote

        return {"forHandle": unquote(m.group(1))}
    m = re.search(r"youtube\.com/(?:c|user)/([^/?#\s]+)", u)
    if m:
        return {"forUsername": m.group(1)}
    raise ChannelError(f"не понял ссылку на канал: {u} (нужно youtube.com/@имя или youtube.com/channel/UC…)")


def is_live_now(item: dict, iso_duration: str = "") -> bool:
    """Ролик нельзя переписывать, пока он не готов: идёт прямой эфир или он только анонсирован. Запись уже
    закончившегося эфира и премьера (у них тоже есть liveStreamingDetails) — обычные ролики с речью: берём
    (баг 06.12.2026: у «Curvy Love Stories» 29 из 30 роликов — записи эфиров, канал считался пустым)."""
    sn = item.get("snippet") or {}
    if sn.get("liveBroadcastContent") in ("live", "upcoming"):
        return True
    det = item.get("liveStreamingDetails")
    if not det:
        return False
    if not det.get("actualEndTime"):
        return True  # эфир начался, но не закончен (или даже не начат)
    return _iso_duration(iso_duration) > ARCHIVE_MAX_SEC


def _list_api(url: str, keys: list[str], cached: dict | None = None) -> tuple[str, str, list[Video]]:
    """cached — прошлый список канала из кэша ({"videos": [...], "full_at": …}): тогда дочитываем только новые
    ролики (лента загрузок идёт от новых к старым — до первого знакомого), а просмотры обновляем у новых и недавних;
    у старых — только если полному обновлению больше CACHE_FULL_SEC."""
    api = _Api(keys)
    try:
        data = api.get("channels", {"part": "snippet,contentDetails", **_channel_query(url)})
        items = data.get("items") or []
        if not items:
            raise ChannelError(f"канал не найден: {url}")
        ch = items[0]
        cid, title = ch["id"], ch["snippet"]["title"]
        uploads = ch["contentDetails"]["relatedPlaylists"]["uploads"]
        known = {v["id"]: Video(**v) for v in (cached or {}).get("videos") or []} if cached else {}
        full = not known or time.time() - float((cached or {}).get("full_at") or 0) > CACHE_FULL_SEC
        ids: list[str] = []
        token = ""
        while len(ids) < MAX_VIDEOS:
            try:
                page = api.get("playlistItems", {"part": "contentDetails", "playlistId": uploads, "maxResults": 50,
                                                 **({"pageToken": token} if token else {})})
            except ChannelError as exc:
                if not ids and "YouTube API 404" in str(exc):
                    page = {}  # канал есть, а ленты загрузок нет: автор скрыл или удалил все ролики
                else:
                    raise
            got = [i["contentDetails"]["videoId"] for i in page.get("items") or []]
            ids += got
            token = page.get("nextPageToken") or ""
            if not token or (known and any(i in known for i in got)):
                break  # дальше — уже знакомые ролики
        if known and ids:  # знакомые, до которых не листали, — из кэша (в том же порядке: от новых к старым)
            ids += [i for i in known if i not in set(ids)][:max(0, MAX_VIDEOS - len(ids))]
        now = time.time()
        stale = [i for i in ids if full or i not in known
                 or not known[i].published or now - known[i].published < REFRESH_DAYS * 86400]
        fresh: dict[str, Video] = {}
        for k in range(0, len(stale), 50):
            batch = api.get("videos", {"part": "snippet,contentDetails,statistics,liveStreamingDetails",
                                       "id": ",".join(stale[k:k + 50])})
            for v in batch.get("items") or []:
                sn = v.get("snippet") or {}
                fresh[v["id"]] = Video(
                    id=v["id"], title=sn.get("title") or "", views=int((v.get("statistics") or {}).get("viewCount") or 0),
                    published=_iso_time(sn.get("publishedAt") or ""),
                    duration=_iso_duration((v.get("contentDetails") or {}).get("duration") or ""),
                    live=is_live_now(v, (v.get("contentDetails") or {}).get("duration") or ""))
        # ролик, который спросили, но API не вернул, — удалён или скрыт: в список не попадает
        videos = [fresh[i] if i in fresh else known[i] for i in ids if i in fresh or (i in known and i not in stale)]
        log(f"Каналы: «{title}» — запросов статистики {(len(stale) + 49) // 50}"
            + (f" (из кэша {len(ids) - len(stale)} роликов)" if known else ""))
        return cid, title, videos
    finally:
        api.close()


def _list_ytdlp(url: str) -> tuple[str, str, list[Video]]:
    """Запасной путь без ключей: вкладка «Видео» канала (Shorts и трансляции там отдельно)."""
    import yt_dlp

    base = url.strip().rstrip("/")
    base = re.sub(r"/(videos|shorts|streams|featured)$", "", base)
    with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "extract_flat": "in_playlist",
                           "playlistend": MAX_VIDEOS}) as ydl:
        try:
            info = ydl.extract_info(base + "/videos", download=False)
        except yt_dlp.utils.DownloadError as exc:
            if "does not have a videos tab" not in str(exc):
                raise
            info = ydl.extract_info(base, download=False, process=False) or {}  # канал открыт, роликов на нём нет
            info = {**info, "entries": []}
    cid = str(info.get("channel_id") or info.get("id") or "")
    title = str(info.get("channel") or info.get("title") or "").removesuffix(" - Videos")
    videos = [Video(id=e["id"], title=str(e.get("title") or ""), views=int(e.get("view_count") or 0),
                    published=float(e.get("timestamp") or 0), duration=float(e.get("duration") or 0),
                    live=e.get("live_status") in ("is_live", "is_upcoming")
                    or (e.get("live_status") == "was_live" and float(e.get("duration") or 0) > ARCHIVE_MAX_SEC))
              for e in info.get("entries") or [] if e and e.get("id")]
    return cid, title, videos


def _cache_key(url: str) -> str:
    return re.sub(r"/(videos|shorts|streams|featured)/?$", "", (url or "").strip().rstrip("/")).lower()


_NO_ANSWER: dict[str, float] = {}  # ссылка → когда не удалось узнать канал: не дёргаем YouTube на каждую перерисовку


def link_key(url: str) -> str:
    """Канал из ссылки одинаково для любой записи: «@имя» (хоть %D0…, хоть с /videos) или «uc…»."""
    try:
        return unicodedata.normalize("NFC", next(iter(_channel_query(url).values()))).lower()
    except ChannelError:
        return _cache_key(url)


def known_channels() -> dict[str, tuple[str, str]]:
    """Каналы, которые программа уже видела: ключ ссылки → (ID, название). Без запросов."""
    out: dict[str, tuple[str, str]] = {}
    rows = [(k, r.get("cid"), r.get("title")) for k, r in (read_json(CACHE_FILE, {}) or {}).items()]
    rows += [(k, r.get("cid"), r.get("title")) for k, r in (read_json(IDS_FILE, {}) or {}).items()]
    for key, cid, title in rows:
        if cid:
            out[link_key(key)] = out[cid.lower()] = (cid, title or "")
    return out


def identify(url: str, keys: list[str], known: dict[str, tuple[str, str]]) -> tuple[str, str]:
    """→ (ID канала, название): @имя и /channel/UC… одного канала дают один ID. Незнакомую ссылку спрашиваем у
    YouTube один раз (1 единица квоты) и запоминаем; не ответил — ("", "")."""
    key = link_key(url)
    if key in known:
        return known[key]
    if keys and time.time() - _NO_ANSWER.get(key, 0) > NO_ANSWER_SEC:
        api = _Api(keys)
        api.http.timeout = 8.0
        try:
            items = api.get("channels", {"part": "snippet", **_channel_query(url)}).get("items") or []
            if items:
                cid, title = items[0]["id"], items[0]["snippet"]["title"]
                with LOCK:
                    write_json(IDS_FILE, {**(read_json(IDS_FILE, {}) or {}), key: {"cid": cid, "title": title}})
                known[key] = known[cid.lower()] = (cid, title)
                return cid, title
        except (ChannelError, httpx.HTTPError, OSError) as exc:
            log(f"Доноры: канал {url} не определить ({exc})")
        finally:
            api.close()
        _NO_ANSWER[key] = time.time()
    m = re.search(r"/channel/(UC[\w-]{22})", url)
    return (m.group(1), "") if m else ("", "")


def list_channel(url: str, keys: list[str], *, fresh: bool = False) -> tuple[str, str, list[Video]]:
    """→ (ID канала, название, ролики). Список кэшируется: моложе CACHE_FRESH_SEC — без запросов вовсе,
    старше — дочитываются только новые ролики (см. _list_api). fresh — прочитать канал целиком заново
    (ролик из кэша оказался скрыт — значит, могли скрыть и другие)."""
    key = _cache_key(url)
    with LOCK:
        cached = (read_json(CACHE_FILE, {}) or {}).get(key)
    if cached and cached.get("v") != CACHE_VERSION:
        cached = None  # кэш старой версии (иначе посчитанный признак «эфир» остался бы навсегда) — читаем заново
    if fresh:
        cached = None
    if cached and time.time() - float(cached.get("at") or 0) < CACHE_FRESH_SEC:
        log(f"Каналы: «{cached.get('title')}» — список роликов из кэша (без запросов)")
        return cached["cid"], cached["title"], [Video(**v) for v in cached.get("videos") or []]
    full_at = time.time()
    if keys:
        try:
            cid, title, videos = _list_api(url, keys, cached if cached and cached.get("api") else None)
            full = not (cached and cached.get("api")) or time.time() - float(cached.get("full_at") or 0) > CACHE_FULL_SEC
            _remember(key, cid, title, videos, api=True,
                      full_at=full_at if full else float(cached.get("full_at") or full_at))
            return cid, title, videos
        except ChannelError as exc:
            if "не понял" in str(exc) or "не найден" in str(exc):
                raise
            log(f"Каналы: YouTube API не помог ({exc}) — беру список через yt-dlp")
        except httpx.HTTPError as exc:
            log(f"Каналы: YouTube API не отвечает ({exc}) — беру список через yt-dlp")
    try:
        cid, title, videos = _list_ytdlp(url)
    except Exception as exc:
        raise ChannelError(f"список роликов канала не получить: {str(exc)[:200]}") from None
    _remember(key, cid, title, videos, api=False, full_at=full_at)
    return cid, title, videos


def _remember(key: str, cid: str, title: str, videos: list[Video], *, api: bool, full_at: float) -> None:
    try:
        with LOCK:
            data = read_json(CACHE_FILE, {}) or {}
            data[key] = {"v": CACHE_VERSION, "at": time.time(), "full_at": full_at, "api": api, "cid": cid, "title": title,
                         "videos": [{k: v for k, v in asdict(x).items() if k not in ("score", "recent")} for x in videos]}
            write_json(CACHE_FILE, data)
    except OSError as exc:  # кэш — только экономия: не записался — работаем дальше
        log(f"Каналы: кэш списка не записан ({exc})")


# ---------- рейтинг ----------


def heat(views: int, published: float, now: float) -> float:
    """Просмотры с поправкой на возраст — общая мерка «много и свежо» (доноры и поиск ниш)."""
    return views / max(MIN_AGE_DAYS, (now - published) / 86400) ** AGE_POWER


def rank(videos: list[Video], *, min_sec: float, now: float | None = None) -> list[Video]:
    """Подходящие ролики по «залётности» (heat) — свежие и старые вместе. Мерка не зависит от канала,
    поэтому ролики разных доноров сравниваются напрямую. Без даты (запасной путь без ключей) — после датированных,
    по просмотрам."""
    now = now or time.time()
    ok = [v for v in videos if not v.live and (v.duration == 0 or v.duration >= min_sec) and v.views > 0]
    for v in ok:
        if v.published:
            v.recent = now - v.published <= WINDOW_DAYS * 86400
            v.score = heat(v.views, v.published, now)
        else:
            v.recent, v.score = False, float(v.views)
    return sorted(ok, key=lambda v: (not v.published, -v.score))


def recheck(vid: str, keys: list[str]) -> str:
    """Ролик скрыт — перечитать его канал-донор. → название канала, если открытых роликов там больше нет, иначе «»."""
    with LOCK:
        cache = read_json(CACHE_FILE, {}) or {}
    name = str((ledger().get(vid) or {}).get("channel") or "")
    for key, rec in cache.items():
        if not any(v.get("id") == vid for v in rec.get("videos") or []) and not (name and rec.get("title") == name):
            continue
        if not rec.get("videos"):
            return str(rec.get("title") or key)  # уже знаем: канал пуст
        try:
            cid, title, videos = list_channel(f"https://www.youtube.com/channel/{rec['cid']}", keys, fresh=True)
        except ChannelError as exc:
            log(f"Донор «{rec.get('title')}»: перечитать не вышло ({exc})")
            return ""
        _remember(key, cid, title, videos, api=bool(rec.get("api") and keys), full_at=time.time())
        return title if not videos else ""
    return ""


def empty_note(title: str) -> str:
    return f"у донора «{title}» не осталось открытых роликов: автор скрыл или удалил их. Нужен другой донор"


def pick(url: str, count: int, *, section: str, keys: list[str], jobs: dict | None = None,
         exclude: set[str] | None = None, targets=None, fresh: bool = False) -> dict:
    """count следующих залетевших роликов канала, которых ещё не брали. → {"channel", "id", "videos": [Video],
    "left": сколько подходящих ещё останется, "skipped_short": …}."""
    cid, title, videos = list_channel(url, keys, fresh=True) if fresh else list_channel(url, keys)
    ranked = rank(videos, min_sec=MIN_SEC.get(section, 8 * 60))
    held = set(taken(jobs, targets)) | set(exclude or ())  # exclude — уже выбранные в этом же запуске (другой ссылкой)
    free = [v for v in ranked if v.id not in held]
    chosen = free[:max(0, int(count))]
    left = len(free) - len(chosen)
    _save_channel(cid, title=title, url=url, total=len(ranked), left=left,
                  taken=len([v for v in ranked if v.id in held]) + len(chosen), checked_at=time.time())
    log(f"Каналы: «{title}» — подходящих {len(ranked)}, уже взято {len(ranked) - len(free)}, беру {len(chosen)}, "
        f"останется {left}")
    return {"channel": title, "id": cid, "videos": chosen, "left": left, "total": len(ranked),
            "all": len(videos), "taken_before": len(ranked) - len(free)}


def replacement(donors: list[str], *, section: str, keys: list[str], jobs: dict | None = None,
                targets=None, fresh: bool = False) -> tuple[dict | None, Video | None, list[str]]:
    """Следующий залетевший ролик вместо отбракованного (нет речи, скрыт автором) — по тому же рейтингу, что и при
    запуске: лучший из всех доноров. → (донор, ролик, почему доноры ничего не дали); fresh — первый канал читать заново."""
    entries, why, seen = [], [], set()
    for k, url in enumerate(dict.fromkeys(u for u in donors if u)):
        try:
            got = pick(url, 1, section=section, keys=keys, jobs=jobs, targets=targets, fresh=fresh and k == 0)
        except ChannelError as exc:
            log(f"Замена донора: канал не ответил ({exc})")
            why.append(f"{url}: канал не ответил ({str(exc)[:120]})")
            continue
        if got["id"] in seen:
            continue
        seen.add(got["id"])
        entries.append({**got, "url": url})
        if not got["videos"]:
            why.append(empty_note(got["channel"]) if not got["all"] else
                       f"у донора «{got['channel']}» все подходящие ролики уже переписаны")
    best = spread(entries, 1)
    return (*best[0], why) if best else (None, None, why)


def spread(entries: list[dict], count: int) -> list[tuple[dict, Video]]:
    """Ровно count роликов из каналов-доноров (или сколько есть): каналы сравниваются между собой — берутся ролики
    с самой большой залётностью отовсюду (с сильного канала может уйти больше, со слабого — ничего).
    В entries — результаты pick(): у каждого «videos» (кандидаты по рейтингу). Заполняет entry["taken"], обновляет entry["left"]."""
    for e in entries:
        e["taken"] = 0
    # равная залётность (или нет данных — без ключей) — по очереди: место в своём канале, потом реже бравшийся донор
    pool = [(e, v, i) for e in entries for i, v in enumerate(e["videos"])]
    pool.sort(key=lambda evi: (not getattr(evi[1], "published", 0), -float(getattr(evi[1], "score", 0) or 0),
                               evi[2], int(evi[0].get("taken_before") or 0)))
    out: list[tuple[dict, Video]] = []
    seen: set[str] = set()
    for e, v, _i in pool:
        if len(out) >= max(0, int(count)):
            break
        if v.id in seen:
            continue
        seen.add(v.id)
        out.append((e, v))
        e["taken"] += 1
    for e in entries:
        e["videos"].sort(key=lambda v: v.id not in seen)  # взятые — первыми (для отчёта «что взято»)
        e["left"] = int(e.get("left") or 0) + len(e["videos"]) - e["taken"]  # кандидаты, которые не понадобились
        if e.get("id") and e.get("url"):  # pick записал в учёт «взято» по кандидатам — исправляем на реально взятые
            _save_channel(e["id"], title=e.get("channel") or "", url=e["url"], total=int(e.get("total") or 0),
                          left=e["left"], taken=int(e.get("taken_before") or 0) + e["taken"], checked_at=time.time())
    return out


def stock(donors: list[str], *, section: str, targets=None, jobs: dict | None = None) -> list[dict]:
    """Сколько подходящих роликов осталось у каждого донора для каналов targets — по последнему списку из кэша,
    без запросов. → [{url, title, left (None — канал ещё не читали), at}]."""
    cache = read_json(CACHE_FILE, {}) or {}
    held = set(taken(jobs, targets))
    out, seen = [], set()
    for url in donors:
        rec = cache.get(_cache_key(url))
        if not rec or rec.get("v") != CACHE_VERSION:  # не читали или кэш старой версии (до перечитывания не пугаем)
            out.append({"url": url, "title": "", "left": None, "at": 0, "empty": False})
            continue
        if rec.get("cid") in seen:  # один канал двумя ссылками — считаем раз
            continue
        seen.add(rec.get("cid"))
        ranked = rank([Video(**v) for v in rec.get("videos") or []], min_sec=MIN_SEC.get(section, 8 * 60))
        out.append({"url": url, "title": rec.get("title") or url, "left": sum(v.id not in held for v in ranked),
                    "at": float(rec.get("at") or 0), "empty": not rec.get("videos")})
    return out


def as_dict(v: Video) -> dict:
    return {**asdict(v), "url": v.url}
