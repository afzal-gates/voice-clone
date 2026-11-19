/**
 * VoiceTile Component
 *
 * Individual voice tile in the voice library grid
 */

import { Button } from '@/components/ui';
import type { VoiceProfile } from '@/types/tts.types';

interface VoiceTileProps {
  voice: VoiceProfile;
  isSelected: boolean;
  isPlaying: boolean;
  onSelect: () => void;
  onPreview: () => void;
  onEdit?: () => void;
  onDelete?: () => void;
}

export const VoiceTile: React.FC<VoiceTileProps> = ({
  voice,
  isSelected,
  isPlaying,
  onSelect,
  onPreview,
  onEdit,
  onDelete,
}) => {
  const formatDuration = (seconds?: number) => {
    if (!seconds) return '';
    return `${seconds.toFixed(1)}s`;
  };

  return (
    <div
      className={`voice-tile ${isSelected ? 'voice-tile--selected' : ''}`}
      onClick={onSelect}
    >
      <div className="voice-tile__header">
        <div className="voice-tile__icon">
          <svg width="24" height="24" viewBox="0 0 24 24" fill="none">
            <path
              d="M12 14a2 2 0 100-4 2 2 0 000 4z"
              stroke="currentColor"
              strokeWidth="2"
              strokeLinecap="round"
              strokeLinejoin="round"
            />
            <path
              d="M17.5 12a5.5 5.5 0 11-11 0 5.5 5.5 0 0111 0z"
              stroke="currentColor"
              strokeWidth="2"
              strokeLinecap="round"
              strokeLinejoin="round"
            />
          </svg>
        </div>
        <div className="voice-tile__header-right">
          <span className="voice-tile__category">{voice.category}</span>
          {(onEdit || onDelete) && (
            <div className="voice-tile__actions">
              {onEdit && (
                <button
                  type="button"
                  className="voice-tile__action-btn"
                  title="Edit voice"
                  aria-label={`Edit ${voice.name}`}
                  onClick={(e) => {
                    e.stopPropagation();
                    onEdit();
                  }}
                >
                  <svg width="14" height="14" viewBox="0 0 24 24" fill="none">
                    <path
                      d="M11 4H4a2 2 0 00-2 2v14a2 2 0 002 2h14a2 2 0 002-2v-7M18.5 2.5a2.121 2.121 0 013 3L12 15l-4 1 1-4 9.5-9.5z"
                      stroke="currentColor"
                      strokeWidth="2"
                      strokeLinecap="round"
                      strokeLinejoin="round"
                    />
                  </svg>
                </button>
              )}
              {onDelete && (
                <button
                  type="button"
                  className="voice-tile__action-btn voice-tile__action-btn--danger"
                  title="Delete voice"
                  aria-label={`Delete ${voice.name}`}
                  onClick={(e) => {
                    e.stopPropagation();
                    onDelete();
                  }}
                >
                  <svg width="14" height="14" viewBox="0 0 24 24" fill="none">
                    <path
                      d="M3 6h18M8 6V4a2 2 0 012-2h4a2 2 0 012 2v2m3 0v14a2 2 0 01-2 2H7a2 2 0 01-2-2V6h14zM10 11v6M14 11v6"
                      stroke="currentColor"
                      strokeWidth="2"
                      strokeLinecap="round"
                      strokeLinejoin="round"
                    />
                  </svg>
                </button>
              )}
            </div>
          )}
        </div>
      </div>

      <div className="voice-tile__content">
        <h4 className="voice-tile__name" title={voice.name}>{voice.name}</h4>
        {voice.description && (
          <p className="voice-tile__description" title={voice.description}>
            {voice.description}
          </p>
        )}
        {voice.duration && (
          <span className="voice-tile__duration">{formatDuration(voice.duration)}</span>
        )}
      </div>

      <Button
        variant="outline"
        size="sm"
        onClick={(e) => {
          e.stopPropagation();
          onPreview();
        }}
        className="voice-tile__preview-btn"
      >
        {isPlaying ? (
          <>
            <svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor">
              <rect x="6" y="4" width="4" height="16" />
              <rect x="14" y="4" width="4" height="16" />
            </svg>
            Stop
          </>
        ) : (
          <>
            <svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor">
              <path d="M8 5v14l11-7z" />
            </svg>
            Preview
          </>
        )}
      </Button>

      {isSelected && (
        <div className="voice-tile__selected-indicator">
          <svg width="20" height="20" viewBox="0 0 24 24" fill="currentColor">
            <path d="M9 16.17L4.83 12l-1.42 1.41L9 19 21 7l-1.41-1.41L9 16.17z" />
          </svg>
        </div>
      )}
    </div>
  );
};
