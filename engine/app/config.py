from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", protected_namespaces=())

    supabase_url: str                       # https://<ref>.supabase.co
    database_url: str                       # Supabase "Session pooler" connection string
    supabase_jwt_secret: str | None = None  # only for legacy HS256 projects; else JWKS is used
    cors_origins: str = "http://localhost:5173"
    supabase_service_role_key: str | None = None   # server only; enables Supabase Storage
    local_storage_dir: str = "./.storage"           # dev fallback when no service key
    nhcx_enabled: bool = False                      # NHCX channel (settings for it: AETERNIX_* env, see nhcx/aeternix-core)

    # model gateway (engine/app/gateway.py). "fake" = offline and deterministic; "gemini" = Google AI Studio.
    # AI Studio is for demo data only; before real patients move to Vertex AI in an Indian region.
    model_provider: str = "fake"
    gemini_api_key: str | None = None
    model_small: str = "gemini-3.5-flash-lite"      # AI Studio retired 2.5 for new accounts (Nov 2026); override by env
    model_mid: str = "gemini-3.5-flash"
    model_large: str = "gemini-3.1-pro-preview"
    model_embed: str = "gemini-embedding-001"
    gateway_log_strict: bool = False
    signoff_required: bool = True                   # filing needs a named sign-off on the exact claim version                # true = a failed model_calls insert raises


@lru_cache
def get_settings() -> Settings:
    return Settings()
