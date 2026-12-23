import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { ExternalLink, Flame, Link2, Search, Star, Tags, Trash2, X } from "lucide-react";
import { useJobs, useToasts } from "../lib/store";
import { Badge, Button, Card, Disclosure, Field, NumberInput, PageHeader, TextInput } from "../components/ui";
import { LANGS as APP_LANGS } from "../lib/langs";

type Niche = { name: string; why: string; keywords: string[] };
type Channel = {
  id: string; title: string; url: string; subs: number; videos: number; age_days: number;
  best_title: string; best_url: string; best_views: number; ratio: number; recent_median: number;
  recent_count: number; country?: string; hit_share?: number; hit_count?: number; top_views?: number; hot_views?: number; hot_days?: number; per_week: number; avg_minutes: number; anomaly: boolean;
  newest_median?: number; last_days?: number; trend?: number; wave?: boolean; newcomer?: boolean; active_days?: number; complete?: boolean; lang?: string; soft?: boolean;
};
type Favorite = Channel & { saved_at: number; found_in?: string; language?: string; found_at?: number };
type Run = {
  id: string; niche: string; keywords?: string[]; subniches?: string[]; queries: string[]; at: number;
  filters?: { max_subs?: number; language?: string; languages?: string[] };
  notes?: string[];
  similar?: { id: string; title: string; url: string; subs: number; topic: string; language: string; languages?: string[]; all_languages?: boolean; focus?: string };
  stats: { videos: number; channels: number; checked?: number; passed: number; dropped?: Record<string, number>; quota?: number; cached_searches?: number };
  channels: Channel[];
};


const DROP_LABELS: Record<string, string> = {
  short: "короткие ролики (Shorts)",
  hidden: "скрыто число подписчиков",
  small_views: "мало просмотров у найденного ролика",
  big: "больше подписчиков, чем потолок",
  skew: "просмотры ниже числа подписчиков",
  wrong_lang: "язык названий не тот, что выбран",
  off_topic: "другая ниша (по оценке нейросети)",
  stale: "когда-то залетало, а свежие ролики не идут",
  inactive: "давно не выкладывает (последний ролик старше 45 дней)",
  unstable: "ни стабильных 30 тыс.+ на последних 10 роликах, ни залётов",
  low_ratio: "просмотры меньше чем ×3 к подписчикам, залётов нет",
  few_long: "мало длинных роликов",
  not_checked: "не дошла очередь разбора",
};

// языки поиска — те же, на которых программа делает ролики и переводы
const LANGS = APP_LANGS.map((l) => ({ value: l.code, label: l.name }));
const AUTO_LANG = { value: "auto", label: "Как у канала" };
const ANY_LANG = { value: "any", label: "Любой язык" };
const MODES = ["auto", "any"]; // «Как у канала» и «Любой язык» — режимы, а не языки: выбираются по одному
const LANG_KEY = "niches-lang";
const SIM_LANG_KEY = "niches-similar-lang";

/** Выбранные языки из памяти: раньше хранился один язык строкой, теперь список (JSON). Лишнего не пропускаем. */
function savedLangs(key: string, fallback: string[], allowed: string[]): string[] {
  try {
    const raw = localStorage.getItem(key) || "";
    const list: unknown = raw.startsWith("[") ? JSON.parse(raw) : raw ? [raw] : [];
    const ok = Array.isArray(list) ? list.filter((v): v is string => typeof v === "string" && allowed.includes(v)) : [];
    return ok.length ? ok : fallback;
  } catch {
    return fallback;
  }
}

/** Языки поиска: можно отметить несколько — в выдаче только каналы на них. «Как у канала» (exclusive) — один, без остальных. */
function LangChips({ value, onChange, options, exclusive }: { value: string[]; onChange: (v: string[]) => void; options: { value: string; label: string }[]; exclusive?: string[] }) {
  const toggle = (code: string) => {
    if (exclusive?.includes(code)) return onChange([code]);
    const base = value.filter((v) => !exclusive?.includes(v));
    const next = base.includes(code) ? base.filter((v) => v !== code) : [...base, code];
    if (next.length) onChange(next); // хотя бы один язык всегда выбран
  };
  return (
    <div className="chips" role="group" aria-label="Язык поиска">
      {options.map((o) => {
        const on = value.includes(o.value);
        return (
          <button key={o.value} type="button" role="checkbox" aria-checked={on} className={`chip ${on ? "active" : ""}`} onClick={() => toggle(o.value)}>
            {o.label}
          </button>
        );
      })}
    </div>
  );
}

const joinLangs = (codes: string[]) => codes.map((c) => LANGS.find((l) => l.value === c)?.label ?? c).join(", ");
const URL_KEY = "niches-similar-url";
const FOCUS_KEY = "niches-similar-focus";
const MODE_KEY = "niches-mode";
const VIEW_KEY = "niches-view";

const MAX_SUBS_KEY = "niches-max-subs";
const MAX_SUBS_DEFAULT = 10000;

function savedMaxSubs(): number {
  try {
    const v = Number(localStorage.getItem(MAX_SUBS_KEY));
    return Number.isFinite(v) && v > 0 ? v : MAX_SUBS_DEFAULT;
  } catch {
    return MAX_SUBS_DEFAULT;
  }
}

const num = (n: number) => (n >= 1e6 ? `${(n / 1e6).toFixed(1)} млн` : n >= 1e4 ? `${Math.round(n / 1e3)} тыс.` : n.toLocaleString("ru-RU"));
const when = (ts: number) => new Date(ts * 1000).toLocaleString("ru-RU", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" });

async function call<T>(method: string, url: string, body?: unknown): Promise<T> {
  const r = await fetch(url, { method, headers: { "Content-Type": "application/json" }, body: body ? JSON.stringify(body) : undefined });
  const data = await r.json();
  if (!r.ok) throw new Error(data.detail || r.statusText);
  return data as T;
}

/** « · Испанский» для поисков не на русском — в истории видно, на каком языке искали. */
function langTag(r: Run): string {
  const codes = r.similar?.languages?.length ? r.similar.languages : r.filters?.languages?.length ? r.filters.languages : [r.similar?.language || r.filters?.language || "ru"];
  if (r.similar?.all_languages) return " · любой язык";
  return codes.length === 1 && codes[0] === "ru" ? "" : ` · ${joinLangs(codes)}`;
}

function dropped(r: Run): string[] {
  return Object.entries(r.stats.dropped ?? {})
    .filter(([k, n]) => n > 0 && DROP_LABELS[k])
    .sort((a, b) => b[1] - a[1])
    .map(([k, n]) => `${DROP_LABELS[k]} — ${n}`);
}


/** Карточка канала с цифрами; кнопки справа — снаружи (в поиске звёздочка и «убрать», в избранном — «удалить»). */
function ChannelCard({ c, actions, note }: { c: Channel; actions: ReactNode; note?: ReactNode }) {
  return (
    <div className="niche-item">
      <div className="niche-head">
        <a className="an-name" href={c.url} target="_blank" rel="noreferrer">
          {c.title} <ExternalLink size={13} />
        </a>
        <span className="row gap-sm">
          {!!c.hot_views && (
            <span title="Ролик канала, где больше всего просмотров с учётом свежести">
              <Badge tone="ok">сильнейший: {num(c.hot_views)} за {c.hot_days || 1} дн.</Badge>
            </span>
          )}
          {c.lang && (
            <span title="Язык названий роликов канала">
              <Badge tone="accent">{LANGS.find((l) => l.value === c.lang)?.label ?? c.lang}</Badge>
            </span>
          )}
          {c.wave && (
            <span title="Канал активно ведётся последние месяцы, и его свежие ролики идут прямо сейчас — такие в списке первыми, сколько бы роликов ни было на канале">
              <Badge tone="ok">в волне</Badge>
            </span>
          )}
          {!!c.trend && c.trend >= 1.3 && (
            <span title="Медиана 5 свежих роликов выше, чем у 5 предыдущих: канал набирает обороты">
              <Badge tone="ok">растёт ×{c.trend}</Badge>
            </span>
          )}
          {c.newcomer && (
            <span title="Начал выкладывать недавно (дата создания канала не важна) — небольшой плюс в рейтинге">
              <Badge tone="ok">новичок</Badge>
            </span>
          )}
          {c.soft && (
            <span title="Канал похож по теме и языку и выкладывает сейчас, но просмотры ниже основных критериев — добавлен, чтобы список был полнее">
              <Badge tone="warn">рост слабее</Badge>
            </span>
          )}
          {c.anomaly && !c.soft && <Badge tone="warn"><Flame size={12} /> аномалия</Badge>}
          {actions}
        </span>
      </div>
      {note}
      <div className="niche-metrics">
        <span><b>{num(c.subs)}</b> подп.</span>
        <span>медиана <b>{num(c.recent_median)}</b></span>
        <span><b>×{c.ratio}</b> просм./подп.</span>
        {c.hit_count != null ? (
          <span title="Среди последних 10 длинных роликов (не старше полугода): от 50 тыс. просмотров и в 10+ раз больше подписчиков">
            залётов <b>{c.hit_count}</b>{c.top_views ? <>, лучший <b>{num(c.top_views)}</b></> : null}
          </span>
        ) : (
          c.hit_share != null && <span><b>{Math.round(c.hit_share * 100)}%</b> роликов 100 тыс.+</span>
        )}
        {c.newest_median != null && c.newest_median > 0 && (
          <span title="Медиана просмотров 5 самых свежих длинных роликов — растёт ли канал прямо сейчас">
            свежие 5: <b>{num(c.newest_median)}</b>
          </span>
        )}
        {c.last_days != null && c.newest_median != null && c.newest_median > 0 && (
          <span title="Сколько дней назад вышел последний длинный ролик">
            последний ролик <b>{c.last_days}</b> дн. назад
          </span>
        )}
        {c.complete && !!c.active_days && (
          <span title="Сколько дней канал выкладывает ролики без больших пауз (по его загрузкам, а не по дате создания канала)">
            выкладывает <b>{c.active_days}</b> дн.
          </span>
        )}
        {c.country && <span>страна <b>{c.country}</b></span>}
        <span><b>{c.videos}</b> роликов</span>
        <span><b>{c.per_week}</b> в неделю</span>
        <span><b>{c.avg_minutes}</b> мин</span>
      </div>
      {c.best_url && (
        <a className="small niche-best" href={c.best_url} target="_blank" rel="noreferrer">
          Лучший ролик: {c.best_title} — {num(c.best_views)} просм.
        </a>
      )}
    </div>
  );
}

/** Поиск ниш: ниша из списка или свои ключевые слова → каналы-ориентиры (небольшие, много просмотров: стабильно или залётами). */
export function NichesPage({ active }: { active: boolean }) {
  const { enqueue, jobs } = useJobs();
  const { push } = useToasts();
  const [languages, setLangState] = useState<string[]>(() => savedLangs(LANG_KEY, ["ru"], LANGS.map((l) => l.value)));
  const setLanguage = (v: string[]) => {
    setLangState(v);
    try {
      localStorage.setItem(LANG_KEY, JSON.stringify(v));
    } catch {
      /* без запоминания */
    }
  };
  // «Похожие на канал»: вместо ключевых слов — ссылка на канал-образец
  const [mode, setModeState] = useState<"niche" | "similar">(() => {
    try {
      return localStorage.getItem(MODE_KEY) === "similar" ? "similar" : "niche";
    } catch {
      return "niche";
    }
  });
  const setMode = (m: "niche" | "similar") => {
    setModeState(m);
    try {
      localStorage.setItem(MODE_KEY, m);
    } catch {
      /* без запоминания */
    }
  };
  const [simUrl, setSimUrlState] = useState(() => {
    try {
      return localStorage.getItem(URL_KEY) || "";
    } catch {
      return "";
    }
  });
  // уточнение своими словами («звёзды чукотского происхождения») — необязательно
  const [simFocus, setSimFocusState] = useState(() => {
    try {
      return localStorage.getItem(FOCUS_KEY) || "";
    } catch {
      return "";
    }
  });
  const setSimFocus = (v: string) => {
    setSimFocusState(v);
    try {
      localStorage.setItem(FOCUS_KEY, v);
    } catch {
      /* без запоминания */
    }
  };
  const setSimUrl = (v: string) => {
    setSimUrlState(v);
    try {
      localStorage.setItem(URL_KEY, v);
    } catch {
      /* без запоминания */
    }
  };
  const [simLangs, setSimLangState] = useState<string[]>(() => savedLangs(SIM_LANG_KEY, ["auto"], [...MODES, ...LANGS.map((l) => l.value)]));
  const simAuto = simLangs.includes("auto");
  const simAny = simLangs.includes("any");
  const setSimLang = (v: string[]) => {
    setSimLangState(v);
    try {
      localStorage.setItem(SIM_LANG_KEY, JSON.stringify(v));
    } catch {
      /* без запоминания */
    }
  };
  const [maxSubs, setMaxSubsState] = useState(savedMaxSubs);
  const setMaxSubs = (v: number) => {
    setMaxSubsState(v);
    try {
      localStorage.setItem(MAX_SUBS_KEY, String(v));
    } catch {
      /* без запоминания */
    }
  };
  const [evergreen, setEvergreen] = useState<Niche[]>([]);
  const [picked, setPicked] = useState("");
  const [keywords, setKeywords] = useState<string[]>([]);
  const [draft, setDraft] = useState("");
  const [runs, setRuns] = useState<Run[]>([]);
  const [shown, setShown] = useState("");
  const [busy, setBusy] = useState(false);
  // вкладки страницы: «Поиск» и «Избранное» (каналы, которые я отметил: лежат, пока сам не удалю)
  const [view, setViewState] = useState<"search" | "favs">(() => {
    try {
      return localStorage.getItem(VIEW_KEY) === "favs" ? "favs" : "search";
    } catch {
      return "search";
    }
  });
  const setView = (v: "search" | "favs") => {
    setViewState(v);
    try {
      localStorage.setItem(VIEW_KEY, v);
    } catch {
      /* без запоминания */
    }
  };
  const [favs, setFavs] = useState<Favorite[]>([]);
  const favIds = useMemo(() => new Set(favs.map((f) => f.id)), [favs]);
  const loadFavs = () =>
    void call<{ favorites: Favorite[] }>("GET", "/api/niches/favorites").then((r) => setFavs(r.favorites)).catch(() => undefined);

  const loadRuns = () =>
    void call<{ runs: Run[]; evergreen: Niche[] }>("GET", "/api/niches/runs")
      .then((r) => {
        setRuns(r.runs);
        setEvergreen(r.evergreen ?? []);
      })
      .catch(() => undefined);
  useEffect(() => {
    if (active) {
      loadRuns();
      loadFavs();
    }
  }, [active]);
  // поиск закончился — показать свежий результат
  const doneKey = jobs.filter((j) => j.kind === "niches" && j.status === "done").map((j) => j.id).join(",");
  const first = useRef(true);
  useEffect(() => {
    if (first.current) {
      first.current = false;
      return;
    }
    loadRuns();
    setShown("");
  }, [doneKey]);
  const searching = jobs.some((j) => j.kind === "niches" && (j.status === "running" || j.status === "queued"));

  const pick = (n: Niche) => {
    if (picked === n.name) {
      setPicked("");
      setKeywords([]);
      return;
    }
    setPicked(n.name);
    setKeywords([n.name, ...n.keywords]);
  };
  const addDraft = () => {
    const words = draft.split(/[,\n;]/).map((s) => s.trim()).filter(Boolean);
    if (!words.length) return;
    setKeywords((cur) => [...cur, ...words.filter((w) => !cur.includes(w))]);
    setDraft("");
  };
  const removeWord = (w: string) => {
    setKeywords((cur) => cur.filter((x) => x !== w));
  };

  const all = useMemo(() => {
    const extra = draft.split(/[,\n;]/).map((s) => s.trim()).filter(Boolean);
    return [...keywords, ...extra.filter((w) => !keywords.includes(w))];
  }, [keywords, draft]);

  const simOk = /youtu(\.be|be\.com)|^@|^UC[\w-]{22}$/.test(simUrl.trim());
  const run = async () => {
    setBusy(true);
    await enqueue([
      mode === "similar"
        ? {
            kind: "niches",
            params: {
              similar_url: simUrl.trim(),
              ...(simFocus.trim() ? { focus: simFocus.trim() } : {}),
              filters: simAuto || simAny ? { language: simAuto ? "auto" : "any", max_subs: maxSubs } : { language: simLangs[0], languages: simLangs, max_subs: maxSubs },
            },
          }
        : { kind: "niches", params: { niche: picked, keywords: all, filters: { language: languages[0], languages, max_subs: maxSubs } } },
    ]);
    setDraft("");
    setBusy(false);
  };

  const res = runs.find((r) => r.id === shown) ?? runs[0];

  const removeRun = async (r: Run) => {
    try {
      setRuns((await call<{ runs: Run[] }>("DELETE", `/api/niches/runs/${encodeURIComponent(r.id)}`)).runs);
      setShown("");
    } catch (e) {
      push({ kind: "error", title: "Не удалилось", text: (e as Error).message });
    }
  };
  const addFavorite = async (r: Run, c: Channel) => {
    if (favIds.has(c.id)) {
      setView("favs");
      return;
    }
    try {
      setFavs((await call<{ favorites: Favorite[] }>("POST", "/api/niches/favorites", { run_id: r.id, channel_id: c.id })).favorites);
      push({ kind: "ok", title: "Канал в избранном", text: `«${c.title}» — вкладка «Избранное». Лежит там, пока сам не удалишь.` });
    } catch (e) {
      push({ kind: "error", title: "Не добавилось", text: (e as Error).message });
    }
  };
  const removeFavorite = async (f: Favorite) => {
    if (!window.confirm(`Убрать «${f.title}» из избранного?`)) return;
    try {
      setFavs((await call<{ favorites: Favorite[] }>("DELETE", `/api/niches/favorites/${encodeURIComponent(f.id)}`)).favorites);
    } catch (e) {
      push({ kind: "error", title: "Не удалилось", text: (e as Error).message });
    }
  };
  const removeChannel = async (r: Run, c: Channel) => {
    try {
      setRuns((await call<{ runs: Run[] }>("DELETE", `/api/niches/runs/${encodeURIComponent(r.id)}/channels/${encodeURIComponent(c.id)}`)).runs);
    } catch (e) {
      push({ kind: "error", title: "Не удалилось", text: (e as Error).message });
    }
  };

  return (
    <div className="page">
      <PageHeader
        title="Поиск ниш"
        subtitle="Каналы-ориентиры: небольшие каналы, ролики которых набирают десятки и сотни тысяч просмотров — в разы больше, чем у канала подписчиков. До 20 каналов — формат оцениваешь сам. Ищи по нише или по ссылке на канал, на который хочешь быть похожим."
      />
      <div className="tabs niche-views" role="tablist">
        <button type="button" role="tab" aria-selected={view === "search"} className={view === "search" ? "active" : ""} onClick={() => setView("search")}>
          <Search size={15} /> Поиск
        </button>
        <button type="button" role="tab" aria-selected={view === "favs"} className={view === "favs" ? "active" : ""} onClick={() => setView("favs")}>
          <Star size={15} /> Избранное{favs.length ? ` (${favs.length})` : ""}
        </button>
      </div>
      {view === "favs" && (
        <Card
          title="Избранные каналы"
          description="Каналы, которые ты отметил звёздочкой в результатах поиска. Лежат здесь, пока сам не удалишь — не пропадают, даже когда поиск уходит из истории. Цифры — на момент сохранения."
        >
          {favs.length === 0 ? (
            <div className="muted small">
              Пока пусто. В результатах поиска нажми на звёздочку у канала, к которому стоит вернуться, — он появится здесь.
            </div>
          ) : (
            <div className="niche-list">
              {favs.map((f) => (
                <ChannelCard
                  key={f.id}
                  c={f}
                  note={
                    <div className="muted small">
                      В избранном с {when(f.saved_at)}
                      {f.found_in ? ` · найден: ${f.found_in}` : ""}
                      {f.language && f.language !== "ru" ? ` · ${LANGS.find((l) => l.value === f.language)?.label ?? f.language}` : ""}
                    </div>
                  }
                  actions={
                    <button type="button" className="icon-btn" title="Удалить из избранного" onClick={() => void removeFavorite(f)}>
                      <Trash2 size={15} />
                    </button>
                  }
                />
              ))}
            </div>
          )}
        </Card>
      )}
      <div className="niche-layout" hidden={view !== "search"}>
        <div className="stack">
          <Card
            title="1. Что ищем"
            description={
              mode === "similar"
                ? "Вставь ссылку на канал-образец — программа прочитает его темы и найдёт такие же небольшие каналы с большими просмотрами."
                : "Выбери нишу из списка — её ключевые слова подставятся сами. Или впиши свои: по ним ищутся ролики, а по роликам — каналы."
            }
          >
            <div className="stack">
              <div className="tabs" role="tablist">
                <button type="button" role="tab" aria-selected={mode === "niche"} className={mode === "niche" ? "active" : ""} onClick={() => setMode("niche")}>
                  <Tags size={15} /> По нише
                </button>
                <button type="button" role="tab" aria-selected={mode === "similar"} className={mode === "similar" ? "active" : ""} onClick={() => setMode("similar")}>
                  <Link2 size={15} /> Похожие на канал
                </button>
              </div>
              <Field
                label="Язык поиска"
                hint={
                  mode === "similar"
                    ? simAuto
                      ? "Определю по названиям роликов образца. Или выбери язык сам (можно несколько) — в выдаче будут только каналы на них."
                      : simAny
                        ? "Ищу похожие каналы на всех языках сразу; у каждого в списке подписан язык. Тратит много квоты YouTube — до ~8 тыс. единиц за поиск (суточный лимит одного ключа — 10 тыс.), повтор в тот же день берётся из кэша бесплатно."
                        : "В выдаче только каналы на выбранных языках, даже если образец на другом. Можно отметить несколько."
                    : languages.length === 1 && languages[0] === "ru"
                      ? "В выдаче только каналы на этом языке. Можно отметить несколько."
                      : "В выдаче только каналы на выбранных языках. Слова можно писать по-русски — нейросеть переведёт их в запросы."
                }
              >
                {mode === "similar" ? (
                  <LangChips value={simLangs} onChange={setSimLang} options={[AUTO_LANG, ANY_LANG, ...LANGS]} exclusive={MODES} />
                ) : (
                  <LangChips value={languages} onChange={setLanguage} options={LANGS} />
                )}
              </Field>
              {mode === "similar" && (
                <div className="niche-words-row">
                  <Field label="Ссылка на канал или на любой его ролик" hint="youtube.com/@имя, youtube.com/channel/UC… или ссылка на ролик этого канала">
                    <TextInput value={simUrl} onChange={setSimUrl} placeholder="https://www.youtube.com/@имя" />
                  </Field>
                  <div className="niche-side">
                    <Field label="Подписчиков до" hint={`с запасом: до ${Math.round(maxSubs * 1.15).toLocaleString("ru-RU")}`}>
                      <NumberInput value={maxSubs} min={100} max={10000000} step={1000} onChange={setMaxSubs} width={180} />
                    </Field>
                  </div>
                </div>
              )}
              {mode === "similar" && (
                <Field
                  label="Уточнение (необязательно)"
                  hint="Своими словами, какой именно контент ищем. Каналы без этого акцента в выдачу не попадут"
                >
                  <TextInput value={simFocus} onChange={setSimFocus} placeholder="например: звёзды чукотского происхождения" />
                </Field>
              )}
              {mode === "niche" && <>
              <div className="niche-words-row">
                <Field label="Ключевые слова" hint="Enter или запятая — добавить; мало слов — нейросеть добавит похожие">
                  <div className="niche-words">
                    {keywords.map((w) => (
                      <span key={w} className="chip active niche-word">
                        {w}
                        <button type="button" className="niche-word-x" title="Убрать" onClick={() => removeWord(w)}>
                          <X size={12} />
                        </button>
                      </span>
                    ))}
                    <input
                      className="niche-words-input"
                      value={draft}
                      placeholder={keywords.length ? "ещё слово…" : "например: судьба актрисы"}
                      onChange={(e) => setDraft(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === "Enter" || e.key === ",") {
                          e.preventDefault();
                          addDraft();
                        } else if (e.key === "Backspace" && !draft && keywords.length) {
                          removeWord(keywords[keywords.length - 1]);
                        }
                      }}
                      onBlur={addDraft}
                    />
                  </div>
                </Field>
                <div className="niche-side">
                  <Field label="Подписчиков до" hint={`с запасом: до ${Math.round(maxSubs * 1.15).toLocaleString("ru-RU")}`}>
                    <NumberInput value={maxSubs} min={100} max={10000000} step={1000} onChange={setMaxSubs} width={180} />
                  </Field>
                </div>
              </div>
              <Field label={`Вечнозелёные ниши (${evergreen.length})`}>
                <div className="niche-grid" role="radiogroup">
                  {evergreen.map((n) => (
                    <button
                      key={n.name}
                      type="button"
                      role="radio"
                      aria-checked={picked === n.name}
                      className={`provider ${picked === n.name ? "active" : ""}`}
                      onClick={() => pick(n)}
                    >
                      <span className="radio" />
                      <span className="provider-text">
                        <span className="provider-name">{n.name}</span>
                        <span className="muted small">{n.why}</span>
                      </span>
                    </button>
                  ))}
                </div>
              </Field>
              </>}
            </div>
          </Card>

          <div className="niche-run">
            <span className="muted small action-plan">
              {mode === "similar"
                ? simOk
                  ? "Ищем каналы, похожие на образец, по тем же критериям"
                  : simUrl.trim()
                    ? "Не похоже на ссылку YouTube — нужен канал или ролик"
                    : "Вставь ссылку на канал-образец"
                : all.length
                  ? `Ищем: ${picked || all[0]} · ключевых слов: ${all.length}`
                  : "Выбери нишу или впиши ключевые слова"}
            </span>
            <Button
              variant="primary"
              icon={<Search size={16} />}
              disabled={mode === "similar" ? !simOk : !all.length}
              loading={busy || searching}
              onClick={() => void run()}
            >
              {searching ? "Ищу…" : mode === "similar" ? "Найти похожие" : "Найти каналы"}
            </Button>
          </div>
          <Disclosure id="niche-rules" summary="Какие каналы подходят">
            <ul className="muted small niche-rules">
              <li>Небольшой канал: подписчиков не больше потолка (по умолчанию 10 тыс.; на 15% выше — ещё берём, вдвое — уже нет).</li>
              <li>Язык: в выдаче только каналы на выбранных языках (можно отметить несколько) — язык проверяется по названиям роликов, последнее слово за нейросетью.</li>
              <li>Растёт прямо сейчас — по последним роликам, а не по давнему залёту: медиана последних 10 длинных роликов от 30 тыс. и минимум в 3 раза больше подписчиков, или минимум 2 залёта (от 50 тыс. и в 10+ раз больше подписчиков) среди последних 10 и не старше полугода.</li>
              <li>И канал «жив»: среди 5 самых свежих роликов есть залёт или их медиана от 10 тыс. и вдвое больше подписчиков, а последний ролик вышел не позже 45 дней назад. Если миллион был 20 роликов назад, а сейчас по тысяче, или канал бросили — не подходит. Кто набирает обороты (свежие ролики лучше прежних) — выше.</li>
              <li>Порядок: сначала каналы «в волне» — ведутся активно последние месяцы (3+ длинных ролика за 90 дней) и свежие ролики идут прямо сейчас. Число роликов и дата создания канала не важны: 50 роликов, из которых последние 20 залетают, — тоже в волне. Потом остальные подходящие. Внутри — у кого ролики набрали больше и ближе к сегодня, ускорение, просмотры на подписчика.</li>
              <li>Тема: нейросеть смотрит названия роликов и убирает каналы из другой ниши — остаются те же темы (другой формат и соседние подниши допустимы).</li>
              <li>Если каналов меньше 20, программа ищет ещё по другим запросам той же темы, а потом дополняет конец списка похожими каналами с пометкой «рост слабее»: просмотры у них скромнее (медиана от 2 тыс.), но язык, тема, потолок подписчиков и свежесть роликов проверены так же.</li>
              <li>Только длинные ролики (от 5 минут), Shorts не считаются. Сложность формата не учитывается.</li>
            </ul>
          </Disclosure>
        </div>

        <Card
          title="2. Каналы"
          className="niche-results"
          actions={
            res ? (
              <span className="row gap-sm">
                {runs.length > 1 && (
                  <select className="input niche-run-pick" value={res.id} onChange={(e) => setShown(e.target.value)}>
                    {runs.map((r) => (
                      <option key={r.id} value={r.id}>
                        {r.niche || r.subniches?.[0]}{langTag(r)} · {when(r.at)}
                      </option>
                    ))}
                  </select>
                )}
                <button type="button" className="icon-btn" title="Убрать этот поиск из истории" onClick={() => void removeRun(res)}>
                  <Trash2 size={16} />
                </button>
              </span>
            ) : undefined
          }
          description={
            res
              ? `«${res.niche || res.subniches?.[0]}»${langTag(res)}: роликов ${res.stats.videos}, каналов ${res.stats.channels}${res.stats.checked != null ? `, разобрано ${res.stats.checked}` : ""}, подошли ${res.stats.passed}${res.stats.quota != null ? ` · квота YouTube: ${res.stats.quota.toLocaleString("ru-RU")} ед.${res.stats.cached_searches ? ` (ещё ${res.stats.cached_searches} поисков из кэша)` : ""}` : ""}`
              : "Здесь появятся найденные каналы."
          }
        >
          {res && res.channels.length === 0 && (
            <div className="muted small">
              {res.stats.videos === 0
                ? "YouTube ничего не нашёл по этим словам — возьми слова короче и шире."
                : res.stats.passed
                  ? "Все каналы этого поиска убраны из списка."
                  : "Подходящих каналов не нашлось — попробуй другие ключевые слова или соседнюю нишу."}
            </div>
          )}
          {res?.similar && (
            <div className="notice small">
              Образец:{" "}
              <a href={res.similar.url} target="_blank" rel="noreferrer">
                {res.similar.title}
              </a>
              {res.similar.subs ? ` · ${num(res.similar.subs)} подп.` : ""}
              {res.similar.topic ? ` · тема: ${res.similar.topic}` : ""}
              {res.similar.focus ? ` · уточнение: ${res.similar.focus}` : ""}
              {res.similar.all_languages
                ? " · язык поиска: любой (у каждого канала подписан его язык)"
                : res.similar.language
                  ? ` · язык поиска: ${joinLangs(res.similar.languages?.length ? res.similar.languages : [res.similar.language])}`
                  : ""}
            </div>
          )}
          {res?.notes?.map((n, i) => (
            <div key={i} className="notice warn small">
              {n}
            </div>
          ))}
          {res && dropped(res).length > 0 && <div className="muted small">Отсеяно: {dropped(res).join(" · ")}</div>}
          <div className="niche-list">
            {res?.channels.map((c) => (
              <ChannelCard
                key={c.id}
                c={c}
                actions={
                  <>
                    <button
                      type="button"
                      className={`icon-btn fav-btn ${favIds.has(c.id) ? "on" : ""}`}
                      title={favIds.has(c.id) ? "В избранном — открой вкладку «Избранное»" : "В избранное: канал останется там, пока сам не удалишь"}
                      onClick={() => void addFavorite(res, c)}
                    >
                      <Star size={15} fill={favIds.has(c.id) ? "currentColor" : "none"} />
                    </button>
                    <button type="button" className="icon-btn" title="Убрать канал из списка" onClick={() => void removeChannel(res, c)}>
                      <X size={15} />
                    </button>
                  </>
                }
              />
            ))}
          </div>
          {res && res.queries.length > 0 && (
            <Disclosure id="niche-queries" summary={`Запросы (${res.queries.length})`}>
              <div className="muted small">{res.queries.join(" · ")}</div>
            </Disclosure>
          )}
        </Card>
      </div>
    </div>
  );
}
