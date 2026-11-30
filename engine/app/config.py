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
    bakeoff_models: str = ""                         # extra models the bake-off may try, comma separated
    model_embed: str = "gemini-embedding-001"
    gateway_log_strict: bool = False
    signoff_required: bool = True
    app_env: str = "dev"                            # production: the gateway refuses to start with a non-India model endpoint
    vertex_project: str | None = None               # MODEL_PROVIDER=vertex: Gemini on Vertex AI in India
    vertex_location: str = "asia-south1"            # Mumbai
    model_fallback_provider: str | None = None      # used after 5 consecutive failures of the main provider
    model_prices_inr: str = "{}"                    # {"model": [input ₹/1M tokens, output ₹/1M tokens]}, from the provider's price list
    prompt_versions: str = "{}"                     # {"purpose": "v2"}; default is the highest version file
    # WhatsApp (Meta Cloud API, one shared number). Values from the Meta app: WhatsApp > API setup.
    whatsapp_token: str | None = None               # system-user access token
    whatsapp_app_secret: str | None = None          # signs incoming webhooks (X-Hub-Signature-256)
    whatsapp_phone_number_id: str | None = None
    whatsapp_verify_token: str | None = None        # any secret string; entered again in Meta's webhook settings
    whatsapp_api_base: str = "https://graph.facebook.com/v21.0"   # set the Graph API version your Meta app uses
    card_secret: str | None = None                  # signs claim-card links; a long random string
    public_base_url: str = "http://localhost:8080"  # where claim-card links point (the engine's public address)
    ai_cache: bool = True                           # reuse a response for an identical request (never with the fake provider)                   # filing needs a named sign-off on the exact claim version                # true = a failed model_calls insert raises


@lru_cache
def get_settings() -> Settings:
    return Settings()
