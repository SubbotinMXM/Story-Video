import { useEffect, useState } from "react";
import { Puzzle } from "lucide-react";
import { api } from "../lib/api";

/** Плашка «нет NexLev»: канал на монетизации, а расширения в его профиле AdsPower нет — выкладка с рекламой встанет. */
export function NexLevBanner() {
  const [labels, setLabels] = useState<string[]>([]);

  useEffect(() => {
    let alive = true;
    const load = () =>
      api.nexlev()
        .then((r) => alive && setLabels(r.channels.map((c) => c.label)))
        .catch(() => undefined);
    void load();
    const t = window.setInterval(load, 60_000);
    return () => {
      alive = false;
      window.clearInterval(t);
    };
  }, []);

  if (!labels.length) return null;
  return (
    <div className="tpl-banner net-banner" role="alert">
      <Puzzle size={18} />
      <div className="tpl-banner-text">
        <b>Нет расширения NexLev: {labels.join("; ")}.</b> Поставь его в этот профиль AdsPower — без него ролик на
        монетизацию с рекламой не выложится. Ждущие выкладки продолжатся сами.
      </div>
    </div>
  );
}
