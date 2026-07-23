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
        session_encryption_keys="v1:YWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWE",
        session_encryption_active_version="v1",
    )
    assert settings.search_interval_seconds == 1800
    assert settings.default_timezone == "Europe/Moscow"


def test_settings_parses_numeric_administrator_telegram_ids():
    settings = Settings(
        database_url="postgresql+asyncpg://u:p@db/app",
        redis_url="redis://redis:6379/0",
        telegram_bot_token="1:secret",
        public_base_url="https://example.test",
        session_encryption_keys="v1:YWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWE",
        session_encryption_active_version="v1",
        administrator_telegram_ids="101, 202",
    )

    assert settings.administrator_telegram_ids == (101, 202)


def test_settings_rejects_non_numeric_administrator_telegram_ids():
    with pytest.raises(ValidationError, match="numeric"):
        Settings(
            database_url="postgresql+asyncpg://u:p@db/app",
            redis_url="redis://redis:6379/0",
            telegram_bot_token="1:secret",
            public_base_url="https://example.test",
            session_encryption_keys="v1:YWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWE",
            session_encryption_active_version="v1",
            administrator_telegram_ids="101, not-a-number",
        )


def test_settings_reads_administrator_allowlist_from_environment(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://u:p@db/app")
    monkeypatch.setenv("REDIS_URL", "redis://redis:6379/0")
    monkeypatch.setenv("TG_BOT_TOKEN", "1:secret")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://example.test")
    monkeypatch.setenv(
        "SESSION_ENCRYPTION_KEYS",
        "v1:YWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWE",
    )
    monkeypatch.setenv("SESSION_ENCRYPTION_ACTIVE_VERSION", "v1")
    monkeypatch.setenv("ADMIN_TELEGRAM_IDS", "303,404")

    assert Settings().administrator_telegram_ids == (303, 404)


def test_settings_eagerly_rejects_any_invalid_encryption_key():
    with pytest.raises(ValidationError, match="32 bytes"):
        Settings(
            database_url="postgresql+asyncpg://u:p@db/app",
            redis_url="redis://redis:6379/0",
            telegram_bot_token="1:secret",
            public_base_url="https://example.test",
            session_encryption_keys=(
                "v1:YWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWE,"
                "v2:c2hvcnQ"
            ),
            session_encryption_active_version="v1",
        )


def test_settings_requires_active_encryption_version_to_exist():
    with pytest.raises(ValidationError, match="active"):
        Settings(
            database_url="postgresql+asyncpg://u:p@db/app",
            redis_url="redis://redis:6379/0",
            telegram_bot_token="1:secret",
            public_base_url="https://example.test",
            session_encryption_keys=(
                "v1:YWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWE"
            ),
            session_encryption_active_version="v2",
        )


def test_settings_reads_telegram_token_from_tg_bot_token_environment(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://u:p@db/app")
    monkeypatch.setenv("REDIS_URL", "redis://redis:6379/0")
    monkeypatch.setenv("TG_BOT_TOKEN", "1:secret")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://example.test")
    monkeypatch.setenv(
        "SESSION_ENCRYPTION_KEYS",
        "v1:YWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWE",
    )
    monkeypatch.setenv("SESSION_ENCRYPTION_ACTIVE_VERSION", "v1")

    assert Settings().telegram_bot_token == "1:secret"


def test_settings_rejects_legacy_telegram_bot_token_environment(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://u:p@db/app")
    monkeypatch.setenv("REDIS_URL", "redis://redis:6379/0")
    monkeypatch.delenv("TG_BOT_TOKEN", raising=False)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "1:secret")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://example.test")
    monkeypatch.setenv(
        "SESSION_ENCRYPTION_KEYS",
        "v1:YWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWE",
    )
    monkeypatch.setenv("SESSION_ENCRYPTION_ACTIVE_VERSION", "v1")

    with pytest.raises(ValidationError):
        Settings()
