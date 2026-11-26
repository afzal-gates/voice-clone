/**
 * StyleSelector Component
 *
 * Narrative style picker for TTS. Styles change only the model's own
 * generation settings (emotion, pacing, pauses), never the audio itself.
 */

import { Card } from '@/components/ui';
import type { TTSStyle } from '@/types/tts.types';

interface StyleSelectorProps {
  styles: TTSStyle[];
  selectedStyle: string;
  onChange: (styleId: string) => void;
  modelId?: string | null;
  disabled?: boolean;
}

const MODEL_SUPPORT: Record<string, string> = {
  banglabox: 'Full effect: emotion, pacing and pauses.',
  'mms-tts-ben': 'Affects speaking rate and intonation.',
  'qwen3-tts': 'Subtle effect: this model only allows small delivery changes.',
  indicf5: 'No effect: IndicF5 has no delivery controls.',
};

export const StyleSelector: React.FC<StyleSelectorProps> = ({
  styles,
  selectedStyle,
  onChange,
  modelId,
  disabled = false,
}) => {
  const current = styles.find((s) => s.id === selectedStyle);
  const support = modelId ? MODEL_SUPPORT[modelId] : undefined;

  return (
    <Card className="style-selector">
      <div className="style-selector__header">
        <h3>Narrative Style</h3>
        <p className="style-selector__subtitle">How the voice delivers the text</p>
      </div>

      <div className="style-selector__grid" role="radiogroup" aria-label="Narrative style">
        {styles.map((style) => {
          const active = style.id === selectedStyle;
          return (
            <button
              key={style.id}
              type="button"
              role="radio"
              aria-checked={active}
              className={`style-selector__chip${active ? ' style-selector__chip--active' : ''}`}
              onClick={() => onChange(style.id)}
              disabled={disabled}
              title={style.description}
            >
              {style.name}
            </button>
          );
        })}
      </div>

      {current && (
        <div className="style-selector__info">
          <p className="style-selector__description">{current.description}</p>
          {current.id !== 'neutral' && support && (
            <p className="style-selector__note">{support}</p>
          )}
        </div>
      )}
    </Card>
  );
};
