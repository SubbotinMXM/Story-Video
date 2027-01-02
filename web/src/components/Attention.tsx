import { useCallback, useEffect, useState, type ReactNode } from "react";
import { ArrowUpRight, Ban, Check, Loader2, TriangleAlert, Wrench } from "lucide-react";
import { api, type Attention, type AttentionItem } from "../lib/api";
import { useJobs, useToasts } from "../lib/store";
import { Modal } from "./Modal";

const OPEN_EVENT = "sv-attention-open";
const openAttention = () => window.dispatchEvent(new Event(OPEN_EVENT));

/** Список нерешённых проблем. Перечитывается, когда задачи меняют состояние, и раз в 5 минут: «срочно» зависит от времени. */
function useAttention(): [Attention | null, () => void] {
  const { jobs } = useJobs();
  const [data, setData] = useState<Attention | null>(null);
  const load = useCallback(() => {
    api.attention().then(setData).catch(() => undefined);
  }, []);
  const key = jobs.map((j) => `${j.id}:${j.status}:${j.retry_at ?? ""}`).join(",");
  useEffect(load, [key, load]);
  useEffect(() => {
    window.addEventListener("sv-attention", load);
    const t = window.setInterval(load, 300_000);
    return () => {
      window.removeEventListener("sv-attention", load);
      window.clearInterval(t);
    };
  }, [load]);
  return [data, load];
}

const exit = (i: AttentionItem) => {
  const at = new Date(i.publish_at).toLocaleString("ru-RU", { day: "numeric", month: "long", hour: "2-digit", minute: "2-digit", timeZone: "Europe/Moscow" });
  return `${(i.hours_left ?? 0) < 0 ? "вышел" : "выйдет"} ${at} МСК`;
};

/** Кнопка в боковой панели с числом нерешённых проблем + окно со списком. */
export function AttentionHost() {
  const [data, reload] = useAttention();
  const [open, setOpen] = useState(false);
  useEffect(() => {
    const on = () => setOpen(true);
    window.addEventListener(OPEN_EVENT, on);
    return () => window.removeEventListener(OPEN_EVENT, on);
  }, []);
  if (!data) return null;
  return (
    <>
      {data.items.length > 0 && (
        <button className={`ver-btn att-btn ${data.urgent || data.blocked ? "bad" : ""}`} onClick={() => setOpen(true)} title="Проблемы, которые ждут решения">
          <TriangleAlert size={13} />
          <span>Требует внимания</span>
          <b>{data.items.length}</b>
        </button>
      )}
      {open && <AttentionDialog data={data} reload={reload} onClose={() => setOpen(false)} />}
    </>
  );
}

/** Плашка сверху: ролик скоро выйдет без обложки или запуск новых роликов остановлен. */
export function AttentionBanner() {
  const [data] = useAttention();
  const urgent = data?.items.filter((i) => i.urgent) ?? [];
  if (!data || (!urgent.length && !data.blocked)) return null;
  const first = urgent[0];
  return (
    <div className="tpl-banner att-banner" role="alert">
      <TriangleAlert size={18} />
      <div className="tpl-banner-text">
        {first && (
          <div>
            <b>Ролик без обложки{urgent.length > 1 ? ` и ещё ${urgent.length - 1}` : ""}:</b> «{first.title}» на {first.labels.join(", ")} {exit(first)}.
          </div>
        )}
        {data.blocked && (
          <div>
            <b>Запуск новых роликов остановлен:</b> не исправлены проблемы с прошлыми ({data.count}).
          </div>
        )}
      </div>
      <button className="btn btn-ghost btn-sm" onClick={openAttention}>Открыть список</button>
    </div>
  );
}

function AttentionDialog({ data, reload, onClose }: { data: Attention; reload: () => void; onClose: () => void }) {
  const { push } = useToasts();
  const [busy, setBusy] = useState("");

  const act = async (item: AttentionItem, what: "fix" | "resolve") => {
    setBusy(item.id);
    try {
      if (what === "fix") {
        const r = await api.reportFix([item.job_id], false);
        if (r.errors.length) push({ kind: "error", title: "Не получилось запустить исправление", text: r.errors.join(". ") });
      } else await api.resolveAttention(item.id);
      reload();
      window.dispatchEvent(new Event("sv-attention"));
    } catch (e) {
      push({ kind: "error", title: "Не получилось", text: (e as Error).message });
    } finally {
      setBusy("");
    }
  };

  const waiting = data.items.filter((i) => !i.work && i.counts);
  const working = data.items.filter((i) => i.work);
  const external = data.items.filter((i) => !i.work && !i.counts);
  const card = (i: AttentionItem) => <Card key={i.id} i={i} busy={busy === i.id} onAct={act} />;
  return (
    <Modal
      title="Требует внимания"
      subtitle="Записи остаются здесь, пока проблема не решена. Исправленное программой закрывается само."
      onClose={onClose}
      width={800}
      footer={<button className="btn btn-ghost" onClick={onClose}>Закрыть</button>}
    >
      <div className="rp">
        {data.blocked && (
          <div className="att-blocked">
            <Ban size={18} />
            <div>
              <b>Запуск новых роликов остановлен:</b> не исправлено: {data.count}.
              Должно остаться меньше {data.limit}. Ролики, которые уже в очереди, программа доделает.
            </div>
          </div>
        )}
        {!data.items.length && <div className="muted">Всё решено.</div>}
        {waiting.length > 0 && <Group title={`Ролики ждут решения: ${waiting.length}`}>{waiting.map(card)}</Group>}
        {working.length > 0 && <Group title={`Исправляет программа: ${working.length}`}>{working.map(card)}</Group>}
        {external.length > 0 && <Group title={`Связь и доступ, запуску не мешают: ${external.length}`}>{external.map(card)}</Group>}
      </div>
    </Modal>
  );
}

function Group({ title, children }: { title: string; children: ReactNode }) {
  return (
    <div className="rp-sec">
      <div className="rp-sec-title">{title}</div>
      <div className="rp-cards">{children}</div>
    </div>
  );
}

function Card({ i, busy, onAct }: { i: AttentionItem; busy: boolean; onAct: (i: AttentionItem, what: "fix" | "resolve") => Promise<void> }) {
  return (
    <div className={`rp-card ${i.urgent ? "manual" : i.work ? "wait" : "auto"}`}>
      <div className="rp-card-head">
        <div className="rp-card-title">{i.cause}</div>
        {i.urgent && <span className="rp-badge manual">срочно</span>}
        {i.work && <span className="rp-badge wait">{i.work === "running" ? "исправляется" : "повторит сама"}</span>}
      </div>
      <div className="rp-cause">{i.title}</div>
      <div className="muted small">
        {[i.labels.join(", "), i.publish_at && exit(i)].filter(Boolean).join(" · ")}
      </div>
      {i.text && <div className="rp-raw" title={i.text}>{i.text}</div>}
      {!i.work && i.steps.length > 0 && (
        <div className="rp-steps">
          <div className="rp-steps-title">Как исправить</div>
          <ol>{i.steps.map((s, n) => <li key={n}>{s}</li>)}</ol>
        </div>
      )}
      <div className="rp-card-actions">
        {i.can_fix && (
          <button className="btn btn-sm btn-primary" disabled={busy} onClick={() => void onAct(i, "fix")}>
            {busy ? <Loader2 size={14} className="spin" /> : <Wrench size={14} />} Исправить
          </button>
        )}
        {i.url && (
          <a className="btn btn-sm btn-ghost" href={i.url.replace("https://youtu.be/", "https://studio.youtube.com/video/")} target="_blank" rel="noreferrer">
            <ArrowUpRight size={14} /> Открыть в Studio
          </a>
        )}
        <button className="btn btn-sm btn-ghost" disabled={busy} onClick={() => void onAct(i, "resolve")} title="Исправили сами: запись закроется с отметкой, кто и когда">
          <Check size={14} /> Решено
        </button>
      </div>
    </div>
  );
}
