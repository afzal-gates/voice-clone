"""Central configuration for VoiceClone AI platform.

Reads all settings from environment variables with sensible defaults.
Uses python-dotenv for .env file support. No pydantic BaseSettings dependency.
"""

import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


class Settings:
    """Application settings loaded from environment variables.

    All configuration values are read from ``os.getenv`` at instantiation time.
    A ``.env`` file placed in the project root is automatically loaded via
    ``python-dotenv`` before any lookups occur.

    Attributes:
        APP_NAME: Display name of the application.
        APP_VERSION: Semantic version string.
        HOST: Bind address for the ASGI server.
        PORT: Bind port for the ASGI server.
        DEBUG: Enable debug mode (verbose logging, auto-reload).
        STORAGE_DIR: Root directory for persistent file storage.
        HF_TOKEN: Hugging Face API token (required for gated models).
        DEMUCS_MODEL: Demucs model variant for source separation.
        WHISPER_MODEL: Faster-Whisper model size for transcription.
        WHISPER_DEVICE: Compute device for Whisper (``auto`` resolves at runtime).
        WHISPER_COMPUTE_TYPE: Numerical precision for Whisper inference.
        QWEN_TTS_MODEL: Hugging Face model ID for Qwen3 TTS.
        PYANNOTE_MODEL: Hugging Face model ID for speaker diarization.
        MIN_SPEAKERS: Minimum number of speakers for diarization.
        MAX_SPEAKERS: Maximum number of speakers for diarization.
        SAMPLE_RATE: Target audio sample rate in Hz.
        OUTPUT_FORMAT: Default audio output container format.
        FFMPEG_PATH: Path to the ``ffmpeg`` binary.
        FFPROBE_PATH: Path to the ``ffprobe`` binary.
        MAX_FILE_SIZE_MB: Maximum allowed upload file size in megabytes.
        CHUNK_DURATION_S: Duration in seconds for audio chunking.
    """

    def __init__(self) -> None:
        # --- Offline models (must be set before any HF/torch imports) ---
        self.MODELS_DIR: str = os.getenv("MODELS_DIR", "")
        if self.MODELS_DIR:
            models_path = Path(self.MODELS_DIR).resolve()
            os.environ.setdefault("HF_HOME", str(models_path / "huggingface"))
            os.environ.setdefault("TORCH_HOME", str(models_path / "torch"))
            os.environ.setdefault("HF_HUB_OFFLINE", "1")

        # Runtime mode: "offline" uses local cache only; "live" allows downloads
        self.OFFLINE_MODE: bool = os.environ.get("HF_HUB_OFFLINE", "") == "1"

        # --- Application ---
        self.APP_NAME: str = os.getenv("APP_NAME", "VoiceClone AI")
        self.APP_VERSION: str = os.getenv("APP_VERSION", "1.0.0")
        self.HOST: str = os.getenv("HOST", "0.0.0.0")
        self.PORT: int = int(os.getenv("PORT", "8000"))
        self.DEBUG: bool = os.getenv("DEBUG", "false").lower() in ("true", "1", "yes")

        # --- Storage ---
        self.STORAGE_DIR: Path = Path(os.getenv("STORAGE_DIR", "storage"))

        # --- Hugging Face ---
        self.HF_TOKEN: str = os.getenv("HF_TOKEN", "")

        # --- Demucs (source separation) ---
        self.DEMUCS_MODEL: str = os.getenv("DEMUCS_MODEL", "htdemucs")

        # --- Whisper (transcription) ---
        self.WHISPER_MODEL: str = os.getenv("WHISPER_MODEL", "large-v3")
        self.WHISPER_DEVICE: str = os.getenv("WHISPER_DEVICE", "auto")
        self.WHISPER_COMPUTE_TYPE: str = os.getenv("WHISPER_COMPUTE_TYPE", "float16")

        # --- TTS ---
        self.QWEN_TTS_MODEL: str = os.getenv("QWEN_TTS_MODEL", "Qwen/Qwen3-TTS-12Hz-1.7B-Base")
        self.MMS_TTS_MODEL: str = os.getenv("MMS_TTS_MODEL", "facebook/mms-tts-ben")
        self.INDICF5_MODEL: str = os.getenv("INDICF5_MODEL", "ai4bharat/IndicF5")
        # HF repo ID or local directory of the BanglaBox kit (Chatterbox + Bangla LoRA)
        self.BANGLABOX_MODEL: str = os.getenv("BANGLABOX_MODEL", "Banglabox/chatterbox-bangla-tts")
        # Optional fine-tuned text-embedding rows for weak graphemes (ঢ ঘ ঝ ...),
        # produced by tools/banglabox_finetune/train_rows.py. Ignored if missing.
        self.BANGLABOX_GRAPHEME_ROWS: str = os.getenv(
            "BANGLABOX_GRAPHEME_ROWS", "models/banglabox_ft/grapheme_rows.pt"
        )
        # Takes generated per sentence; the one a Bangla ASR (wav2vec2 CTC)
        # rates closest to the text is kept. 1 disables re-ranking.
        self.BANGLABOX_BEST_OF: int = int(os.getenv("BANGLABOX_BEST_OF", "3"))
        # More takes for sentences containing hard letters (ঘ ঢ ঢ়).
        self.BANGLABOX_BEST_OF_HARD: int = int(os.getenv("BANGLABOX_BEST_OF_HARD", "5"))
        # Lead-in word spoken before each sentence and cut off afterwards, so the
        # sentence's first consonant is not swallowed. Empty disables it.
        self.BANGLABOX_LEADIN: str = os.getenv("BANGLABOX_LEADIN", "তো")
        # Lead-out word spoken after each sentence and cut off, so the last real
        # word is not utterance-final (final consonants otherwise get an added
        # vowel: হাত -> "হাতো"). Empty disables it.
        self.BANGLABOX_LEADOUT: str = os.getenv("BANGLABOX_LEADOUT", "")
        # Pronunciation lexicon (JSON {"word": "respelling"}), added to the
        # built-in entries in banglabox_engine. Reloaded when the file changes.
        self.BANGLABOX_LEXICON: str = os.getenv(
            "BANGLABOX_LEXICON", "models/banglabox_ft/lexicon.json"
        )
        # Optional retrained LoRA B matrices (tools/banglabox_finetune/train_lora.py).
        self.BANGLABOX_LORA_PATCH: str = os.getenv(
            "BANGLABOX_LORA_PATCH", "models/banglabox_ft/lora_patch.pt"
        )

        # --- Music Generation ---
        self.MUSICGEN_MODEL: str = os.getenv("MUSICGEN_MODEL", "facebook/musicgen-small")
        self.MUSICGEN_USE_GPU: bool = os.getenv("MUSICGEN_USE_GPU", "true").lower() in ("true", "1", "yes")
        self.MUSICGEN_MAX_DURATION: float = float(os.getenv("MUSICGEN_MAX_DURATION", "30.0"))
        self.MUSICGEN_MOCK_MODE: bool = os.getenv("MUSICGEN_MOCK_MODE", "true").lower() in ("true", "1", "yes")
        self.MUSICGEN_MAX_SONG_DURATION: float = float(os.getenv("MUSICGEN_MAX_SONG_DURATION", "60.0"))
        self.MUSICGEN_CHUNK_SIZE: float = float(os.getenv("MUSICGEN_CHUNK_SIZE", "30.0"))
        self.MUSICGEN_CROSSFADE_DURATION: float = float(os.getenv("MUSICGEN_CROSSFADE_DURATION", "2.0"))

        # --- Diarization ---
        self.PYANNOTE_MODEL: str = os.getenv(
            "PYANNOTE_MODEL", "pyannote/speaker-diarization-3.1"
        )
        self.MIN_SPEAKERS: int = int(os.getenv("MIN_SPEAKERS", "1"))
        self.MAX_SPEAKERS: int = int(os.getenv("MAX_SPEAKERS", "10"))

        # --- Audio ---
        self.SAMPLE_RATE: int = int(os.getenv("SAMPLE_RATE", "24000"))
        self.OUTPUT_FORMAT: str = os.getenv("OUTPUT_FORMAT", "wav")

        # --- External tools ---
        self.FFMPEG_PATH: str = os.getenv("FFMPEG_PATH", "ffmpeg")
        self.FFPROBE_PATH: str = os.getenv("FFPROBE_PATH", "ffprobe")
        ffmpeg_dir = Path(self.FFMPEG_PATH).expanduser().parent
        if ffmpeg_dir.is_dir():
            os.environ["PATH"] = f"{ffmpeg_dir}{os.pathsep}{os.environ.get('PATH', '')}"

        # --- Limits ---
        self.MAX_FILE_SIZE_MB: int = int(os.getenv("MAX_FILE_SIZE_MB", "500"))
        self.CHUNK_DURATION_S: int = int(os.getenv("CHUNK_DURATION_S", "30"))

        # --- Derived paths ---
        self.UPLOADS_DIR: Path = self.STORAGE_DIR / "uploads"
        self.JOBS_DIR: Path = self.STORAGE_DIR / "jobs"
        self.VOICES_DIR: Path = self.STORAGE_DIR / "voices"

        self._create_storage_dirs()

    def _create_storage_dirs(self) -> None:
        """Create required storage directories if they do not exist."""
        self.STORAGE_DIR.mkdir(parents=True, exist_ok=True)
        self.UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
        self.JOBS_DIR.mkdir(parents=True, exist_ok=True)
        self.VOICES_DIR.mkdir(parents=True, exist_ok=True)

    def set_offline_mode(self, enabled: bool) -> None:
        """Toggle offline mode at runtime.

        When enabled, ``HF_HUB_OFFLINE=1`` is set in ``os.environ`` so that
        ``huggingface_hub`` refuses all network requests.  When disabled the
        variable is removed, allowing model downloads on demand.
        """
        self.OFFLINE_MODE = enabled
        if enabled:
            os.environ["HF_HUB_OFFLINE"] = "1"
        else:
            os.environ.pop("HF_HUB_OFFLINE", None)

    def has_local_models(self) -> bool:
        """Return ``True`` if a populated local model cache exists."""
        if not self.MODELS_DIR:
            return False
        hf_hub = Path(self.MODELS_DIR).resolve() / "huggingface" / "hub"
        return hf_hub.is_dir() and any(hf_hub.iterdir())

    def __repr__(self) -> str:
        return (
            f"Settings(APP_NAME={self.APP_NAME!r}, PORT={self.PORT}, "
            f"DEBUG={self.DEBUG}, STORAGE_DIR={self.STORAGE_DIR!r})"
        )


settings = Settings()
