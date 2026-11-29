"""Settings from environment variables (and .env when present)."""
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://kavya:kavya@localhost:5432/kavya"
    secret_key: str = "change-me"
    public_url: str = "http://localhost:8000"

    # LLM (OpenAI-compatible chat completions with tool calling)
    llm_base_url: str = "https://api.deepseek.com/v1"
    llm_api_key: str = ""
    llm_model: str = "deepseek-chat"
    llm_timeout: float = 60.0

    # Embeddings (OpenAI-compatible); empty model = keyword search fallback
    embed_base_url: str = ""
    embed_api_key: str = ""
    embed_model: str = ""
    embed_dim: int = 1536

    # WhatsApp Cloud API (app-level)
    wa_verify_token: str = ""
    wa_app_secret: str = ""
    wa_api_version: str = "v21.0"
    wa_graph_url: str = "https://graph.facebook.com"

    # Razorpay
    razorpay_key_id: str = ""
    razorpay_key_secret: str = ""
    razorpay_webhook_secret: str = ""

    # Free alternative to Razorpay: send a UPI QR code; staff confirm with "Mark paid".
    # Per-client values in Settings override these.
    upi_id: str = ""      # e.g. yourname@okaxis
    upi_name: str = ""    # payee name shown in UPI apps

    google_service_account_file: str = ""

    # Storage
    media_dir: str = "/data/media"      # served publicly at /media (quotes, brochures)
    private_dir: str = "/data/private"  # KYC documents, models; never served directly

    # Worker
    worker_poll_seconds: float = 1.0
    broadcast_batch_size: int = 20      # messages per batch
    broadcast_batch_interval: float = 2.0  # seconds between batches (≈10 msg/s)
    timezone: str = "Asia/Kolkata"

    # Login
    session_max_age: int = 60 * 60 * 12
    login_max_attempts: int = 10
    login_window_seconds: int = 900

    seed_admin_email: str = "admin@demo.local"
    seed_admin_password: str = ""


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
