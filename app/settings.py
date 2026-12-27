from functools import lru_cache
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_env: str = "development"
    app_base_url: str = "http://localhost:8000"
    enable_eval_hooks: bool = True

    database_url: str = "sqlite+aiosqlite:///./dellivery_ndr.db"

    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_fallback_models: str = "gemini-3.1-flash-lite,gemini-3.5-flash"
    gemini_input_inr_per_1m: float = 25.5
    gemini_output_inr_per_1m: float = 212.5

    tms_base_url: str = "https://em6eedf3kv.ap-south-1.awsapprunner.com"
    tms_fallback_base_url: str = ""
    tms_default_api_key: str = ""
    tms_rate_limit_per_min: int = 27
    tms_max_retries: int = 6

    enable_background_workers: bool = True
    enable_auto_poll: bool = False
    poll_start_batch_size: int = 5
    poll_interval_seconds: int = 60
    reminder_delay_seconds: int = 1800
    escalation_delay_seconds: int = 3600

    brands_config_path: str = "config/brands.yaml"

    @property
    def async_database_url(self) -> str:
        """Normalize Render/Neon Postgres URLs for asyncpg and preserve SQLite URLs."""
        url = self.database_url.strip()
        if url.startswith("postgres://"):
            url = "postgresql+asyncpg://" + url[len("postgres://") :]
        elif url.startswith("postgresql://") and "+asyncpg" not in url:
            url = "postgresql+asyncpg://" + url[len("postgresql://") :]

        # asyncpg does not accept libpq's ?sslmode=... or ?channel_binding=... query params directly
        if url.startswith("postgresql+asyncpg://") and (
            "sslmode=" in url or "channel_binding=" in url
        ):
            parts = urlsplit(url)
            filtered_qs = [
                (k, v)
                for k, v in parse_qsl(parts.query, keep_blank_values=True)
                if k.lower() not in {"sslmode", "channel_binding"}
            ]
            url = urlunsplit(parts._replace(query=urlencode(filtered_qs)))
        return url

    @property
    def postgres_requires_ssl(self) -> bool:
        raw = self.database_url.lower()
        return raw.startswith(("postgres://", "postgresql://", "postgresql+asyncpg://")) and (
            "sslmode=require" in raw or "ssl=true" in raw
        )

    @property
    def is_sqlite(self) -> bool:
        return self.async_database_url.startswith("sqlite")

    @property
    def gemini_model_chain(self) -> list[str]:
        """Return ordered, deduplicated Gemini model chain [primary, *fallbacks]."""
        raw_items = [self.gemini_model, *self.gemini_fallback_models.split(",")]
        chain: list[str] = []
        seen: set[str] = set()
        for item in raw_items:
            name = item.strip()
            if name and name not in seen:
                seen.add(name)
                chain.append(name)
        return chain


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
