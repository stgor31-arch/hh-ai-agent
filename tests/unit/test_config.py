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


def test_settings_reads_telegram_token_from_tg_bot_token_environment(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://u:p@db/app")
    monkeypatch.setenv("REDIS_URL", "redis://redis:6379/0")
    monkeypatch.setenv("TG_BOT_TOKEN", "1:secret")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://example.test")
    monkeypatch.setenv("SESSION_ENCRYPTION_KEYS", "v1:ZmFrZS1rZXktZm9yLXRlc3Rz")

    assert Settings().telegram_bot_token == "1:secret"


def test_settings_rejects_legacy_telegram_bot_token_environment(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://u:p@db/app")
    monkeypatch.setenv("REDIS_URL", "redis://redis:6379/0")
    monkeypatch.delenv("TG_BOT_TOKEN", raising=False)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "1:secret")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://example.test")
    monkeypatch.setenv("SESSION_ENCRYPTION_KEYS", "v1:ZmFrZS1rZXktZm9yLXRlc3Rz")

    with pytest.raises(ValidationError):
        Settings()
