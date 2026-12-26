import { useEffect, useState } from "react";
import { AlertTriangle } from "lucide-react";
import { api, type LowDonor } from "../lib/api";

/** Событие «доноры могли измениться» (после запуска рерайта) — плашка перечитывает сразу. */
export const DONORS_EVENT = "sv-donors";

/** Столько подходящих роликов или меньше — предупреждаем (как LOW_LEFT на сервере). */
export const LOW_LEFT = 5;

const SHOWN = 3;

/** Яркое предупреждение: у наших каналов кончаются ролики для рерайта — пора искать ещё донора. */
export function DonorBanner() {
  const [items, setItems] = useState<LowDonor[]>([]);
  const [all, setAll] = useState(false);

  useEffect(() => {
    let alive = true;
    const load = () =>
      api.rewriteLow()
        .then((r) => alive && setItems(r.items))
        .catch(() => undefined);
    void load();
    const t = window.setInterval(load, 60_000);
    window.addEventListener(DONORS_EVENT, load);
    return () => {
      alive = false;
      window.clearInterval(t);
      window.removeEventListener(DONORS_EVENT, load);
    };
  }, []);

  if (!items.length) return null;
  const shown = all ? items : items.slice(0, SHOWN);
  return (
    <div className="donor-banner" role="alert">
      <AlertTriangle size={26} />
      <div className="donor-banner-text">
        <div className="donor-banner-title">Заканчиваются ролики для рерайта — найди ещё канал-донор</div>
        {shown.map((r) => (
          <div key={`${r.section}-${r.name}-${r.channels.join()}`} className="donor-banner-row">
            <span className="donor-banner-count">{r.left ? `осталось ${r.left}` : "роликов нет"}</span>
            <span>
              <b>{r.name || "Текущие настройки"}</b> ({r.channels.join(", ")}) — доноры:{" "}
              {r.donors.map((d, i) => (
                <span key={d.url}>
                  {i > 0 && ", "}
                  <a href={d.url} target="_blank" rel="noreferrer">{d.title}</a>
                  {d.empty ? " — автор скрыл или удалил все ролики, нужен другой донор" : r.donors.length > 1 && ` — ${d.left}`}
                </span>
              ))}
            </span>
          </div>
        ))}
        {items.length > SHOWN && (
          <button className="btn btn-ghost btn-sm" onClick={() => setAll(!all)}>
            {all ? "Свернуть" : `Показать ещё ${items.length - SHOWN}`}
          </button>
        )}
      </div>
    </div>
  );
}
