"""Configuration settings for the Telegram bot."""

from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    telegram_bot_token: str = Field(alias="TELEGRAM_BOT_TOKEN")
    deepgram_api_key: str = Field(alias="DEEPGRAM_API_KEY")
    google_api_key: str = Field(default="", alias="GOOGLE_API_KEY")
    anthropic_api_key: str = Field(default="", alias="ANTHROPIC_API_KEY")
    openai_api_key: str = Field(default="", alias="OPENAI_API_KEY")
    ai_provider: Literal["auto", "openai", "gemini", "claude"] = Field(
        default="auto", alias="AI_PROVIDER"
    )

    max_file_size_mb: int = Field(default=2048, alias="MAX_FILE_SIZE_MB")
    api_id: int = Field(alias="TELEGRAM_API_ID")
    api_hash: str = Field(alias="TELEGRAM_API_HASH")

    max_processing_time_minutes: int = Field(
        default=30, alias="MAX_PROCESSING_TIME_MINUTES"
    )
    enable_file_compression: bool = Field(default=True, alias="ENABLE_FILE_COMPRESSION")

    temp_dir: str = Field(default="./temp", alias="TEMP_DIR")
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")

    deepgram_model: str = Field(default="nova-2", alias="DEEPGRAM_MODEL")
    deepgram_timeout_seconds: int = Field(
        default=3600, alias="DEEPGRAM_TIMEOUT_SECONDS"
    )
    download_stall_timeout_seconds: int = Field(
        default=180, alias="DOWNLOAD_STALL_TIMEOUT_SECONDS"
    )
    download_watchdog_interval_seconds: int = Field(
        default=10, alias="DOWNLOAD_WATCHDOG_INTERVAL_SECONDS"
    )

    enable_diarization: bool = Field(default=True, alias="ENABLE_DIARIZATION")
    enable_punctuation: bool = Field(default=True, alias="ENABLE_PUNCTUATION")
    enable_paragraphs: bool = Field(default=True, alias="ENABLE_PARAGRAPHS")
    enable_utterances: bool = Field(default=True, alias="ENABLE_UTTERANCES")
    enable_smart_format: bool = Field(default=True, alias="ENABLE_SMART_FORMAT")
    enable_profanity_filter: bool = Field(
        default=False, alias="ENABLE_PROFANITY_FILTER"
    )
    enable_redaction: bool = Field(default=False, alias="ENABLE_REDACTION")
    enable_filler_words: bool = Field(default=True, alias="ENABLE_FILLER_WORDS")

    gemini_model: str = Field(default="gemini-3-pro-preview", alias="GEMINI_MODEL")
    claude_model: str = Field(
        default="claude-sonnet-4-5-20250929", alias="CLAUDE_MODEL"
    )
    openai_model: str = Field(default="gpt-6.1-sol", alias="OPENAI_MODEL")
    openai_reasoning_effort: Literal["low", "medium", "high", "xhigh", "max"] = Field(
        default="low", alias="OPENAI_REASONING_EFFORT"
    )
    openai_timeout_seconds: float = Field(
        default=120.0, gt=0, le=3600, alias="OPENAI_TIMEOUT_SECONDS"
    )

    enable_streaming: bool = Field(default=True, alias="ENABLE_STREAMING")
    memory_limit_mb: int = Field(default=512, alias="MEMORY_LIMIT_MB")

    # RAG (Retrieval Augmented Generation) settings
    rag_db_path: str = Field(default="./temp/rag_indexing.sqlite3", alias="RAG_DB_PATH")
    rag_enable_default: bool = Field(default=False, alias="RAG_ENABLE_DEFAULT")
    rag_embedding_model: str = Field(
        default="text-embedding-004",
        alias="RAG_EMBEDDING_MODEL",
    )
    rag_chunk_size: int = Field(default=400, alias="RAG_CHUNK_SIZE")
    rag_chunk_overlap: int = Field(default=80, alias="RAG_CHUNK_OVERLAP")
    rag_retrieval_k: int = Field(default=12, alias="RAG_RETRIEVAL_K")
    rag_similarity_threshold: float = Field(
        default=0.7, alias="RAG_SIMILARITY_THRESHOLD"
    )

    # Zoom integration
    zoom_client_id: str = Field(default="", alias="ZOOM_CLIENT_ID")
    zoom_client_secret: str = Field(default="", alias="ZOOM_CLIENT_SECRET")
    zoom_redirect: str = Field(default="", alias="ZOOM_REDIRECT")
    zoom_webhook_secret: str = Field(default="", alias="ZOOM_WEBHOOK_SECRET")
    state_secret: str = Field(default="", alias="STATE_SECRET")
    backend_base_url: str = Field(default="", alias="BACKEND_BASE_URL")
    zoom_db_path: str = Field(
        default="./temp/zoom_integration.sqlite3", alias="ZOOM_DB_PATH"
    )

    # PostHog analytics
    posthog_api_key: str = Field(default="", alias="POSTHOG_API_KEY")
    posthog_host: str = Field(default="https://app.posthog.com", alias="POSTHOG_HOST")


def get_settings() -> Settings:
    """Get settings instance."""
    return Settings()
