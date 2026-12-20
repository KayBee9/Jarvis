from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    anthropic_api_key: str | None = None
    anthropic_model: str = "claude-sonnet-4-6"
    database_url: str | None = None
    frontend_origin: str = "http://localhost:3000"
    embedding_provider: str = "local"
    embedding_model: str = "all-MiniLM-L6-v2"
    piper_model_path: str = "models/piper/en_US-amy-medium.onnx"
    whisper_model: str = "base"
    llm_provider: str = "ollama"
    ollama_model: str = "llama3.2:3b"
    ollama_base_url: str = "http://localhost:11434"
    memory_llm_model: str = "llama3.2:3b" #"qwen2.5:14b"
    consolidation_interval: int = 5
    google_client_id: str | None = None
    google_client_secret: str | None = None
    google_refresh_token: str | None = None
    google_calendar_id: str | None = None




    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")


@lru_cache
def get_settings() -> Settings:
    return Settings()
