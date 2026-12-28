import { AlertTriangle } from "lucide-react";
import type { UsedDonor } from "../lib/api";
import { handleOf } from "../lib/templateSearch";

const list = (names: string[]) => names.map((n) => `«${n}»`).join(", ");

/** Яркое предупреждение: донор уже кормит другой наш канал. Ничего не запрещает. compact — для карточки шаблона:
 *  одной фразой (языковые копии канала с тем же именем — один раз), подробности — во всплывающей подсказке. */
export function DonorUsed({ items, compact = false }: { items: UsedDonor[]; compact?: boolean }) {
  if (!items.length) return null;
  if (compact) {
    const full = items.flatMap((d) => d.uses.map((u) => `«${d.title || handleOf(d.url)}» → ${u.channels.join(", ") || "без выкладки"} (шаблон «${u.template}»)`));
    return (
      <div className="donor-used donor-used-card" role="status" title={full.join("\n")}>
        <AlertTriangle size={16} />
        <div>
          {items.map((d) => (
            <div key={d.url}>
              Канал <b>«{d.title || handleOf(d.url)}»</b> уже является донором для{" "}
              <b>{list([...new Set(d.uses.flatMap((u) => (u.channels.length ? u.channels.map((c) => c.replace(/ @\S+$/, "")) : [u.template])))])}</b>
            </div>
          ))}
        </div>
      </div>
    );
  }
  return (
    <div className="donor-used" role="status">
      <AlertTriangle size={18} />
      <div>
        {items.map((d) => (
          <div key={d.url}>
            Канал <b>«{d.title || handleOf(d.url)}»</b> уже является донором:
            <ul>
              {d.uses.map((u, i) => (
                <li key={i}>
                  {u.channels.length > 0 && (
                    <>
                      для {u.channels.length === 1 ? "канала" : "каналов"} <b>{list(u.channels)}</b> ·{" "}
                    </>
                  )}
                  шаблон «{u.template}»
                </li>
              ))}
            </ul>
          </div>
        ))}
      </div>
    </div>
  );
}
