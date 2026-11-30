import { PageHeader } from "../components/ui";
import { SaveTemplateButton } from "../components/SaveTemplate";
import { VoiceTextsCard } from "../components/VoiceTextsCard";
import { BrollFootageCard, BrollIntroCard } from "../components/SectionCards";
import { PublishCard, useSpeedCopies } from "../components/PublishCard";
import { useSource } from "../components/SourceCard";
import { VideoOptionsCard, VoiceCard } from "../components/SharedCards";
import { useLoadedSettings } from "../lib/store";

export function BrollPage() {
  const { settings } = useLoadedSettings();
  const publishCount = useSpeedCopies();
  const src = useSource("broll");

  return (
    <div className="page">
      <PageHeader
        title="Рассказы"
        subtitle="Текст → озвучка → нарезка ваших футажей с головой диктора и оверлеем"
        actions={<SaveTemplateButton section="broll" />}
      />
      <div className="page-grid">
        <div className="col-main">
          {src.node}
          <VoiceTextsCard section="broll" />
          <BrollFootageCard />
          <BrollIntroCard />
        </div>
        <div className="col-side">
          <VoiceCard />
          <VideoOptionsCard
            copiesNote={
              settings.broll_publish
                ? `Копий будет ${publishCount} (с основным роликом — ${publishCount + 1}) — по каналам для выкладки (настройка копий не действует, пока включена выкладка)`
                : undefined
            }
          />
        </div>
      </div>
      <PublishCard />
      {src.bar}
    </div>
  );
}
