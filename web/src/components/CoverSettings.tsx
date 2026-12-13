import { useLoadedSettings } from "../lib/store";

/** Обложки по образцу: модель генератора и число вариантов закреплены в коде (одни на всех компьютерах).
 *  Общие для раздела «Обложки» и выкладки «Стоковых слайдов». */
export function CoverSettingsFields() {
  const { settings } = useLoadedSettings();
  const noKey = !settings.royaltechno_api_key.trim();

  return (
    <div className="stack">
      <div className="muted small">
        Генератор — Nano Banana 2.1: на обложку 2 варианта, нейросеть ставит лучший. Если лучший слабее образца —
        ещё 1 вариант по замечаниям, и выбирается лучший из трёх. Обычно $0.04 на обложку, максимум $0.06. Модель и
        число вариантов закреплены в программе.
      </div>
      {noKey && <div className="notice warn small">Нужен ключ RoyalTechno: Настройки → AI-кадры.</div>}
    </div>
  );
}
