/**
 * TTS (Text-to-Speech) Types
 *
 * Type definitions for TTS feature
 */

export interface TTSRequest {
  text: string;
  reference_audio?: File;
  voice_id?: string;
  language?: string;
  tts_model?: string;
  speed?: number; // 0.5-2.0
  pitch?: number; // 0.5-2.0
  ref_text?: string; // For IndicF5
  title?: string;
  style?: string; // Narrative style id (see /api/tts-styles)
}

export interface TTSResponse {
  job_id: string;
  status: 'pending' | 'processing' | 'completed' | 'failed';
  output_file?: string;
  error?: string;
  title?: string | null;
  metadata?: {
    title?: string | null;
    tts_model?: string;
    tts_model_name?: string;
    reference_voice_name?: string | null;
    reference_voice_id?: string | null;
    style?: string;
    style_name?: string;
  } | null;
}

export interface TTSModel {
  id: string;
  name: string;
  languages: string[];
  description?: string;
  requiresReferenceText?: boolean;
}

export interface TTSStyle {
  id: string;
  name: string;
  description: string;
}

export interface VoiceProfile {
  id: string;
  name: string;
  description?: string;
  duration?: number;
  category: 'realistic' | 'character' | 'custom';
  audioUrl?: string;
  createdAt?: string;
  metadata?: Record<string, any>;
}

export interface TTSGenerationState {
  isGenerating: boolean;
  jobId: string | null;
  progress: number;
  error: string | null;
  result: TTSResponse | null;
}

export interface TTSParameters {
  speed: number;
  pitch: number;
  refText?: string;
  referenceAudio?: File;
}

export interface VoiceUpdate {
  name?: string;
  description?: string;
  audioFile?: File | null;
}

export type VoiceCategory = 'all' | 'realistic' | 'character' | 'custom';
