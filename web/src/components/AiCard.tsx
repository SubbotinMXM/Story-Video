import { useEffect, useState } from "react";
import { api, type AiModels } from "../lib/api";
import { useLoadedSettings } from "../lib/store";
import { Card, Toggle } from "./ui";

/** AI-кадры: по желанию — генерация фото/видео для слабых кусков (≈10% ролика). */
export function AiCard() {
  const { settings, update } = useLoadedSettings();
  const [models, setModels] = useState<AiModels | null>(null);

  useEffect(() => {
    if (settings.ai_gen_enabled && !models) api.aiModels().then(setModels).catch(() => undefined);
  }, [settings.ai_gen_enabled, models]);

  const pct = models ? `${Math.round(models.share * 100)}–${Math.round(models.share_max * 100)}%` : "10–13%";
  // модели закреплены в программе (engine/slides/ai_gen.AI_IMAGE_MODEL / AI_VIDEO_MODEL)
  const image = models?.image.find((m) => m.id === "nano-banana-2");
  const video = models?.video.find((m) => m.id === "veo-3.1-lite");
  // примерно кадров на ролик: пул «по смыслу» ~110 кадров, «первые 2 мин» ~130; «весь ролик» — ~13 на каждые 10 минут
  const perVideo = Math.round(120 * (models?.share ?? 0.1));
  const noKey = !settings.royaltechno_api_key.trim();

  return (
    <Card title="AI-кадры">
      <div className="stack">
        <Toggle
          checked={settings.ai_gen_enabled}
          onChange={(v) => update({ ai_gen_enabled: v })}
          label="Сгенерированные фото и видео"
          description={`Куски про цифры, графики и статистику получают сгенерированную инфографику обязательно. В остальном приоритет — живым кадрам (фото, стоки, YouTube): AI-кадр ставится только туда, где живой подходит плохо или не нашёлся. Всего не больше ${pct} ролика.`}
        />
        {settings.ai_gen_enabled && (
          <div className="indent stack">
            <div className="muted small">
              Фото — Nano Banana 2.1 (${((image?.price_cents ?? 2) / 100).toFixed(2)} за кадр), видео — Veo 3.1 (${((video?.price_cents ?? 2) / 100).toFixed(2)} за клип).
              Не больше $0.40 на ролик вместе с повторными генерациями: дальше — только живые кадры. Обычно до ~{perVideo} AI-кадров на ролик.
              Модели и бюджет закреплены в программе.
            </div>
            {noKey && <div className="notice warn small">Нет ключа RoyalTechno — добавь в Настройки → AI-кадры.</div>}
          </div>
        )}
      </div>
    </Card>
  );
}
