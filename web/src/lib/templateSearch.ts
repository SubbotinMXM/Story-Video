/** Поиск шаблона по каналу — чистая логика (без React), чтобы её можно было проверить тестом. */

/** Читаемое имя канала из ссылки: «…/@Имя/videos» → «@Имя»; без «@» — последняя значащая часть адреса. */
export const handleOf = (url: string) => {
  let raw = url;
  try {
    raw = decodeURIComponent(url);
  } catch {
    /* оставляем как есть */
  }
  const parts = raw.split(/[?#]/)[0].replace(/\/+$/, "").split("/");
  return parts.find((p) => p.startsWith("@")) ?? parts.filter((p) => !/^(videos|shorts|streams|featured|live|playlists)$/i.test(p)).pop() ?? url;
};

/** Регистр, «ё/е» и лишние пробелы не важны; «й» из двух символов (так имена приходят с Mac) равна обычной. */
const norm = (s: string) => s.normalize("NFC").toLowerCase().replace(/ё/g, "е").replace(/\s+/g, " ").trim();

export type Searchable = { name: string; channels: string[]; competitors: string[] };
export type Found = { channels: string[]; competitors: string[] };

/** Подходит ли шаблон под запрос: название шаблона, каналы выкладки, каналы-конкуренты. Слова — в любом порядке.
 *  null — не подходит; иначе — какие каналы совпали (чтобы показать их на карточке). */
export function findInTemplate(query: string, t: Searchable): Found | null {
  const q = norm(/youtube\.com\//i.test(query) ? handleOf(query.trim()) : query);
  if (!q) return { channels: [], competitors: [] };
  const words = q.split(" ");
  const hit = (s: string) => {
    const text = norm(s);
    return words.every((w) => text.includes(w));
  };
  const found = { channels: t.channels.filter(hit), competitors: t.competitors.filter(hit) };
  return hit(t.name) || found.channels.length || found.competitors.length ? found : null;
}
