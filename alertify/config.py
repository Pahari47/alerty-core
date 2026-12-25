"""One settings object for every service."""

from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url

_BACKEND_ROOT = Path(__file__).resolve().parents[1]


def _with_driver(url: str, drivername: str) -> str:
    return make_url(url).set(drivername=drivername).render_as_string(hide_password=False)


class Settings(BaseSettings):
    app_name: str = "Alerty API"
    environment: str = "development"
    cors_origins: list[str] = [
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    ]
    database_url: str = "postgresql+asyncpg://alertify:alertify@localhost:5432/alertify"
    # Empty means Redis is disabled. In-process limits and Postgres polling stay in use.
    # repr is off so a settings dump cannot print a password in the URL.
    redis_url: str = Field(default="", repr=False)
    # No default: a missing or short secret must fail at startup.
    auth_secret: str = Field(min_length=32)
    auth_cookie_name: str = "alertify_session"
    auth_token_ttl_seconds: int = Field(default=14 * 24 * 60 * 60, gt=0)
    google_client_id: str = ""
    # Unused. ID-token verification does not need a client secret.
    google_client_secret: str = ""
    ping_base_url: str = "http://localhost:8001"
    badge_base_url: str = "http://localhost:8000/badge"
    ping_rate_limit_per_minute: int = Field(default=60, gt=0)
    ping_rate_limit_burst: int = Field(default=10, gt=0)
    # Bytes kept from a POST ping body. The rest are dropped before decode.
    ping_body_limit_bytes: int = Field(default=102400, gt=0)
    worker_poll_seconds: int = Field(default=60, gt=0)
    # Empty host or from-address means email is not configured. The API still starts.
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    smtp_starttls: bool = True
    forwarder_poll_seconds: int = Field(default=15, gt=0)
    # Empty token means the Discord bot is not configured. The API still starts.
    # repr is off so a settings dump cannot print the bot token.
    discord_token: str = Field(default="", repr=False)
    discord_client_id: str = ""
    discord_redirect_uri: str = "http://localhost:8000/v1/discord/callback"
    # Empty client id or secret means Slack connect is not configured.
    # The signing secret is stored and unused. Alerty does not receive Slack requests.
    # repr is off so a settings dump cannot print the client secret or the signing secret.
    slack_client_id: str = ""
    slack_client_secret: str = Field(default="", repr=False)
    slack_signing_secret: str = Field(default="", repr=False)
    slack_redirect_uri: str = "http://localhost:8000/v1/slack/callback"
    frontend_origin: str = "http://localhost:3000"
    # Empty token means the Telegram bot is not configured. The API still starts.
    # repr is off so a settings dump cannot print the bot token or the webhook secret.
    telegram_bot_token: str = Field(default="", repr=False)
    telegram_bot_username: str = ""
    telegram_webhook_secret: str = Field(default="", repr=False)
    telegram_webhook_url: str = ""
    # Empty Dodo values leave the API running. Checkout then returns 400.
    # repr is off so a settings dump cannot print the API key or the webhook key.
    # Default is the test host. Only the test and live hosts are called.
    dodo_payments_api_key: str = Field(default="", repr=False)
    dodo_payments_webhook_key: str = Field(default="", repr=False)
    dodo_payments_base_url: str = "https://test.dodopayments.com"
    dodo_product_pro_monthly: str = ""
    dodo_product_pro_yearly: str = ""
    dodo_product_max_monthly: str = ""
    dodo_product_max_yearly: str = ""

    model_config = SettingsConfigDict(
        env_file=_BACKEND_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @field_validator("database_url")
    @classmethod
    def database_url_is_postgres(cls, value: str) -> str:
        if not make_url(value).drivername.startswith("postgresql"):
            raise ValueError("database_url must be a PostgreSQL URL")
        return value

    @property
    def async_database_url(self) -> str:
        return _with_driver(self.database_url, "postgresql+asyncpg")

    @property
    def alembic_database_url(self) -> str:
        return _with_driver(self.database_url, "postgresql+psycopg")


settings = Settings()
