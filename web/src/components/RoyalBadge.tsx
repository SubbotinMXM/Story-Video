import { useCallback, useEffect, useRef, useState } from "react";
import { Images } from "lucide-react";
import { api, type RoyalStatus } from "../lib/api";
import { useToasts } from "../lib/store";

const POLL_MS = 60 * 1000;

/** Остаток генераций по подписке RoyalTechno в боковой панели: «480 / 500 сегодня».
 *  Мало осталось — жёлтым, кончилось — красным и одно оповещение. Подписки нет — значка нет. */
export function RoyalBadge() {
  const [st, setSt] = useState<RoyalStatus | null>(null);
  const [busy, setBusy] = useState(false);
  const { push } = useToasts();
  const told = useRef<string>("");

  const load = useCallback(
    async (fresh = false) => {
      try {
        const s = await api.royal(fresh);
        setSt(s);
        // оповещаем один раз на каждое новое состояние «мало» / «кончилось»
        const mark = s.level === "low" || s.level === "out" ? `${s.level}:${s.image?.reset_local ?? ""}` : "";
        if (mark && mark !== told.current && s.warnings.length) {
          push({ kind: s.level === "out" ? "error" : "info", title: "Подписка RoyalTechno", text: s.warnings.join(" ") });
        }
        told.current = mark;
      } catch {
        /* нет связи с программой — оставляем прошлое */
      }
    },
    [push],
  );

  useEffect(() => {
    void load();
    const t = setInterval(() => void load(), POLL_MS);
    const onFocus = () => void load();
    window.addEventListener("focus", onFocus);
    return () => {
      clearInterval(t);
      window.removeEventListener("focus", onFocus);
    };
  }, [load]);

  const q = st?.image;
  if (!st || !q) return null;
  const when = q.period === "day" ? "сегодня" : "на период";
  const tip = [
    st.text,
    q.reset_local ? `Лимит обновится в ${q.reset_local}` : "",
    ...st.warnings,
    "Нажми — обновить",
  ]
    .filter(Boolean)
    .join("\n");
  const refresh = async () => {
    setBusy(true);
    await load(true);
    setBusy(false);
  };
  return (
    <button className={`ver-btn royal-badge lvl-${st.level}`} onClick={() => void refresh()} title={tip} disabled={busy}>
      <Images size={13} />
      <span>
        {q.level === "out" ? (
          <>Лимит {when} исчерпан</>
        ) : (
          <>
            Картинки <b>{q.remaining}</b>/{q.limit} {when}
          </>
        )}
      </span>
      {st.level !== "ok" && <span className="dot" />}
    </button>
  );
}
