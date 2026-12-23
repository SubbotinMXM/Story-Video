import { useEffect, useRef, useState } from "react";
import { Mic, Square, X } from "lucide-react";
import { Button, Field, Textarea } from "./ui";
import { api } from "../lib/api";
import { useToasts } from "../lib/store";

const MAX_SEC = 120;

/** Необязательное пожелание к переделке обложки (и названия) своими словами — текстом или голосом. */
export function WishField({
  value,
  onChange,
  coverOnly,
  hint,
}: {
  value: string;
  onChange: (v: string) => void;
  coverOnly?: boolean;
  hint: string;
}) {
  const { push } = useToasts();
  const [state, setState] = useState<"idle" | "starting" | "recording" | "reading">("idle");
  const [sec, setSec] = useState(0);
  const latest = useRef(value);
  latest.current = value;
  const recording = useRef(false);

  const fail = (e: unknown) => push({ kind: "error", title: "Голосовой ввод", text: (e as Error).message });

  const start = async () => {
    setState("starting");
    try {
      await api.dictation("start");
      recording.current = true;
      setSec(0);
      setState("recording");
    } catch (e) {
      setState("idle");
      fail(e);
    }
  };

  const stop = async () => {
    recording.current = false;
    setState("reading");
    try {
      const { text } = await api.dictation("stop");
      onChange([latest.current.trim(), text].filter(Boolean).join(" "));
    } catch (e) {
      fail(e);
    } finally {
      setState("idle");
    }
  };

  const cancel = () => {
    recording.current = false;
    setState("idle");
    void api.dictation("cancel").catch(() => undefined);
  };

  useEffect(() => {
    if (state !== "recording") return;
    const t = window.setInterval(() => setSec((s) => s + 1), 1000);
    return () => window.clearInterval(t);
  }, [state]);

  useEffect(() => {
    if (state === "recording" && sec >= MAX_SEC) void stop();
  });

  // ушли со страницы во время записи — микрофон не остаётся включённым
  useEffect(
    () => () => {
      if (recording.current) void api.dictation("cancel").catch(() => undefined);
    },
    [],
  );

  return (
    <Field label={`Пожелание к обложке${coverOnly ? "" : " и названию"} (необязательно)`} hint={hint}>
      <Textarea
        value={value}
        onChange={onChange}
        rows={3}
        placeholder="Например: вместо 4 ноября 2026 года поставь 25 декабря 2026 года"
      />
      <div className="row gap-sm wrap">
        {state === "recording" ? (
          <>
            <Button size="sm" variant="primary" icon={<Square size={14} />} onClick={stop}>
              Готово · {Math.floor(sec / 60)}:{String(sec % 60).padStart(2, "0")}
            </Button>
            <Button size="sm" variant="ghost" icon={<X size={14} />} onClick={cancel}>
              Отменить запись
            </Button>
            <span className="muted small">Говори, идёт запись</span>
          </>
        ) : (
          <Button size="sm" icon={<Mic size={14} />} onClick={start} loading={state !== "idle"}>
            {state === "reading" ? "Распознаю…" : state === "starting" ? "Включаю микрофон…" : "Сказать голосом"}
          </Button>
        )}
      </div>
    </Field>
  );
}
