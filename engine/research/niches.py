"""Поиск ниш и каналов-конкурентов: на кого равняться.

Пользователь выбирает нишу из встроенного списка (40 «вечнозелёных») или пишет свои ключевые слова.
1. Запросы: ключевые слова (+ нейросеть добавит похожие, если их мало или язык аудитории не русский).
2. YouTube API: средние и длинные ролики по запросам за последние полгода плюс отдельный проход по длинным за
   последний месяц, чтобы новинки не тонули за полугодовыми (Shorts отсекает сам YouTube).
3. Каналы этих роликов → у самых перспективных — последние длинные ролики.
4. Подходит небольшой канал, который РАСТЁТ ПРЯМО СЕЙЧАС — по последним роликам, а не по давнему залёту:
   • подписчиков — не больше потолка из интерфейса (по умолчанию 10 тыс.; чуть выше — до +15% — ещё берём:
     10,5 или 11 тыс. при хороших просмотрах подходят, 20 тыс. — нет);
   • язык: названия роликов — на выбранном языке (или языках): сначала по названиям найденных роликов,
     потом по последним; последнее слово за нейросетью (шаг 6);
   • и ЛИБО стабильно: медиана последних 10 длинных роликов — от 30 тыс. и минимум в 3 раза больше подписчиков,
     ЛИБО «стреляет»: среди последних 10 длинных (и не старше полугода) минимум 2 залёта — от 50 тыс. просмотров
     и в 10+ раз больше подписчиков;
   • и канал «жив»: среди 5 самых свежих длинных роликов — залёт, либо их медиана от 10 тыс. и вдвое больше
     подписчиков, а последний длинный ролик вышел не позже 45 дней назад. Канал, у которого 20 роликов назад был
     миллион, а сейчас по тысяче, или который бросил выкладывать, не подходит. Свежие ролики идут лучше
     прежних (trend > 1) — выше в списке.
   Сложность формата не учитывается — формат пользователь оценивает сам.
5. Порядок: сначала каналы «в волне» — ведутся активно последние месяцы (3+ длинных ролика за 90 дней) и их
   свежие ролики идут прямо сейчас (2+ из 5 самых свежих); потом остальные подходящие. Дата создания канала и число
   роликов не важны: 50 роликов, из которых последние 20 залетают, — тоже «в волне», как и канал на 14 роликах.
   Внутри — «жар» пяти сильнейших роликов (та же мерка, что у доноров: чем больше просмотров и чем ближе
   к сегодня, тем выше), просмотры на подписчика, ускорение (trend); небольшой плюс — недавний старт.
6. Тематика и язык: нейросеть смотрит названия роликов лучших каналов и выкидывает каналы другой ниши и другого
   языка — по образцу («похожие на канал») или по теме поиска.
→ до 20 каналов. Прошедших меньше — ищем дальше сами: ещё до EXPAND_ROUNDS кругов: нейросеть пишет другие
   запросы той же ниши, плюс названия лучших роликов найденных каналов; поиск бесплатный (квота поиска не тратится). Всё ещё мало — добираем похожими с ростом послабее
   (Found.soft, пометка в выдаче): язык, тема, потолок подписчиков и свежесть те же, мягче только просмотры.

«Похожие на канал» (find_similar): вместо ключевых слов — ссылка на канал-образец. Программа читает его (описание,
ключевые слова, самые просматриваемые и свежие ролики), нейросеть выводит тему и язык аудитории и пишет запросы,
плюс по названиям лучших роликов образца ищутся похожие ролики. Дальше — тот же конвейер и те же критерии (пункты 2–6);
сам образец из выдачи исключается. Пороги — в коде (константы ниже), в интерфейсе — язык и потолок подписчиков.
"""

from __future__ import annotations

import hashlib
import math
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Any

from engine.core.jsonish import json_dict
from engine.core.langdetect import title_language
from engine.core.cancel import CancelToken
from engine.core.logutil import log
from engine.publish.store import LOCK, read_json, write_json

RESULTS_FILE = "niches.json"
FAVORITES_FILE = "niche_favorites.json"  # избранные каналы: лежат, пока человек сам не удалит
SEARCH_PAGE = 50
# проходы поиска на каждый запрос (по 100 единиц квоты): Shorts отсекает сам YouTube (medium — 4–20 мин,
# long — от 20 мин). Прохода order=viewCount нет: на многих запросах он отдаёт 0 роликов, а замер 05.12 — 15 каналов,
# найденных только им, и ни один не прошёл отбор (800 единиц квоты впустую)
# третье значение — своё окно в днях: ещё проход по новинкам (без него они тонут за полугодовыми)
SEARCH_PASSES = (("relevance", "medium"), ("relevance", "long"), ("relevance", "long", 30))
MAX_QUERIES = 8
WINDOW_DAYS = 180  # ролики по запросам — за последние полгода
MIN_MINUTES = 5.0  # короче — Shorts, не наш формат
PRE_MIN_VIEWS = 15_000  # найденный ролик канала набрал хотя бы столько — иначе канал не разбираем
DEEP_MAX = 100  # у скольких каналов смотреть последние ролики (2–3 единицы квоты на канал)
UPLOADS_PAGE = 50  # последние загрузки канала — из них берутся длинные ролики
RECENT = 10  # медиана и залёты — по стольким последним длинным роликам (а не по всей истории канала)
NEWEST = 5  # «жив прямо сейчас» — по стольким самым свежим длинным роликам
ALIVE_VIEWS = 10_000  # медиана самых свежих — не меньше…
ALIVE_RATIO = 2.0  # …и во столько раз больше подписчиков (иначе нужен залёт среди свежих)
ACTIVE_DAYS = 45  # последний длинный ролик не старше стольких дней — канал выкладывает прямо сейчас
GAP_DAYS = 180  # пауза в загрузках дольше — канал «начал выкладывать заново»
NEWCOMER_DAYS = 365  # выкладывает не дольше года — «новичок» (небольшой плюс в рейтинге)
WAVE_DAYS = 90  # «ведётся активно последние месяцы» — длинные ролики за последние столько дней…
WAVE_VIDEOS = 3  # …хотя бы столько
WAVE_STRONG = 2  # и среди 5 самых свежих — хотя бы столько роликов «идёт» (от 30 тыс. и в 3+ раза больше подписчиков, или залёт)
STABLE_VIEWS = 30_000  # медиана просмотров последних длинных роликов — не меньше (десятки тысяч)
HIT_VIEWS = 50_000  # «залёт»: длинный ролик набрал хотя бы столько…
HIT_RATIO = 10.0  # …и в столько раз больше подписчиков
MIN_HITS = 2  # столько залётов среди последних RECENT роликов (и не старше полугода) — канал «стреляет»
VERIFY_BATCH = 15  # столько каналов нейросеть проверяет за один вопрос
VERIFY_MAX = 45  # сколько лучших каналов проверять на язык и тематику (дальше не нужно — набрали выдачу)
ANY_OWN_QUERIES = 5  # «любой язык»: запросов на языке образца (3 названия лучших роликов + 2 от нейросети)
ANY_QUERIES = 2  # «любой язык»: запросов на каждый язык (на всех 12 языках — иначе не хватит квоты)
ANY_VERIFY_MAX = 75  # «любой язык»: проверяем больше каналов, чтобы набрать разные языки
HEAT_TOP = 5  # «жар» канала — по стольким сильнейшим роликам
MAX_SUBS = 10_000  # потолок подписчиков по умолчанию (настраивается в интерфейсе)
SUBS_SLACK = 0.15  # сверх потолка ещё берём столько (10 тыс. → до 11,5 тыс.)
MIN_RATIO = 3.0  # медиана просмотров / подписчики — не меньше (просмотры сильно перевешивают)
MIN_LONG = 3  # хотя бы столько длинных роликов — иначе «стабильно» не про него
RESULTS = 20
EXPAND_ROUNDS = 2  # каналов меньше, чем нужно, — столько дополнительных кругов поиска
EXPAND_QUERIES = 10  # новых запросов в круге от нейросети (на все языки поиска вместе)…
EXPAND_TITLES = 3  # …и столько названий лучших роликов найденных каналов
PARALLEL = 4  # бесплатный поиск и разбор каналов — во столько потоков
EXPAND_DEEP = 60  # у скольких новых каналов за круг смотреть последние ролики
EXPAND_PASSES = (("relevance", "long"), ("relevance", "medium"))
SOFT_VIEWS = 2_000  # добор: медиана последних и свежих роликов — от стольких…
SOFT_RATIO = 0.5  # …и свежие набирают не меньше половины числа подписчиков
SOFT_PRE_VIEWS = 3_000  # добор: найденный ролик набрал хотя бы столько (основной порог — PRE_MIN_VIEWS)

CACHE_FILE = "niche_cache.json"  # ответы нейросети и вердикты по каналам: повтор не тратит токены
ASK_TTL = 12 * 3600  # запросы от нейросети живут как кэш поиска YouTube: тот же запрос — и поиск из кэша, без квоты
VERDICT_TTL = 14 * 86400  # язык и тема канала для той же темы поиска меняются медленно
CACHE_MAX = 800

LANG_NAMES = {"ru": "русский", "en": "английский", "es": "испанский", "pt": "португальский", "de": "немецкий",
              "fr": "французский", "it": "итальянский", "pl": "польский", "uk": "украинский", "tr": "турецкий",
              "ro": "румынский", "nl": "нидерландский"}
LANG_REGION = {"ru": "RU", "en": "US", "es": "ES", "pt": "BR", "de": "DE", "fr": "FR", "it": "IT", "pl": "PL",
               "tr": "TR", "uk": "UA", "ro": "RO", "nl": "NL"}


@dataclass
class Filters:
    """Что настраивается из интерфейса: язык (или несколько языков) аудитории (регион — по языку) и потолок
    подписчиков (0 — без потолка). Остальное — константы выше."""
    language: str = "ru"
    languages: list = field(default_factory=list)  # несколько языков сразу; пусто — один, language
    region: str = ""
    results: int = RESULTS
    max_subs: int = MAX_SUBS

    @property
    def langs(self) -> list[str]:
        """Языки поиска: в выдачу идут только каналы на них (пусто — язык не проверяем)."""
        return list(dict.fromkeys(self.languages or ([self.language] if self.language else [])))

    @property
    def subs_limit(self) -> int:
        """Сколько подписчиков ещё берём: потолок + небольшой запас (0 — без ограничения)."""
        return int(self.max_subs * (1 + SUBS_SLACK)) if self.max_subs > 0 else 0

    @classmethod
    def of(cls, raw: dict | None) -> Filters:
        f = cls()
        for k, v in (raw or {}).items():
            if k == "languages":
                items = v.split(",") if isinstance(v, str) else v if isinstance(v, (list, tuple)) else []
                f.languages = list(dict.fromkeys(str(x).strip().lower() for x in items if str(x).strip().lower() in LANG_REGION))
                continue
            if hasattr(f, k) and v not in (None, ""):
                cur = getattr(f, k)
                try:
                    if isinstance(cur, bool):
                        v = v if isinstance(v, bool) else str(v).strip().lower() not in ("0", "false", "no", "off", "нет")
                    setattr(f, k, type(cur)(v))
                except (TypeError, ValueError):
                    pass
        f.results = max(1, min(30, f.results))
        f.max_subs = max(0, f.max_subs)
        if f.languages:
            f.language = f.languages[0]
        return f


@dataclass
class Found:
    id: str
    title: str
    handle: str = ""
    subs: int = 0
    videos: int = 0
    views: int = 0
    created: float = 0.0
    country: str = ""
    best_id: str = ""
    best_title: str = ""
    best_views: int = 0
    hits: int = 0  # сколько его роликов нашлось по запросам ниши
    queries: list[str] = field(default_factory=list)
    recent_avg: int = 0
    recent_median: int = 0
    recent_count: int = 0  # по скольким длинным роликам медиана
    hit_share: float = 0.0  # доля залётов среди последних длинных роликов
    hit_count: int = 0  # залётов среди длинных роликов из последних загрузок (~полгода)
    top_views: int = 0  # самый просматриваемый из них
    heat: int = 0  # «много и свежо»: HEAT_TOP сильнейших роликов вместе
    hot_views: int = 0  # сильнейший из них: просмотры…
    hot_days: int = 0  # …и сколько дней назад вышел
    found_heat: float = 0.0  # то же у лучшего из найденных поиском (служебное — для очереди разбора)
    per_week: float = 0.0
    avg_minutes: float = 0.0
    recent_titles: list[str] = field(default_factory=list)
    titles: list[str] = field(default_factory=list)  # названия найденных поиском роликов (служебное — для языка)
    audio: list[str] = field(default_factory=list)  # язык звука найденных роликов, как указал автор (служебное)
    lang: str = ""  # язык названий — как его определила нейросеть при проверке
    newest_median: int = 0  # медиана NEWEST самых свежих длинных роликов
    newest_hit: bool = False  # среди них (и совсем свежих) есть залёт
    last_days: int = 0  # сколько дней назад вышел последний длинный ролик
    recent_videos: int = 0  # длинных роликов за последние WAVE_DAYS дней
    newest_strong: int = 0  # из 5 самых свежих — сколько «идут» (медианные пороги или залёт)
    trend: float = 0.0  # медиана 5 свежих / медиана 5 предыдущих: больше 1 — ролики набирают всё лучше (0 — не посчитать)
    active_days: int = 0  # сколько дней выкладывает без больших пауз (по загрузкам канала)
    complete: bool = False  # загрузки канала прочитаны целиком — active_days точный
    score: float = 0.0
    anomaly: bool = False
    soft: bool = False  # добор: похожий канал, но рост слабее основных критериев
    uploads: str = ""  # плейлист «все ролики» канала (служебное)
    hidden: bool = False  # канал скрыл число подписчиков — соотношение не посчитать, в выдачу не берём

    @property
    def age_days(self) -> int:
        return int((time.time() - self.created) / 86400) if self.created else 0

    @property
    def newcomer(self) -> bool:
        """Начал выкладывать недавно (дата создания канала не важна: старый канал мог молчать годами)."""
        return self.complete and 0 < self.active_days <= NEWCOMER_DAYS

    @property
    def wave(self) -> bool:
        """«В волне»: канал активно ведётся последние месяцы и его свежие ролики прямо сейчас идут. Число роликов
        на канале значения не имеет: 50 роликов, из которых последние 20 залетают, — тоже здесь."""
        return self.recent_videos >= WAVE_VIDEOS and self.newest_strong >= WAVE_STRONG

    @property
    def ratio(self) -> float:
        return (self.recent_median or self.best_views) / max(1, self.subs)

    def as_dict(self) -> dict:
        return {**{k: v for k, v in asdict(self).items() if k not in ("uploads", "hidden", "found_heat", "titles", "audio")},
                "age_days": self.age_days, "newcomer": self.newcomer, "wave": self.wave,
                "ratio": round(self.ratio, 1),
                "url": f"https://www.youtube.com/channel/{self.id}",
                "best_url": f"https://www.youtube.com/watch?v={self.best_id}" if self.best_id else ""}


# ---------- 1. ниши ----------

def _n(name: str, why: str, *keywords: str) -> dict:
    return {"name": name, "why": why, "keywords": list(keywords)}


# 40 «вечнозелёных» ниш: спрос не зависит от новостей и сезона, ролики годами набирают просмотры из поиска
# и рекомендаций, а видеоряд собирается тем, что умеет программа — фото по кругу, стоковые и YouTube-кадры,
# немного AI-генерации. Ключевые слова — короткие запросы, которыми зрители ищут такие ролики.
EVERGREEN = [
    _n("Судьбы знаменитостей", "Спрос на имена не кончается; видеоряд — фото звезды по кругу",
       "судьба актрисы", "трагическая судьба звезды", "как сложилась жизнь актёра", "последние годы жизни актёра"),
    _n("Звёзды тогда и сейчас", "Ностальгия + любопытство, огромный поиск; только фото",
       "звёзды тогда и сейчас", "как изменились актёры", "актёры фильма спустя годы"),
    _n("Личная жизнь и тайны звёзд", "Сплетни о звёздах прошлого смотрят всегда; фото и хроника",
       "личная жизнь актрисы", "тайны звёзд", "жёны известных актёров", "романы звёзд"),
    _n("Дети и наследники знаменитостей", "Вечное «а как сейчас живут дети звезды»; фото",
       "дети знаменитостей", "как выглядят дети звёзд", "наследство звезды"),
    _n("Королевские семьи", "Монархии — сериал без конца; фото и хроника",
       "королевская семья", "принцесса Диана", "тайны королевской семьи"),
    _n("Жизненные истории", "Аудитория 50+ слушает часами; видеоряд — сток и AI-кадры",
       "жизненные истории", "истории из жизни", "рассказы о жизни"),
    _n("Свекровь и невестка", "Самая «кликабельная» семейная тема; длинные ролики",
       "истории о свекрови", "свекровь и невестка", "наглая родня истории"),
    _n("Истории измены и предательства", "Сильные эмоции — высокое удержание",
       "измена мужа истории", "предательство мужа рассказ", "жена узнала правду"),
    _n("Деревенские рассказы", "Ностальгия по деревне у 55+, спокойный формат",
       "деревенские рассказы", "рассказ о деревне", "жизнь в деревне истории"),
    _n("Рассказы на ночь для взрослых", "Слушают каждый вечер, ролики по часу и больше",
       "рассказы на ночь", "истории перед сном", "добрые рассказы для взрослых"),
    _n("Мистические истории", "Вечный интерес, атмосферный видеоряд из стока и AI",
       "мистические истории", "страшные истории из жизни", "необъяснимые случаи"),
    _n("Аудиорассказы классиков", "Классика бесплатна и не устаревает; голос + картины",
       "рассказы Чехова", "аудиорассказы классиков", "рассказ Шукшина"),
    _n("Притчи и мудрость", "Пересматривают и пересылают; голос + красивые кадры",
       "притча со смыслом", "мудрые притчи", "мудрость жизни"),
    _n("Цитаты и мысли великих", "Короткая подача, огромный поиск",
       "цитаты великих людей", "мудрые слова", "мысли великих людей"),
    _n("Стоицизм и философия", "Растущий интерес к «мудрости для жизни»; статуи, картины, AI",
       "стоицизм", "Марк Аврелий", "философия жизни"),
    _n("Психология отношений", "Каждому близко, много поисковых запросов; голос + слайды",
       "психология отношений", "нарцисс в отношениях", "почему мужчины уходят"),
    _n("Саморазвитие и привычки", "Поиск «как изменить жизнь» вечен; сток",
       "как изменить жизнь", "привычки успешных людей", "сила привычки"),
    _n("Загадки истории", "Не устаревает, картины и архивные фото",
       "загадки истории", "тайны истории", "необъяснимые исторические факты"),
    _n("Древние цивилизации", "Египет, Рим, майя — вечная классика; AI-кадры и сток",
       "древний египет", "древний рим", "тайны древних цивилизаций"),
    _n("Археология и находки", "Находки «переписывают историю» — высокая кликабельность",
       "археологические находки", "необъяснимые находки", "древние артефакты"),
    _n("Жизнь в СССР", "Ностальгия 45+, архивные фото и хроника",
       "жизнь в СССР", "как жили в СССР", "советский быт"),
    _n("Правители и исторические личности", "Биографии царей и императриц смотрят всегда",
       "история императрицы", "жизнь царя", "правители России"),
    _n("Быт в прошлом", "«Как жили раньше» — простой и любимый формат; картины",
       "как жили крестьяне", "быт в средневековье", "как жили люди 100 лет назад"),
    _n("Катастрофы и крушения", "Сильный интерес и долгий поиск; хроника и реконструкции",
       "авиакатастрофа история", "крушение корабля", "крупнейшие катастрофы"),
    _n("Громкие расследования", "True crime — один из самых смотрибельных жанров; фото и сток",
       "громкие уголовные дела", "загадочное исчезновение", "нераскрытые дела"),
    _n("Космос и Вселенная", "Вечное «что там»; NASA-кадры и AI",
       "тайны космоса", "чёрная дыра", "что за пределами вселенной"),
    _n("Океан и его тайны", "Глубины пугают и манят; сток подводных съёмок",
       "тайны океана", "глубоководные существа", "что на дне океана"),
    _n("Удивительные животные", "Безопасно для рекламы, много стока",
       "удивительные животные", "самые опасные животные", "дикая природа"),
    _n("Истории о собаках и кошках", "Трогательные истории спасения — высокий отклик",
       "история собаки", "верная собака история", "спасение животных"),
    _n("Мегапроекты и инженерия", "«Как это построили» — вечный поиск; сток и хроника",
       "мегапроекты", "как построили", "самые большие сооружения"),
    _n("Заброшенные места", "Города-призраки и руины: атмосферно и кликабельно",
       "заброшенные места", "город призрак", "заброшенные города мира"),
    _n("Страны и их странности", "«Как живут в…» — постоянный поиск; сток",
       "как живут люди в", "самые странные страны", "интересные факты о странах"),
    _n("История брендов и компаний", "Истории успеха и провалов; логотипы и фото",
       "история бренда", "как появилась компания", "почему обанкротилась компания"),
    _n("Истории успеха и миллиардеры", "Мотивация + любопытство к деньгам; фото",
       "история успеха", "как стал миллиардером", "биография миллиардера"),
    _n("Изобретения и история вещей", "«Кто придумал» — вечный вопрос; архив и AI",
       "история изобретения", "кто изобрёл", "как появились привычные вещи"),
    _n("Интересные факты", "Подборки фактов смотрят все возрасты; сток",
       "интересные факты", "факты о которых вы не знали", "удивительные факты"),
    _n("Наука простыми словами", "Объяснения «почему так» не устаревают; сток и AI",
       "наука простыми словами", "как устроен мир", "почему так происходит"),
    _n("Тайны съёмок фильмов", "Любимые фильмы и их закулисье; кадры и фото",
       "тайны съёмок фильма", "как снимали фильм", "актёры советского кино"),
    _n("Деньги и финансовая грамотность", "Вечный вопрос «как сберечь»; сток и слайды",
       "финансовая грамотность", "как экономить деньги", "ошибки с деньгами"),
    _n("Народные приметы и традиции", "Аудитория 55+ ищет постоянно; картины и сток",
       "народные приметы", "старинные традиции", "приметы и суеверия"),
]

_QUERIES = """Ты аналитик YouTube. По ключевым словам ниши составь поисковые запросы, которыми зрители ищут такие
ролики на YouTube: короткие (2–5 слов), разные по смыслу, строго на языке аудитории (если ключевые слова на другом
языке — переведи по смыслу). Ответ — только JSON: {"queries": ["…", "…"]}"""

def _cache_on() -> bool:
    from engine.slides import youtube_cache

    return not youtube_cache._off()  # тесты отключают кэши одним флагом


def _cache_get(key: str, ttl: float):
    if not _cache_on():
        return None
    rec = (read_json(CACHE_FILE, {}) or {}).get(key)
    if isinstance(rec, dict) and time.time() - float(rec.get("at") or 0) <= ttl:
        return rec.get("v")
    return None


def _cache_put(entries: dict[str, Any]) -> None:
    if not _cache_on() or not entries:
        return
    with LOCK:
        data = read_json(CACHE_FILE, {})
        data = data if isinstance(data, dict) else {}
        now = time.time()
        data.update({k: {"at": now, "v": v} for k, v in entries.items()})
        live = {k: v for k, v in data.items() if isinstance(v, dict) and now - float(v.get("at") or 0) <= VERDICT_TTL}
        keep = sorted(live.items(), key=lambda kv: -float(kv[1].get("at") or 0))[:CACHE_MAX]
        write_json(CACHE_FILE, dict(keep))


def cached_ask(system: str, user: str, llm, cancel, label: str) -> str:
    """Вопрос нейросети с кэшем на ASK_TTL: тот же вопрос (то же описание канала/ключевые слова/языки) — тот же
    ответ без токенов. Заодно запросы поиска не «плывут» от запуска к запуску, и повторный поиск берётся из кэша
    YouTube без квоты. В кэш попадают только ответы с настоящим JSON."""
    from engine.publish.polls import ask

    key = "ask:" + hashlib.sha1(f"{label}\x00{system}\x00{user}".encode()).hexdigest()
    hit = _cache_get(key, ASK_TTL)
    if isinstance(hit, str):
        return hit
    raw = ask(system, user, llm, cancel, label)
    if json_dict(raw):
        _cache_put({key: raw})
    return raw


def _json(raw: str | None, key: str) -> list:
    val = json_dict(raw).get(key)
    return val if isinstance(val, list) else []


def queries_for(keywords: list[str], language: str, llm, cancel, notes: list[str] | None = None,
                limit: int = MAX_QUERIES) -> list[str]:
    """Поисковые запросы: ключевые слова пользователя + похожие от нейросети, если слов мало.
    Язык аудитории не русский — запросы целиком от нейросети на этом языке (русские слова там ничего не найдут).
    notes — сюда пишется предупреждение, если перевести слова не удалось (искали по словам как есть)."""
    words = list(dict.fromkeys(w.strip() for w in keywords if w and w.strip()))
    foreign = (language or "ru") not in ("ru", "uk")
    out = [] if foreign else list(words)
    if words and (foreign or len(out) < 5):
        try:
            raw = cached_ask(_QUERIES, f"Ключевые слова: {'; '.join(words)}\nЯзык аудитории: {language or 'ru'}\n"
                                       f"Нужно запросов: {max(6, len(words))}", llm, cancel, "niche_queries")
            out += [str(q).strip() for q in _json(raw, "queries") if str(q).strip()]
        except Exception as exc:
            if cancel is not None:
                cancel.check()
            log(f"Ниши: запросы от нейросети не получены ({str(exc)[:120]}) — ищу по ключевым словам")
    if foreign and words and not out:
        if notes is not None:
            notes.append(f"Нейросеть не перевела слова на язык поиска ({language}) — искал по твоим словам как есть. "
                         "Впиши слова на этом языке или подключи нейросеть (Настройки → LLM).")
    if not out:
        out = words
    return list(dict.fromkeys(out))[:limit]


def per_language_limit(n_langs: int) -> int:
    """Сколько запросов на язык: общий бюджет квоты (MAX_QUERIES запросов) делится между языками, но не меньше 3."""
    return MAX_QUERIES if n_langs <= 1 else max(3, MAX_QUERIES // n_langs)


# ---------- 2–5. YouTube API ----------


def _chunks(items: list[str], n: int = 50):
    for k in range(0, len(items), n):
        yield items[k:k + n]


def _int(v) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def search(api, queries: list[str], f: Filters, *, now: datetime | None = None,
           cancel: CancelToken | None = None, progress=None,
           passes: tuple[tuple, ...] = SEARCH_PASSES,
           window_days: int = WINDOW_DAYS, free: bool = False) -> tuple[dict[str, Found], dict[str, dict]]:
    """Ролики по запросам (последние window_days) → (каналы, ролики {id: {...}}).
    free — сразу искать бесплатно, без квоты поиска.
    passes — проходы поиска на каждый запрос (порядок, длительность[, окно в днях]): каждый стоит 100 единиц квоты."""
    from engine.rewrite.channels import KeysExhausted, _iso_duration, _iso_time, heat

    now = now or datetime.now(timezone.utc)
    # до суток: одинаковый запрос в течение дня берётся из кэша поиска, а не тратит квоту заново
    def since(days: int) -> str:
        return (now - timedelta(days=days)).strftime("%Y-%m-%dT00:00:00Z")
    region = f.region or LANG_REGION.get(f.language, "")
    video_q: dict[str, set[str]] = {}
    free_ids: set[str] = set()  # найденные без квоты: дату публикации проверяем сами (ниже)
    # free становится True и сам: квота поиска кончилась — дальше ищем бесплатно
    api_error: Exception | None = None
    ready: dict[tuple, list[str]] = {}
    if free and queries:  # заранее известно, что ищем бесплатно, — сразу в несколько потоков
        from engine.research.free_search import search_ids

        if progress:
            progress(0.05, f"Поиск: ещё {len(queries)} запросов")
        jobs = [(q, order, duration) for q in queries for order, duration, *_own in passes]
        with ThreadPoolExecutor(PARALLEL) as pool:
            ready = dict(zip(jobs, pool.map(lambda j: search_ids(*j, region=region), jobs)))
    for n, q in enumerate(queries, 1):
        if cancel:
            cancel.check()
        if progress:
            progress(0.05 + 0.4 * (n - 1) / max(1, len(queries)), f"Поиск: «{q}» ({n}/{len(queries)})")
        params = {"part": "snippet", "type": "video", "q": q, "maxResults": SEARCH_PAGE,
                  "publishedAfter": since(window_days), **({"relevanceLanguage": f.language} if f.language else {}),
                  **({"regionCode": region} if region else {})}
        for order, duration, *own in passes:
            ids: list[str] = []
            if not free:
                try:
                    data = api.get("search", {**params, "order": order, "videoDuration": duration,
                                              **({"publishedAfter": since(own[0])} if own else {})})
                    ids = [vid for it in data.get("items") or [] if (vid := (it.get("id") or {}).get("videoId"))]
                except KeysExhausted as exc:
                    api_error, free = exc, True
                    log(f"Ниши: поиск через API недоступен ({exc}) — дальше ищу бесплатно, без квоты")
            if free:
                from engine.research.free_search import search_ids

                # своего окна по новинкам бесплатный поиск не умеет (повторил бы соседний проход) — вместо него
                # по просмотрам: квоту это не тратит
                order = "viewCount" if own else order
                ids = ready[(q, order, duration)] if (q, order, duration) in ready else \
                    search_ids(q, order, duration, region=region)
                free_ids.update(ids)
            for vid in ids:
                video_q.setdefault(vid, set()).add(q)
    if free and not video_q and api_error is not None:
        raise api_error  # и бесплатный поиск ничего не дал — честно говорим про ключи
    videos: dict[str, dict] = {}
    for batch in _chunks(list(video_q)):
        data = api.get("videos", {"part": "snippet,statistics,contentDetails", "id": ",".join(batch)})
        for v in data.get("items") or []:
            sn = v.get("snippet") or {}
            if v["id"] in free_ids and (_iso_time(sn.get("publishedAt") or "") or now.timestamp()) < now.timestamp() - window_days * 86400:
                continue  # бесплатный поиск отдаёт «за год» — окно в полгода применяем здесь
            videos[v["id"]] = {"id": v["id"], "title": sn.get("title") or "", "channel": sn.get("channelId") or "",
                               "views": _int((v.get("statistics") or {}).get("viewCount")),
                               "minutes": _iso_duration((v.get("contentDetails") or {}).get("duration") or "") / 60,
                               "ts": _iso_time(sn.get("publishedAt") or ""),
                               # язык звука/ролика, как его указал автор (часто пусто) — «ru», «en-US»…
                               "audio": (sn.get("defaultAudioLanguage") or sn.get("defaultLanguage") or "").lower(),
                               "queries": sorted(video_q.get(v["id"], ()))}
    channels: dict[str, Found] = {}
    for v in videos.values():
        if not v["channel"] or v["minutes"] < MIN_MINUTES:
            continue
        c = channels.setdefault(v["channel"], Found(id=v["channel"], title=""))
        c.hits += 1
        if v["ts"]:
            c.found_heat = max(c.found_heat, heat(v["views"], v["ts"], now.timestamp()))
        c.queries = sorted(set(c.queries) | set(v["queries"]))
        if v["title"] and len(c.titles) < 6:
            c.titles.append(v["title"])
        if v.get("audio"):
            c.audio.append(v["audio"])
        if v["views"] > c.best_views:
            c.best_id, c.best_title, c.best_views = v["id"], v["title"], v["views"]
    from engine.rewrite.channels import _iso_time

    for batch in _chunks(list(channels)):
        data = api.get("channels", {"part": "snippet,statistics,contentDetails", "id": ",".join(batch)})
        for ch in data.get("items") or []:
            c = channels.get(ch["id"])
            if not c:
                continue
            sn, st = ch.get("snippet") or {}, ch.get("statistics") or {}
            c.title, c.handle, c.country = sn.get("title") or "", sn.get("customUrl") or "", sn.get("country") or ""
            c.created = _iso_time(sn.get("publishedAt") or "")
            c.hidden = bool(st.get("hiddenSubscriberCount"))
            c.subs = 0 if c.hidden else _int(st.get("subscriberCount"))
            c.videos, c.views = _int(st.get("videoCount")), _int(st.get("viewCount"))
            c.uploads = ((ch.get("contentDetails") or {}).get("relatedPlaylists") or {}).get("uploads") or ""
    return channels, videos


# близкие языки, которые счёт по словам путает: тут «не тот язык» без нейросети не объявляем
_CONFUSABLE = {frozenset(p) for p in (("es", "pt"), ("es", "it"), ("pt", "it"), ("ro", "it"), ("es", "fr"), ("pt", "fr"),
                                      ("it", "fr"), ("de", "nl"))}


def language_mismatch(c: Found, langs: list[str]) -> bool:
    """Канал уверенно НЕ на выбранных языках. Язык по названиям роликов (последним, если разобраны, и найденным),
    потом по языку звука, который указал автор; ничего не ясно — не отсеиваем (дальше решит нейросеть).
    Язык поиска не из наших (нечем проверять) — не отсеиваем."""
    if not langs or any(code not in LANG_REGION for code in langs):
        return False
    allowed = set(langs)
    if c.lang:
        return c.lang not in allowed
    guess = title_language(" . ".join(dict.fromkeys([*c.recent_titles, *c.titles])))
    if guess:
        if guess in allowed or any(frozenset((guess, a)) in _CONFUSABLE for a in allowed):
            return False
        return True
    tags = {a.split("-")[0] for a in c.audio if a}
    return bool(tags) and not (tags & allowed)


def prefilter(c: Found, f: Filters | None = None) -> list[str]:
    """Дешёвый отсев по найденным роликам — до разбора последних роликов канала."""
    if c.title == "":
        return ["missing"]
    if c.hidden:
        return ["hidden"]
    limit = (f or Filters()).subs_limit
    if limit and c.subs > limit:
        return ["big"]  # уже крупный канал — конкурентов на нём не найти
    if f is not None and language_mismatch(c, f.langs):
        return ["wrong_lang"]  # язык не тот, который искали
    if c.best_views < PRE_MIN_VIEWS:
        return ["small_views"]
    if c.best_views < c.subs:
        return ["skew"]  # даже лучший найденный ролик набрал меньше, чем у канала подписчиков
    return []


def rejects(c: Found, f: Filters | None = None) -> list[str]:
    """Каким условиям канал не прошёл после разбора последних роликов (пусто — подходит)."""
    out = prefilter(c, f)
    if out:
        return out
    if c.recent_count < MIN_LONG:
        out.append("few_long")
    if steady(c) or c.hit_count >= MIN_HITS:
        if c.recent_count >= MIN_LONG and not alive(c):
            out.append("stale")  # когда-то залетало, а сейчас свежие ролики не идут
        if c.recent_count >= MIN_LONG and c.last_days > ACTIVE_DAYS:
            out.append("inactive")  # растёт «прямо сейчас» — значит, выкладывает сейчас, а не бросил
        return out
    if c.recent_median < STABLE_VIEWS:
        out.append("unstable")
    if c.recent_median < MIN_RATIO * max(1, c.subs):
        out.append("low_ratio")
    return out


def steady(c: Found) -> bool:
    """Стабильно сильные просмотры: медиана последних RECENT роликов от 30 тыс. и в 3+ раза больше подписчиков."""
    return c.recent_median >= STABLE_VIEWS and c.recent_median >= MIN_RATIO * max(1, c.subs)


def alive(c: Found) -> bool:
    """Растёт прямо сейчас: среди самых свежих роликов есть залёт или они в целом идут (медиана от 10 тыс.
    и вдвое больше подписчиков)."""
    return c.newest_hit or (c.newest_median >= ALIVE_VIEWS and c.newest_median >= ALIVE_RATIO * max(1, c.subs))


def soft_fit(c: Found, why: list[str]) -> bool:
    """Годится в добор: не хватило только силы просмотров, а канал живой — выкладывает сейчас, и ролики смотрят
    (SOFT_VIEWS, SOFT_RATIO). Язык, потолок подписчиков и давность последнего ролика не смягчаются."""
    return (bool(why) and set(why) <= {"unstable", "low_ratio", "stale", "small_views", "skew"}
            and c.recent_count >= MIN_LONG and c.last_days <= ACTIVE_DAYS
            and min(c.recent_median, c.newest_median) >= SOFT_VIEWS and c.newest_median >= SOFT_RATIO * c.subs)


_MORE = """Ты аналитик YouTube. Ищем каналы той же ниши, что образец; по первым запросам каналов нашлось мало.
Составь ДРУГИЕ короткие (2–5 слов) поисковые запросы, которые приведут к другим каналам этой же ниши: другие герои,
соседние подтемы, другие формулировки. Уже использованные не повторяй. Если в образце есть «ОБЯЗАТЕЛЬНОЕ УТОЧНЕНИЕ» —
все запросы только вокруг него. Для каждого языка из списка — {n} запросов строго на этом языке.
Ответ — только JSON: {"queries": {"en": ["…", "…"]}}"""


def more_queries(topic: str, langs: list[str], used: list[str], llm, cancel) -> dict[str, list[str]]:
    """Ещё запросы той же ниши → {язык: [запросы]}; нейросеть не ответила — пусто."""
    n = max(2, math.ceil(EXPAND_QUERIES / max(1, len(langs))))
    seen = {q.casefold() for q in used}
    try:
        raw = cached_ask(_MORE.replace("{n}", str(n)), f"ОБРАЗЕЦ: {topic}\nЯзыки: {', '.join(langs)}\n"
                         f"Использованы: {'; '.join(used)}", llm, cancel, "niche_queries")
        qmap = json_dict(raw).get("queries")
    except Exception as exc:
        if cancel is not None:
            cancel.check()
        log(f"Ниши: новые запросы от нейросети не получены ({str(exc)[:120]})")
        return {}
    if isinstance(qmap, list) and len(langs) == 1:
        qmap = {langs[0]: qmap}
    out: dict[str, list[str]] = {}
    for code in langs if isinstance(qmap, dict) else []:
        rows = qmap.get(code)
        qs = [q for x in (rows if isinstance(rows, list) else []) if (q := str(x).strip()) and q.casefold() not in seen]
        if qs:
            out[code] = list(dict.fromkeys(qs))[:n]
    return out


def is_hit(views: int, subs: int) -> bool:
    return views >= HIT_VIEWS and views >= HIT_RATIO * max(1, subs)


def passes(c: Found, f: Filters | None = None) -> bool:
    return not rejects(c, f)


def deepen(api, c: Found, f: Filters | None = None) -> None:
    """Последние длинные ролики канала: «жар», медиана просмотров, залёты, частота, длительность — и растёт ли канал
    прямо сейчас (по свежим роликам), и давно ли он выкладывает (по загрузкам, а не по дате создания канала)."""
    from engine.rewrite.channels import _iso_duration, _iso_time, heat

    if not c.uploads:
        return
    data = api.get("playlistItems", {"part": "contentDetails", "playlistId": c.uploads, "maxResults": UPLOADS_PAGE})
    ids = [i["contentDetails"]["videoId"] for i in data.get("items") or [] if (i.get("contentDetails") or {}).get("videoId")]
    c.complete = not data.get("nextPageToken")  # все загрузки уместились в одну страницу — старт выкладывания виден точно
    rows = []
    for batch in _chunks(ids):
        data = api.get("videos", {"part": "snippet,statistics,contentDetails", "id": ",".join(batch)})
        for v in data.get("items") or []:
            rows.append((_int((v.get("statistics") or {}).get("viewCount")),
                         _iso_time((v.get("snippet") or {}).get("publishedAt") or ""),
                         _iso_duration((v.get("contentDetails") or {}).get("duration") or "") / 60,
                         (v.get("snippet") or {}).get("title") or ""))
    # «жар» — по всем длинным, включая вышедшие вчера: уже набрал — значит набрал
    now = time.time()
    hot = sorted(((heat(r[0], r[1], now), r[0], r[1]) for r in rows if r[2] >= MIN_MINUTES and r[1]), reverse=True)
    if hot:
        c.heat = int(sum(h for h, _v, _t in hot[:HEAT_TOP]))
        c.hot_views, c.hot_days = hot[0][1], max(0, int((now - hot[0][2]) / 86400))
    # когда канал начал выкладывать: идём от свежего ролика назад до паузы дольше GAP_DAYS (любые загрузки, и Shorts)
    stamps = sorted((r[1] for r in rows if r[1]), reverse=True)
    if stamps:
        start = stamps[0]
        for t in stamps[1:]:
            if start - t > GAP_DAYS * 86400:
                break
            start = t
        c.active_days = max(1, int((now - start) / 86400))
    # Shorts не считаем; свежие (меньше 3 дней) ещё не набрали — в медиану не берём
    fresh = now - 3 * 86400
    newest_first = sorted((r for r in rows if r[2] >= MIN_MINUTES), key=lambda r: -r[1])  # со свежими: залёт за день виден
    all_long = [r for r in newest_first if not r[1] or r[1] < fresh]
    long_ = all_long[:RECENT]
    if not long_:
        return
    # залёты — только среди последних RECENT роликов и не старше полугода: давний залёт «20 роликов назад» не в счёт
    window = [r for r in newest_first[:RECENT] if not r[1] or now - r[1] <= WINDOW_DAYS * 86400]
    c.hit_count = sum(1 for r in window if is_hit(r[0], c.subs))
    c.top_views = max((r[0] for r in window), default=0)
    c.newest_hit = any(is_hit(r[0], c.subs) for r in newest_first[:NEWEST])
    c.newest_median = int(statistics.median(r[0] for r in all_long[:NEWEST]))
    c.recent_videos = sum(1 for r in newest_first if r[1] and now - r[1] <= WAVE_DAYS * 86400)
    bar = max(STABLE_VIEWS, MIN_RATIO * max(1, c.subs))
    c.newest_strong = sum(1 for r in newest_first[:NEWEST] if r[0] >= bar or is_hit(r[0], c.subs))
    c.last_days = max(0, int((now - next((r[1] for r in newest_first if r[1]), now)) / 86400))
    before = [r[0] for r in all_long[NEWEST:RECENT]]
    if len(before) >= 3 and statistics.median(before) > 0:
        c.trend = round(c.newest_median / statistics.median(before), 2)
    views = [r[0] for r in long_]
    c.recent_count = len(views)
    c.recent_avg, c.recent_median = int(statistics.mean(views)), int(statistics.median(views))
    c.hit_share = round(sum(1 for v in views if is_hit(v, c.subs)) / len(views), 2)
    stamps = sorted(r[1] for r in long_ if r[1])
    if len(stamps) >= 2:
        weeks = max(1 / 7, (stamps[-1] - stamps[0]) / (7 * 86400))
        c.per_week = round((len(stamps) - 1) / weeks, 1)
    c.avg_minutes = round(statistics.mean(r[2] for r in long_), 1)
    c.recent_titles = [r[3] for r in long_][:10]


def score(c: Found, f: Filters | None = None) -> float:
    """Выше — у кого ролики набрали больше и недавнее (heat); дальше — просмотры на подписчика, свежие ролики,
    стабильность. Число роликов на канале почти не влияет (небольшой плюс малым каналам); «новичок» — небольшой
    плюс. Главный приоритет в выдаче — «в волне» (Found.wave) — стоит в rank_key."""
    reach = max(c.recent_median, c.top_views // 3)  # «стреляющий» канал — по его залётам, не только по медиане
    fresh = 8 * math.log10(1 + c.heat)
    pace = math.log10(min(3.0, max(0.33, c.trend))) if c.trend else 0.0  # свежие ролики идут лучше прежних — выше
    return round(fresh + math.log10(1 + reach / max(1, c.subs)) + 0.5 * math.log10(1 + c.newest_median / max(1, c.subs))
                 + pace
                 + c.hit_share
                 + 0.15 * min(c.hit_count, 6)
                 - 0.15 * math.log10(1 + c.videos / 50) + (0.5 if c.newcomer else 0) + 0.1 * min(c.hits, 5), 3)


def rank_key(c: Found) -> tuple:
    """Порядок выдачи: добор (soft) — всегда после прошедших все критерии; сначала каналы «в волне» (активны последние месяцы, свежие ролики идут сейчас) — любого
    размера и возраста; потом остальные подходящие. Внутри — по score."""
    return (c.soft, not c.wave, -c.score)


def find(niche: str, keywords: list[str], f: Filters, keys: list[str], llm: tuple[str, str, str] | None, *,
         cancel: CancelToken | None = None, progress=None) -> dict[str, Any]:
    """Весь поиск → {"channels": [...], "stats": {...}}; итог сохраняется в историю поисков.
    niche — подпись поиска (название выбранной ниши), keywords — по чему искать."""
    if not keys:
        raise ValueError("нужен ключ YouTube Data API (Настройки → YouTube)")
    notes: list[str] = []
    langs = f.langs or [f.language]
    by_lang = {code: queries_for(keywords or [niche], code, llm, cancel, notes, per_language_limit(len(langs)))
               for code in langs}
    if not any(by_lang.values()):
        raise ValueError("впиши ключевые слова или выбери нишу")
    label = niche.strip() or next(q for qs in by_lang.values() for q in qs)
    topic = f"{label}; ключевые слова: {', '.join(keywords or [niche])}"
    return _search_and_rank(label, list(keywords), by_lang, f, keys, extra={"notes": notes} if notes else None,
                            topic=topic, llm=llm, cancel=cancel, progress=progress)


def search_languages(api, by_lang: dict[str, list[str]], f: Filters, *, cancel: CancelToken | None = None,
                     progress=None, passes: tuple[tuple, ...] = SEARCH_PASSES,
                     free: bool = False) -> tuple[dict[str, Found], dict[str, dict]]:
    """Поиск по каждому языку своими запросами (relevanceLanguage и регион — языка) → общий набор каналов и роликов."""
    channels: dict[str, Found] = {}
    videos: dict[str, dict] = {}
    langs = [code for code, qs in by_lang.items() if qs]
    for n, code in enumerate(langs):
        fl = replace(f, language=code, languages=[code] if code else [], region=f.region if len(langs) == 1 else "")
        part = (lambda p, m, n=n: progress((n + p) / len(langs), m)) if progress else None
        found, vids = search(api, by_lang[code], fl, cancel=cancel, progress=part, passes=passes, free=free)
        for cid, c in found.items():
            old = channels.get(cid)
            if old is None:
                channels[cid] = c
                continue
            old.hits += c.hits
            old.queries = sorted(set(old.queries) | set(c.queries))
            old.titles = [*old.titles, *c.titles][:10]
            old.audio += c.audio
            old.found_heat = max(old.found_heat, c.found_heat)
        videos.update(vids)
    return channels, videos


def guess_language(c: Found) -> str:
    """Язык канала для подписи: от нейросети, иначе по названиям роликов, иначе по языку звука."""
    if c.lang:
        return c.lang
    guess = title_language(" . ".join(dict.fromkeys([*c.recent_titles, *c.titles])))
    if guess:
        return guess
    tags = [a.split("-")[0] for a in c.audio if a]
    return max(set(tags), key=tags.count) if tags else ""


def spread_languages(chs: list[Found], n: int) -> list[Found]:
    """n каналов в порядке выдачи, но не больше трети от каждого языка — чтобы один язык не занял весь список.
    Языков мало и мест остались — добираем лучшими из оставшихся."""
    cap = max(2, math.ceil(n / 3))
    count: dict[str, int] = {}
    chosen: list[Found] = []
    for c in chs:
        if len(chosen) >= n:
            break
        if count.get(c.lang, 0) < cap:
            count[c.lang] = count.get(c.lang, 0) + 1
            chosen.append(c)
    for c in chs:
        if len(chosen) >= n:
            break
        if c not in chosen:
            chosen.append(c)
    return [c for c in chs if c in chosen]


_VERIFY = """Ты отбираешь каналы YouTube для конкурентного анализа: нужны каналы той же ниши, что образец.
ОБРАЗЕЦ: {topic}
Нужный язык названий роликов: {langs}.
Дан список каналов: номер, название и названия их последних роликов.
Для КАЖДОГО канала определи:
- lang — язык названий роликов канала, двухбуквенный код (ru, uk, en, es, pt, de, fr, it, pl, tr, ro, nl; другой язык — его код);
- on_topic — true, если канал в целом снимает ту же тему и для той же аудитории, что образец. Другой формат и
  соседние подниши допустимы (образец — судьбы звёзд, канал — личная жизнь и тайны звёзд: подходит). Канал про
  другую область (игры, новости, политика, обучение, спорт, музыка, обзоры товаров и т.п.) — false, даже если
  один-два ролика случайно пересекаются с темой образца. Совпало только слово, а канал для других зрителей (проповеди
  местной церкви, политика и новости другой страны) — тоже false.
  Если в образце есть «ОБЯЗАТЕЛЬНОЕ УТОЧНЕНИЕ» — канал подходит, только если большая часть его роликов именно про
  это уточнение; канал на общую тему образца без этого акцента — false.
Ответ — только JSON: {"channels": [{"n": 1, "lang": "pl", "on_topic": true}]}"""


def verify(ranked: list[Found], topic: str, langs: list[str], llm, cancel, want: int,
           dropped: dict[str, int], notes: list[str], limit: int = VERIFY_MAX) -> list[Found]:
    """Лучшие по порядку выдачи каналы → проверка нейросетью: язык названий и тема (та же ниша, что у образца).
    Идём пачками, пока не наберём want подходящих; не ответила — остаются каналы, прошедшие локальные проверки."""
    from engine.publish.polls import ask

    kept: list[Found] = []
    wrong: list[str] = []
    failed = False
    names = ", ".join(LANG_NAMES.get(code, code) for code in langs) if langs else "любой"
    prompt = _VERIFY.replace("{topic}", topic or "—").replace("{langs}", names if len(langs) < 6 else
                                                               "любой из: " + names)
    tkey = hashlib.sha1(f"{_VERIFY}|{topic}|{names}".encode()).hexdigest()[:12]  # вердикт — для этих правил, темы и языков
    for k in range(0, min(len(ranked), limit), VERIFY_BATCH):
        if len(kept) >= want:
            break
        batch = ranked[k:k + VERIFY_BATCH]
        verdict: dict[int, dict] = {}
        todo: list[tuple[int, Found]] = []  # кого ещё не проверяли: уже проверенных для этой темы не спрашиваем
        for n, c in enumerate(batch, 1):
            old = _cache_get(f"v:{tkey}:{c.id}", VERDICT_TTL)
            if isinstance(old, dict):
                verdict[n] = old
            else:
                todo.append((n, c))
        if todo and not failed:
            listing = "\n\n".join(f"{i}. {c.title}\n" + "\n".join(f"   - {t}" for t in (c.recent_titles or c.titles)[:6])
                                   for i, (_n, c) in enumerate(todo, 1))
            for attempt in range(2):
                try:
                    data = json_dict(ask(prompt, listing, llm, cancel, "niche_verify"))
                    fresh: dict[str, Any] = {}
                    for row in data.get("channels") or []:
                        i = int(row.get("n") or 0) if isinstance(row, dict) else 0
                        if 1 <= i <= len(todo):
                            n, c = todo[i - 1]
                            verdict[n] = {"lang": str(row.get("lang") or "").strip().lower()[:2],
                                          "on_topic": row.get("on_topic")}
                            fresh[f"v:{tkey}:{c.id}"] = verdict[n]
                    _cache_put(fresh)
                    break
                except Exception as exc:
                    if cancel is not None:
                        cancel.check()
                    if attempt:
                        failed = True
                        log(f"Ниши: нейросеть не проверила пачку каналов ({str(exc)[:120]})")
        for n, c in enumerate(batch, 1):
            row = verdict.get(n) or {}
            c.lang = str(row.get("lang") or "").strip().lower()[:2]
            if c.lang and language_mismatch(c, langs):
                dropped["wrong_lang"] = dropped.get("wrong_lang", 0) + 1
                wrong.append(c.title)
            elif row.get("on_topic") is False:
                dropped["off_topic"] = dropped.get("off_topic", 0) + 1
            else:
                kept.append(c)
    if failed:
        notes.append("Нейросеть не проверила язык и тему части каналов — в выдаче могут быть каналы из соседних ниш. "
                     "Проверь Codex или ключ LLM (Настройки).")
    if wrong:
        log(f"Ниши: не тот язык по оценке нейросети — {', '.join(wrong[:8])}")
    return kept


def _search_and_rank(label: str, keywords: list[str], by_lang: dict[str, list[str]], f: Filters, keys: list[str], *,
                     exclude: frozenset[str] = frozenset(), extra: dict | None = None, topic: str = "", llm=None,
                     spread: bool = False, cancel: CancelToken | None = None, progress=None) -> dict[str, Any]:
    """Общий конвейер: запросы → ролики → каналы → отсев по критериям → рейтинг → проверка языка и темы → история.
    exclude — каналы, которых в выдаче быть не должно (образец в «похожих»); by_lang — запросы по языкам;
    spread — каналы на многих языках: в выдаче языки вперемешку, у каждого канала подпись языка."""
    from engine.rewrite.channels import _Api

    queries = list(dict.fromkeys(q for qs in by_lang.values() for q in qs))
    log(f"Ниши: «{label}» — языки {', '.join(f.langs) or 'любые'}, запросы: {', '.join(queries)}")
    api = _Api(keys)
    dropped: dict[str, int] = {}
    notes: list[str] = list((extra or {}).get("notes") or [])
    try:
        channels, videos = search_languages(api, by_lang, f, cancel=cancel,
                                            progress=(lambda p, m: progress(0.05 + 0.4 * p, m)) if progress else None)
        for cid in exclude:
            channels.pop(cid, None)
        reasons: dict[str, list[str]] = {}  # канал → почему не прошёл
        deep: list[Found] = []

        def look(c: Found) -> None:
            if cancel:
                cancel.check()
            try:
                deepen(api, c, f)
            except Exception as exc:
                log(f"Ниши: последние ролики «{c.title}» не получены ({str(exc)[:120]})")

        def dig(batch: list[Found], lo: float, hi: float) -> None:
            """Последние ролики каналов — в несколько потоков."""
            with ThreadPoolExecutor(PARALLEL) as pool:
                for n, (c, _none) in enumerate(zip(batch, pool.map(look, batch)), 1):
                    if progress:
                        progress(lo + (hi - lo) * n / len(batch), f"Каналы: {n}/{len(batch)} — {c.title}")
            for c in batch:
                # в 10+ раз больше подписчиков стабильно, или ролик-миллионник
                c.anomaly = c.recent_median >= 10 * max(1, c.subs) or c.top_views >= 1_000_000
                c.score = score(c, f)

        def examine(found: dict[str, Found], limit: int, lo: float, hi: float) -> list[Found]:
            """Отсев и разбор последних роликов новых каналов → прошедшие все критерии, лучшие первыми."""
            cands = []
            for c in found.values():
                why = prefilter(c, f)
                if why:
                    reasons[c.id] = why[:1]
                else:
                    cands.append(c)
            # самые перспективные — первыми: много просмотров найденного ролика на подписчика, меньше роликов на канале
            cands.sort(key=lambda c: -(math.log10(1 + c.found_heat) + math.log10(1 + c.best_views)
                                       + math.log10(1 + c.best_views / max(1, c.subs)) - 0.15 * math.log10(1 + c.videos / 50)))
            for c in cands[limit:]:
                reasons[c.id] = ["not_checked"]
            batch, passed = cands[:limit], []
            dig(batch, lo, hi)
            for c in batch:
                why = rejects(c, f)
                if why:
                    reasons[c.id] = why
                else:
                    passed.append(c)
            deep.extend(batch)
            return sorted(passed, key=rank_key)

        def check(chs: list[Found], want: int) -> list[Found]:
            return verify(chs, topic, f.langs, llm, cancel, want, dropped, notes, ANY_VERIFY_MAX if spread else VERIFY_MAX)

        good = examine(channels, DEEP_MAX, 0.5, 0.65)
        if progress:
            progress(0.65, "Проверяю язык и тему каналов…")
        kept = check(good, f.results * 2 if spread else f.results)
        added: list[str] = []
        for step in range(EXPAND_ROUNDS):
            if spread or len(kept) >= f.results:
                break  # «любой язык» и так ищет широко
            more = more_queries(topic, f.langs or [f.language], [*queries, *added], llm, cancel)
            used = {q.casefold() for q in [*queries, *added]}
            titles = [c for c in kept if c.best_title.strip() and c.best_title.strip().casefold() not in used]
            for c in titles[:EXPAND_TITLES]:  # ролик с таким названием приводит к соседям по теме
                lang = guess_language(c)
                more.setdefault(lang if lang in f.langs else f.language, []).append(c.best_title.strip())
            if not more:
                break
            log(f"Ниши: подошло {len(kept)} из {f.results} — ищу ещё, круг {step + 1}: "
                f"{'; '.join(q for qs in more.values() for q in qs)}")
            lo = 0.66 + 0.12 * step
            try:
                found, vids = search_languages(api, more, f, cancel=cancel, passes=EXPAND_PASSES, free=True, progress=(
                    lambda p, m, lo=lo: progress(lo + 0.06 * p, m)) if progress else None)
            except Exception as exc:
                if cancel is not None:
                    cancel.check()
                log(f"Ниши: дополнительный поиск не удался ({str(exc)[:120]})")
                break
            videos.update(vids)
            added += [q for qs in more.values() for q in qs]
            fresh = {cid: c for cid, c in found.items()
                     if cid not in exclude and (cid not in channels or reasons.get(cid) == ["small_views"])}
            for cid in fresh:
                reasons.pop(cid, None)
            channels.update(fresh)
            new = examine(fresh, EXPAND_DEEP, lo + 0.06, lo + 0.12)
            good += new
            kept = sorted([*kept, *check(new, f.results - len(kept))], key=rank_key)
        strict = len(kept)
        if strict < f.results:
            # добор: тем, у кого не хватило только просмотров найденного ролика, тоже смотрим последние
            weak = sorted((c for c in channels.values() if reasons.get(c.id) in (["small_views"], ["skew"])
                           and c.best_views >= max(SOFT_PRE_VIEWS, SOFT_RATIO * c.subs)),
                          key=lambda c: -c.best_views / max(1, c.subs))[:EXPAND_DEEP]
            dig(weak, 0.9, 0.94)
            deep += weak
            soft = [c for c in deep if soft_fit(c, reasons.get(c.id) or [])]
            for c in soft:
                c.soft = True
                reasons.pop(c.id, None)
            if progress:
                progress(0.95, "Проверяю язык и тему каналов…")
            kept += check(sorted(soft, key=rank_key), f.results - strict)
    finally:
        spent, from_cache = getattr(api, "units", 0), getattr(api, "cached", 0)
        api.close()
    dropped["short"] = sum(1 for v in videos.values() if v["minutes"] < MIN_MINUTES)
    for why in reasons.values():
        for k in why:
            dropped[k] = dropped.get(k, 0) + 1
    for c in kept:
        c.lang = guess_language(c)  # у каждого канала в выдаче подписан язык
    top = spread_languages(kept, f.results) if spread else kept[:f.results]
    extra_n = sum(1 for c in top if c.soft)
    if extra_n:
        notes.append(f"Все критерии роста прошли каналов: {len(top) - extra_n}. Ещё {extra_n} — похожие, но рост у них "
                     "слабее: они в конце списка с пометкой «рост слабее».")
    dropped = {k: n for k, n in dropped.items() if n}
    log(f"Ниши: роликов {len(videos)}, каналов {len(channels)}, разобрано {len(deep)}, подошли {len(good)}, "
        f"в выдаче {len(top)}, отсеяно {dropped}")
    focus = ((extra or {}).get("similar") or {}).get("focus") or ""
    if focus and len(top) < f.results:  # узкое уточнение — каналов меньше, общими не добиваем
        notes.append(f"С уточнением «{focus}» подошло каналов: {len(top)} из {f.results} — каналы без этого "
                     "акцента отсеяны. Нужно больше — сформулируй уточнение шире.")
    out_extra = {**(extra or {}), **({"notes": notes} if notes else {})}
    result = {"id": f"{time.time():.6f}", "niche": label, "keywords": list(keywords), "queries": queries,
              **({"more_queries": added} if added else {}),
              "filters": asdict(f), "at": time.time(), **out_extra,
              "stats": {"videos": len(videos), "channels": len(channels), "checked": len(deep), "passed": len(good), "soft": extra_n,
                        "dropped": dropped, "quota": spent, "cached_searches": from_cache},
              "channels": [c.as_dict() for c in top]}
    save(result)
    return result


# ---------- похожие на канал ----------

_VIDEO_ID = r"(?:youtu\.be/|youtube\.com/(?:watch\?(?:[^#\s]*&)?v=|shorts/|live/|embed/))([\w-]{11})"
SAMPLE_TITLES = 12  # сколько названий роликов образца отдаём нейросети
TITLE_QUERIES = 3  # по стольким названиям лучших роликов образца ищем похожие ролики

_SIMILAR = """Ты аналитик YouTube. Тебе дан канал-образец: описание, ключевые слова и названия его роликов
(самые просматриваемые и свежие). Нужно найти ПОХОЖИЕ каналы: та же тема и подача, та же аудитория.
Определи:
- topic — о чём канал, одной короткой фразой на русском (тема и формат: «судьбы советских актрис, документальные рассказы»);
- language — язык аудитории канала, код (ru, en, es, pt, de, fr, it, pl, tr, uk);
- queries — {n} поисковых запросов, которыми зритель такого канала ищет ролики на YouTube: короткие (2–5 слов),
  разные по смыслу (тема, герои, формат, типичные формулировки названий), СТРОГО на языке {target}.
  Не называй сам канал и не ищи его имя — нужны другие каналы.
- titles — только если язык поиска ЗАДАН и отличается от языка канала: названия роликов, помеченные [лучшие],
  переведи на язык поиска (естественно, как их назвал бы местный автор), по порядку; иначе пустой список.
Ответ — только JSON: {"topic": "…", "language": "ru", "queries": ["…", "…"], "titles": []}"""


class SimilarError(ValueError):
    """Образец не найден или не понят — сообщение показывается пользователю."""


def resolve_channel(api, url: str) -> dict:
    """Ссылка на канал или на ролик → данные канала-образца (snippet, statistics, contentDetails, brandingSettings)."""
    import re

    from engine.rewrite.channels import ChannelError, _channel_query

    text = (url or "").strip()
    if not text:
        raise SimilarError("Вставь ссылку на канал: youtube.com/@имя или youtube.com/channel/UC…")
    part = "snippet,statistics,contentDetails,brandingSettings"
    m = re.search(_VIDEO_ID, text)
    if m and not re.search(r"(UC[\w-]{22})|youtube\.com/@", text):
        data = api.get("videos", {"part": "snippet", "id": m.group(1)})
        items = data.get("items") or []
        if not items:
            raise SimilarError(f"Ролик не найден: {text}")
        query = {"id": items[0]["snippet"]["channelId"]}
    else:
        try:
            query = _channel_query(text)
        except ChannelError as exc:
            custom = re.search(r"youtube\.com/c/([^/?#\s]+)", text)
            if not custom:
                raise SimilarError(str(exc)) from None
            found = api.get("search", {"part": "snippet", "type": "channel", "q": custom.group(1), "maxResults": 1})
            hit = (found.get("items") or [{}])[0].get("snippet", {}).get("channelId")
            if not hit:
                raise SimilarError(f"Канал не найден: {text}") from None
            query = {"id": hit}
    data = api.get("channels", {"part": part, **query})
    items = data.get("items") or []
    if not items and "forUsername" in query:  # у /c/имя часто нет «username» — ищем по названию
        found = api.get("search", {"part": "snippet", "type": "channel", "q": query["forUsername"], "maxResults": 1})
        hit = (found.get("items") or [{}])[0].get("snippet", {}).get("channelId")
        items = (api.get("channels", {"part": part, "id": hit}).get("items") or []) if hit else []
    if not items:
        raise SimilarError(f"Канал не найден: {text}")
    return items[0]


def sample_videos(api, channel: dict) -> list[dict]:
    """Ролики образца: [{title, views, minutes, ts}] — последние загрузки; Shorts в выборку не идут."""
    from engine.rewrite.channels import _iso_duration, _iso_time

    uploads = ((channel.get("contentDetails") or {}).get("relatedPlaylists") or {}).get("uploads") or ""
    if not uploads:
        return []
    data = api.get("playlistItems", {"part": "contentDetails", "playlistId": uploads, "maxResults": UPLOADS_PAGE})
    ids = [i["contentDetails"]["videoId"] for i in data.get("items") or [] if (i.get("contentDetails") or {}).get("videoId")]
    out = []
    for batch in _chunks(ids):
        for v in api.get("videos", {"part": "snippet,statistics,contentDetails", "id": ",".join(batch)}).get("items") or []:
            minutes = _iso_duration((v.get("contentDetails") or {}).get("duration") or "") / 60
            if minutes >= MIN_MINUTES:
                out.append({"title": (v.get("snippet") or {}).get("title") or "", "minutes": minutes,
                            "views": _int((v.get("statistics") or {}).get("viewCount")),
                            "ts": _iso_time((v.get("snippet") or {}).get("publishedAt") or "")})
    return out


class SimilarLanguageError(SimilarError):
    """Язык поиска задан, а запросы на нём составить нечем (нет нейросети) — искать по чужим словам бессмысленно."""


FOCUS_MAX = 300  # символов уточнения


def focus_block(focus: str) -> str:
    """Уточнение человека («звёзды чукотского происхождения») — в вопрос нейросети о запросах."""
    focus = " ".join(str(focus or "").split())[:FOCUS_MAX]
    if not focus:
        return ""
    return ("\n\nОБЯЗАТЕЛЬНОЕ УТОЧНЕНИЕ человека (главнее общей темы образца): " + focus
            + "\nВсе запросы строй вокруг этого уточнения: ищем каналы именно с таким акцентом, а не на общую тему.")


def similar_queries(channel: dict, videos: list[dict], language: str, llm, cancel,
                    forced: str = "", limit: int = MAX_QUERIES, focus: str = "") -> tuple[list[str], str, str]:
    """→ (запросы, тема, язык аудитории образца; пусто — не определён). Нейросеть выводит тему/язык и пишет запросы; плюс названия лучших
    роликов образца — по ним YouTube сам находит ролики на то же. Нейросети нет — только названия и ключевые слова.
    forced — язык поиска, который выбрал человек: запросы и названия-образцы только на нём (а не на языке образца)."""
    sn = channel.get("snippet") or {}
    keywords = ((channel.get("brandingSettings") or {}).get("channel") or {}).get("keywords") or ""
    top = sorted(videos, key=lambda v: -v["views"])
    fresh = sorted(videos, key=lambda v: -v["ts"])
    titles = list(dict.fromkeys(v["title"] for v in [*top[:SAMPLE_TITLES // 2], *fresh] if v["title"]))[:SAMPLE_TITLES]
    topic, lang, queries, translated = "", "", [], []
    by_title = [v["title"] for v in top if v["title"]][:TITLE_QUERIES]
    if titles or sn.get("description"):
        try:
            target = f"поиска «{forced}» (задан человеком)" if forced else "аудитории"
            marked = [f"- {t}" + (" [лучшие]" if t in by_title else "") for t in titles]
            raw = cached_ask(_SIMILAR.replace("{n}", "6").replace("{target}", target),
                      f"Канал: {sn.get('title') or ''}\nОписание: {(sn.get('description') or '')[:600]}\n"
                      f"Ключевые слова канала: {keywords[:300]}\nЗаписанный язык канала: {sn.get('defaultLanguage') or '—'}\n"
                      + (f"Язык поиска (ЗАДАН): {forced}\n" if forced else "")
                      + "Названия роликов:\n" + "\n".join(marked) + focus_block(focus), llm, cancel, "niche_similar")
            data = json_dict(raw)
            topic = str(data.get("topic") or "").strip()[:160]
            lang = str(data.get("language") or "").strip().lower()[:2]
            queries = [str(q).strip() for q in (data.get("queries") or []) if str(q).strip()]
            translated = [str(t).strip() for t in (data.get("titles") or []) if str(t).strip()][:TITLE_QUERIES]
        except Exception as exc:
            if cancel is not None:
                cancel.check()
            log(f"Ниши: нейросеть не описала образец ({str(exc)[:120]}) — ищу по названиям его роликов")
    own = (sn.get("defaultLanguage") or "").lower()[:2]
    foreign = bool(forced) and lang != forced and own != forced  # язык поиска не совпадает с языком образца
    if foreign and not queries:
        # чужими словами образца искать нечего: английские запросы вернут английские каналы
        raise SimilarLanguageError(
            f"Образец на другом языке (не «{forced}»), а перевести запросы на язык поиска нечем — "
            "подключи нейросеть (Настройки → LLM) или выбери «Как у канала».")
    if not queries:
        import re

        # ключевые слова канала: «слово "несколько слов" ещё» — берём фразы в кавычках и отдельные слова от 4 букв
        words = [a or b for a, b in re.findall(r'"([^"]+)"|(\S+)', keywords)]
        queries = [w for w in words if len(w) >= 4][:3]
    # названия лучших роликов образца: ролик с таким названием найдёт соседей по теме;
    # язык поиска другой — берём их перевод (оригиналы дали бы выдачу на языке образца)
    if foreign:
        by_title = translated
    if focus.strip() and queries:  # с уточнением названия образца уводят в общую тему — оставляем одно
        by_title = by_title[:1]
    room = max(0, limit - len(by_title))
    # язык образца: нейросеть → по названиям его роликов (без нейросети тоже) → язык, который указал автор канала
    lang = lang or title_language(" . ".join(titles)) or own
    return list(dict.fromkeys([*queries[:room], *by_title]))[:limit], topic, lang


_SIMILAR_MULTI = """Ты аналитик YouTube. Дан канал-образец (описание, ключевые слова, названия роликов). Нужно найти
ПОХОЖИЕ каналы на РАЗНЫХ языках: та же тема и подача, та же аудитория.
Для КАЖДОГО языка из списка напиши {n} коротких (2–5 слов) поисковых запроса, которыми зритель такого канала ищет
ролики на YouTube, СТРОГО на этом языке, так, как пишут носители (не дословный перевод; учитывай местные имена и
реалии: звёзды и герои — местные для этой страны, если тема про них), разные по смыслу. Не называй сам канал.
Ответ — только JSON: {"queries": {"en": ["…", "…"], "it": ["…", "…"]}}"""


def multi_queries(channel: dict, videos: list[dict], langs: list[str], llm, cancel,
                  limit: int = ANY_QUERIES, focus: str = "") -> dict[str, list[str]]:
    """Запросы на всех языках из langs одним вопросом нейросети → {язык: [запросы]}."""
    from engine.research.competition import _sample_text

    names = ", ".join(f"{c} ({LANG_NAMES.get(c, c)})" for c in langs)
    raw = cached_ask(_SIMILAR_MULTI.replace("{n}", str(limit)), f"{_sample_text(channel, videos)}\nЯзыки: {names}" + focus_block(focus),
              llm, cancel, "niche_similar")
    qmap = json_dict(raw).get("queries")
    qmap = qmap if isinstance(qmap, dict) else {}
    out = {}
    for code in langs:
        qs = list(dict.fromkeys(str(q).strip() for q in qmap.get(code) or [] if str(q).strip()))[:limit]
        if qs:
            out[code] = qs
    return out


def find_similar(url: str, f: Filters, keys: list[str], llm: tuple[str, str, str] | None, *,
                 auto_language: bool = True, all_languages: bool = False, focus: str = "",
                 cancel: CancelToken | None = None, progress=None) -> dict[str, Any]:
    """Каналы, похожие на образец по ссылке, с теми же критериями, что у поиска по нише.
    focus — уточнение своими словами («звёзды чукотского происхождения»): запросы строятся вокруг него, а каналы
    без этого акцента отсеиваются проверкой темы.
    auto_language — язык аудитории берём у образца (нейросеть выводит его по названиям), иначе — из Filters
    (один язык или несколько: запросы пишутся на каждом, в выдаче — каналы только на выбранных).
    all_languages — «любой язык»: свой язык образца и все остальные из списка поиска; у каждого канала в выдаче
    подписан его язык, языки перемешаны."""
    from engine.rewrite.channels import _Api

    if not keys:
        raise ValueError("нужен ключ YouTube Data API (Настройки → YouTube)")
    api = _Api(keys)
    try:
        if progress:
            progress(0.02, "Читаю канал-образец…")
        channel = resolve_channel(api, url)
        videos = sample_videos(api, channel)
    finally:
        api.close()
    sn, st = channel.get("snippet") or {}, channel.get("statistics") or {}
    if not videos:
        raise SimilarError("У канала нет длинных роликов (от 5 минут) — по чему искать похожие, непонятно")
    if progress:
        progress(0.04, "Определяю тему и язык образца…")
    notes: list[str] = []
    topic = ""
    if all_languages:
        queries, topic, lang = similar_queries(channel, videos, f.language, llm, cancel, limit=ANY_OWN_QUERIES, focus=focus)
        own = lang if lang in LANG_REGION else ""
        by_lang = {own: queries}
        try:
            by_lang.update(multi_queries(channel, videos, [c for c in LANG_REGION if c != own], llm, cancel,
                                        focus=focus))
        except Exception as exc:
            if cancel is not None:
                cancel.check()
            log(f"Ниши: запросы на других языках не получены ({str(exc)[:120]})")
            notes.append("Нейросеть не составила запросы на других языках — искал только на языке образца "
                         "(Настройки → LLM).")
        codes = [c for c in by_lang if c]
        f = replace(f, language=own or (codes[0] if codes else ""), languages=codes, region="")
    elif auto_language:
        queries, topic, lang = similar_queries(channel, videos, f.language, llm, cancel, focus=focus)
        if lang in LANG_REGION:
            f = Filters.of({**asdict(f), "language": lang, "languages": [lang], "region": ""})
        else:  # язык не определился или не из наших — каналы на нём не проверить, ищем без проверки языка
            f = replace(f, language=lang, languages=[], region="")
            notes.append("Язык образца определить не удалось — язык найденных каналов не проверялся."
                         if not lang else f"Язык образца «{lang}» не из списка поиска — язык найденных каналов не проверялся.")
        by_lang = {f.language: queries}
    else:
        langs = f.langs or [f.language]
        by_lang, errors = {}, []
        for code in langs:
            try:
                q, tp, _lang = similar_queries(channel, videos, code, llm, cancel, forced=code,
                                               limit=per_language_limit(len(langs)), focus=focus)
            except SimilarLanguageError as exc:
                errors.append(exc)
                continue
            by_lang[code] = q
            topic = topic or tp
        if not any(by_lang.values()) and errors:
            raise errors[0]
        for code in langs:
            if code not in by_lang:
                notes.append(f"Для языка «{LANG_NAMES.get(code, code)}» запросы составить не удалось (нужна нейросеть) — "
                             "его пропустил.")
        f = replace(f, languages=[c for c in langs if c in by_lang] if len(langs) > 1 else f.languages)
    if not any(by_lang.values()):
        raise SimilarError("Не удалось составить запросы по каналу — нужен ключ нейросети (Настройки → LLM)")
    title = sn.get("title") or channel["id"]
    source = {"id": channel["id"], "title": title, "url": f"https://www.youtube.com/channel/{channel['id']}",
              "subs": 0 if st.get("hiddenSubscriberCount") else _int(st.get("subscriberCount")), "topic": topic,
              "language": f.language, "languages": f.langs, **({"all_languages": True} if all_languages else {}),
              **({"focus": focus} if focus else {})}
    log(f"Ниши: образец «{title}» — {topic or 'тема не определена'}, язык {', '.join(f.langs) or '—'}")
    best = [v["title"] for v in sorted(videos, key=lambda v: -v["views"])[:6] if v["title"]]
    about = f"канал «{title}»: {topic or 'тема не определена'}. Его ролики: " + "; ".join(best)
    if focus:
        log(f"Ниши: уточнение — {focus}")
        about += f". ОБЯЗАТЕЛЬНОЕ УТОЧНЕНИЕ: {focus}"
    return _search_and_rank(f"Похожие на «{title}»" + (f" · {focus[:60]}" if focus else ""), [], by_lang, f, keys, exclude=frozenset({channel["id"]}),
                            extra={"similar": source, **({"notes": notes} if notes else {})}, topic=about, llm=llm,
                            spread=all_languages, cancel=cancel, progress=progress)


# ---------- история ----------


def save(result: dict) -> None:
    with LOCK:
        runs = read_json(RESULTS_FILE, [])
        runs = [result, *(runs if isinstance(runs, list) else [])][:20]
        write_json(RESULTS_FILE, runs)


def run_id(run: dict) -> str:
    """У старых поисков id не было — берём время запуска."""
    return str(run.get("id") or f"{float(run.get('at') or 0):.6f}")


def runs() -> list[dict]:
    data = read_json(RESULTS_FILE, [])
    return [{**r, "id": run_id(r)} for r in data if isinstance(r, dict)] if isinstance(data, list) else []


# ---------- избранное ----------


def favorites() -> list[dict]:
    """Избранные каналы: новые сверху. Хранятся отдельно от истории поисков (она обрезается до 20) — не пропадают."""
    data = read_json(FAVORITES_FILE, [])
    items = [f for f in data if isinstance(f, dict) and f.get("id")] if isinstance(data, list) else []
    return sorted(items, key=lambda f: -float(f.get("saved_at") or 0))


def add_favorite(run: str, channel_id: str) -> bool:
    """Канал из выдачи поиска → в избранное (снимок его цифр на момент сохранения). Уже там — обновляем цифры."""
    with LOCK:
        hit = next((r for r in runs() if r["id"] == run), None)
        ch = next((c for c in (hit or {}).get("channels") or [] if c.get("id") == channel_id), None)
        if hit is None or ch is None:
            return False
        label = (hit.get("similar") or {}).get("title") and f"похожие на «{hit['similar']['title']}»" + (
            f" · {hit['similar']['focus'][:60]}" if hit["similar"].get("focus") else "") \
            or hit.get("niche") or (hit.get("subniches") or [""])[0]
        lang = (hit.get("similar") or {}).get("language") or (hit.get("filters") or {}).get("language") or ""
        items = favorites()
        old = next((f for f in items if f["id"] == channel_id), None)
        rec = {**ch, "saved_at": (old or {}).get("saved_at") or time.time(), "found_in": (old or {}).get("found_in") or label,
               "language": (old or {}).get("language") or lang, "found_at": hit.get("at") or 0}
        write_json(FAVORITES_FILE, [rec, *[f for f in items if f["id"] != channel_id]])
    return True


def remove_favorite(channel_id: str) -> bool:
    with LOCK:
        items = favorites()
        left = [f for f in items if f["id"] != channel_id]
        if len(left) == len(items):
            return False
        write_json(FAVORITES_FILE, left)
    return True


def remove(run: str, channel: str = "") -> bool:
    """Убрать из истории поиск целиком или один канал из его выдачи (только из журнала программы)."""
    with LOCK:
        data = read_json(RESULTS_FILE, [])
        data = [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []
        hit = next((r for r in data if run_id(r) == run), None)
        if hit is None:
            return False
        if channel:
            before = len(hit.get("channels") or [])
            hit["channels"] = [c for c in hit.get("channels") or [] if c.get("id") != channel]
            if len(hit["channels"]) == before:
                return False
        else:
            data.remove(hit)
        write_json(RESULTS_FILE, data)
    return True
