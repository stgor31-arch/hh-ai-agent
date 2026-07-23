"""Validated configuration for the multi-user service."""

from functools import lru_cache
import re

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


_VERSIONED_KEY = re.compile(r"v[1-9][0-9]*:[A-Za-z0-9_-]+$")


class Settings(BaseSettings):
    """Configuration sourced exclusively from explicit environment variables."""

    model_config = SettingsConfigDict(
        env_prefix="", case_sensitive=True, validate_by_name=True
    )

    database_url: str = Field(validation_alias="DATABASE_URL")
    redis_url: str = Field(validation_alias="REDIS_URL")
    telegram_bot_token: str = Field(validation_alias="TG_BOT_TOKEN")
    public_base_url: str = Field(validation_alias="PUBLIC_BASE_URL")
    session_encryption_keys: str = Field(validation_alias="SESSION_ENCRYPTION_KEYS")
    search_interval_seconds: int = Field(
        1800, validation_alias="SEARCH_INTERVAL_SECONDS"
    )
    default_timezone: str = Field("Europe/Moscow", validation_alias="DEFAULT_TIMEZONE")
    max_active_profiles: int = Field(3, validation_alias="MAX_ACTIVE_PROFILES")
    trial_card_limit: int = Field(3, validation_alias="TRIAL_CARD_LIMIT")
    trial_response_limit: int = Field(3, validation_alias="TRIAL_RESPONSE_LIMIT")

    def __init__(self, **values):
        """Allow explicit field-name construction without adding env aliases."""

        aliases = {
            "database_url": "DATABASE_URL",
            "redis_url": "REDIS_URL",
            "telegram_bot_token": "TG_BOT_TOKEN",
            "public_base_url": "PUBLIC_BASE_URL",
            "session_encryption_keys": "SESSION_ENCRYPTION_KEYS",
            "search_interval_seconds": "SEARCH_INTERVAL_SECONDS",
            "default_timezone": "DEFAULT_TIMEZONE",
            "max_active_profiles": "MAX_ACTIVE_PROFILES",
            "trial_card_limit": "TRIAL_CARD_LIMIT",
            "trial_response_limit": "TRIAL_RESPONSE_LIMIT",
        }
        for field_name, alias in aliases.items():
            if field_name in values and alias not in values:
                values[alias] = values.pop(field_name)
        super().__init__(**values)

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
