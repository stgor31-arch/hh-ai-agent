import pytest
from pydantic import ValidationError

from app.config import Settings


def test_settings_reject_missing_session_key(monkeypatch):
    monkeypatch.delenv("SESSION_ENCRYPTION_KEYS", raising=False)
    with pytest.raises(ValidationError):
        Settings(
            database_url="postgresql+asyncpg://u:p@db/app",
            redis_url="redis://redis:6379/0",
            telegram_bot_token="1:secret",
            public_base_url="https://example.test",
        )


def test_settings_accept_versioned_keys():
    settings = Settings(
        database_url="postgresql+asyncpg://u:p@db/app",
        redis_url="redis://redis:6379/0",
        telegram_bot_token="1:secret",
        public_base_url="https://example.test",
        session_encryption_keys="v1:ZmFrZS1rZXktZm9yLXRlc3Rz",
    )
    assert settings.search_interval_seconds == 1800
    assert settings.default_timezone == "Europe/Moscow"
