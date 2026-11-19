/**
 * TextInputCard Component
 *
 * Text input area for TTS generation
 */

import { Input, Textarea, Button, Card } from '@/components/ui';

interface TextInputCardProps {
  value: string;
  onChange: (value: string) => void;
  title?: string;
  onTitleChange?: (title: string) => void;
  maxLength?: number;
}

export const TextInputCard: React.FC<TextInputCardProps> = ({
  value,
  onChange,
  title = '',
  onTitleChange,
  maxLength = 5000,
}) => {
  const handleClear = () => {
    onChange('');
  };

  const characterCount = value.length;
  const isNearLimit = characterCount > maxLength * 0.8;

  return (
    <Card className="text-input-card">
      <div className="text-input-card__header">
        <h3>Text to Speech</h3>
        <div className="text-input-card__actions">
          <span
            className={`text-input-card__counter ${
              isNearLimit ? 'text-input-card__counter--warning' : ''
            }`}
          >
            {characterCount} / {maxLength}
          </span>
          {value && (
            <Button variant="ghost" size="sm" onClick={handleClear}>
              Clear
            </Button>
          )}
        </div>
      </div>

      {onTitleChange && (
        <Input
          type="text"
          value={title}
          onChange={(e) => onTitleChange(e.target.value)}
          placeholder="Title (optional) - shown in job history"
          maxLength={100}
          className="text-input-card__title"
        />
      )}

      <Textarea
        value={value}
        onChange={(e) => onChange(e.target.value)}
        placeholder="Enter text to convert to speech..."
        rows={8}
        maxLength={maxLength}
        className="text-input-card__textarea"
      />
    </Card>
  );
};
