"""Validated configuration for the multi-user service."""

from functools import lru_cache
import re

from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


_VERSIONED_KEY = re.compile(r"v[1-9][0-9]*:[A-Za-z0-9_-]+$")


class Settings(BaseSettings):
    """Configuration sourced exclusively from explicit environment variables."""

    model_config = SettingsConfigDict(env_prefix="", case_sensitive=False)

    database_url: str
    redis_url: str
    telegram_bot_token: str = Field(
        validation_alias=AliasChoices(
            "TG_BOT_TOKEN", "TELEGRAM_BOT_TOKEN", "telegram_bot_token"
        )
    )
    public_base_url: str
    session_encryption_keys: str
    search_interval_seconds: int = 1800
    default_timezone: str = "Europe/Moscow"
    max_active_profiles: int = 3
    trial_card_limit: int = 3
    trial_response_limit: int = 3

    @field_validator("session_encryption_keys")
    @classmethod
    def validate_versioned_session_keys(cls, value: str) -> str:
        if not value or any(
            _VERSIONED_KEY.fullmatch(key) is None for key in value.split(",")
        ):
            raise ValueError("SESSION_ENCRYPTION_KEYS must contain versioned keys")
        return value


@lru_cache
def get_settings() -> Settings:
    """Return the process-wide validated settings instance."""

    return Settings()
