/** Что можно вставить в поля «Исходник» (те же правила — engine/rewrite/inputs.py): поля не путаются —
 *  текст не принимается как ссылки, ссылки — как текст, ролик — как канал. */
export type TokenKind = "video" | "channel" | "playlist" | "other";

const URL_RE = /^(?:https?:\/\/)?(?:www\.|m\.|music\.)?(youtube\.com|youtu\.be)(\/[^?#]*)?(\?[^#]*)?/i;
const ID_RE = /^[\w-]{11}$/;

export const tokens = (text: string): string[] => text.split(/[\s,]+/).filter(Boolean);

export function classify(token: string): TokenKind {
  const t = token.trim();
  if (/^@[^\s/@]{2,}$/.test(t)) return "channel";
  const m = URL_RE.exec(t);
  if (!m) return "other";
  const host = m[1].toLowerCase();
  const parts = (m[2] ?? "").split("/").filter(Boolean);
  const query = m[3] ?? "";
  if (host === "youtu.be") return parts[0] && ID_RE.test(parts[0]) ? "video" : "other";
  if (!parts.length) return "other";
  const head = parts[0];
  if (head.startsWith("@") && head.length > 1) return "channel";
  if (["channel", "c", "user"].includes(head) && parts.length > 1) return "channel";
  if (head === "watch") return /(?:^|[?&])v=[\w-]{11}/.test(query) ? "video" : "other";
  if (["shorts", "live", "embed", "v"].includes(head) && parts.length > 1 && ID_RE.test(parts[1])) return "video";
  if (head === "playlist") return "playlist";
  return "other";
}

const short = (s: string) => (s.length <= 40 ? s : `${s.slice(0, 37)}…`);

/** Поле ссылок: верные ссылки нужного вида + ошибка (пусто — всё хорошо). Любое «чужое» слово — ошибка. */
export function checkLinks(text: string, want: "video" | "channel"): { good: string[]; error: string } {
  const good: string[] = [];
  const bad: Record<string, string[]> = {};
  for (const tok of tokens(text)) {
    const k = classify(tok);
    if (k === want) good.push(tok);
    else (bad[k] ||= []).push(tok);
  }
  if (!Object.keys(bad).length) return { good, error: "" };
  if (bad.other) return { good, error: `Здесь только ссылки, а не текст: «${short(bad.other[0])}» — не ссылка YouTube. Готовый текст вставляют в «Текст».` };
  if (bad.playlist) return { good, error: `«${short(bad.playlist[0])}» — плейлист; нужна ссылка на ${want === "video" ? "ролик" : "канал"}.` };
  const first = Object.values(bad)[0][0];
  const place = want === "video" ? "Ссылки на ролики" : "Ссылки на каналы";
  const other = want === "video" ? "Ссылки на каналы" : "Ссылки на ролики";
  return {
    good,
    error: `«${short(first)}» — ссылка на ${want === "video" ? "канал" : "ролик"}, а в «${place}» нужны ссылки на ${want === "video" ? "ролики" : "каналы"}. Для неё — вариант «${other}».`,
  };
}

/** Весь «текст» — только ссылки/@имена: это список ссылок не в том поле, а не рассказ. */
export function linksOnly(text: string): boolean {
  const toks = tokens(text);
  return toks.length > 0 && toks.length <= 200 && toks.every((t) => classify(t) !== "other" || /^https?:\/\//i.test(t));
}
