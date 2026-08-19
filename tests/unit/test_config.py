import pytest
from pydantic import ValidationError

from app.config import Settings


IDENTITY_KEY = "v1:aWlpaWlpaWlpaWlpaWlpaWlpaWlpaWlpaWlpaWlpaWk"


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
        hh_identity_hmac_keys=IDENTITY_KEY,
        hh_identity_hmac_active_version="v1",
        subscription_price_stars=41,
        regular_price_stars=83,
    )
    assert settings.search_interval_seconds == 1800
    assert settings.default_timezone == "Europe/Moscow"
    assert settings.subscription_price_stars == 41
    assert settings.regular_price_stars == 83


def test_approved_stars_prices_are_valid():
    settings = Settings(
        database_url="postgresql+asyncpg://u:p@db/app",
        redis_url="redis://redis:6379/0",
        telegram_bot_token="1:secret",
        public_base_url="https://example.test",
        session_encryption_keys=(
            "v1:YWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWE"
        ),
        session_encryption_active_version="v1",
        hh_identity_hmac_keys=IDENTITY_KEY,
        hh_identity_hmac_active_version="v1",
        subscription_price_stars=100,
        regular_price_stars=200,
        trial_identity_retention_days=365,
    )

    assert settings.subscription_price_stars == 100
    assert settings.regular_price_stars == 200


def test_robokassa_defaults_fail_closed_in_production_mode():
    settings = Settings(
        database_url="postgresql+asyncpg://u:p@db/app",
        redis_url="redis://redis:6379/0",
        telegram_bot_token="1:secret",
        public_base_url="https://example.test",
        session_encryption_keys="v1:YWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWE",
        session_encryption_active_version="v1",
        hh_identity_hmac_keys=IDENTITY_KEY,
        hh_identity_hmac_active_version="v1",
        subscription_price_stars=41,
        regular_price_stars=83,
    )
    assert settings.robokassa_test_mode is False
    assert settings.robokassa_enabled is False


def test_trial_identity_retention_duration_has_no_silent_default(monkeypatch):
    monkeypatch.delenv("TRIAL_IDENTITY_RETENTION_DAYS", raising=False)

    with pytest.raises(
        ValidationError, match="TRIAL_IDENTITY_RETENTION_DAYS"
    ):
        Settings(
            database_url="postgresql+asyncpg://u:p@db/app",
            redis_url="redis://redis:6379/0",
            telegram_bot_token="1:secret",
            public_base_url="https://example.test",
            session_encryption_keys=(
                "v1:YWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWE"
            ),
            session_encryption_active_version="v1",
            hh_identity_hmac_keys=IDENTITY_KEY,
            hh_identity_hmac_active_version="v1",
            subscription_price_stars=41,
            regular_price_stars=83,
        )


def test_production_retention_requires_legal_approval_and_https_policy():
    common = dict(
        database_url="postgresql+asyncpg://u:p@db/app",
        redis_url="redis://redis:6379/0",
        telegram_bot_token="1:secret",
        public_base_url="https://service.example.ru",
        session_encryption_keys=(
            "v1:YWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWE"
        ),
        session_encryption_active_version="v1",
        hh_identity_hmac_keys=IDENTITY_KEY,
        hh_identity_hmac_active_version="v1",
        subscription_price_stars=41,
        regular_price_stars=83,
        trial_identity_retention_days=365,
    )
    with pytest.raises(ValidationError, match="retention legal review"):
        Settings(**common)
    with pytest.raises(ValidationError, match="retention policy URL"):
        Settings(
            **common,
            trial_identity_legal_reviewed=True,
            trial_identity_policy_url="http://service.example.ru/privacy",
        )
    with pytest.raises(ValidationError, match="retention policy URL"):
        Settings(
            **common,
            trial_identity_legal_reviewed=True,
            trial_identity_policy_url="https://example.invalid/privacy",
        )

    settings = Settings(
        **common,
        trial_identity_legal_reviewed=True,
        trial_identity_policy_url="https://service.example.ru/privacy",
    )
    assert settings.trial_identity_retention_days == 365


def test_enabling_production_robokassa_rejects_placeholder_configuration():
    with pytest.raises(ValidationError, match="production Robokassa credentials"):
        Settings(
            database_url="postgresql+asyncpg://u:p@db/app",
            redis_url="redis://redis:6379/0",
            telegram_bot_token="1:secret",
            public_base_url="https://example.test",
            session_encryption_keys="v1:YWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWE",
            session_encryption_active_version="v1",
            hh_identity_hmac_keys=IDENTITY_KEY,
            hh_identity_hmac_active_version="v1",
            subscription_price_stars=41,
            regular_price_stars=83,
            robokassa_enabled=True,
        )


def test_settings_require_explicit_independent_stars_quotes(monkeypatch):
    monkeypatch.delenv("SUBSCRIPTION_PRICE_STARS", raising=False)
    monkeypatch.delenv("REGULAR_PRICE_STARS", raising=False)
    with pytest.raises(ValidationError, match="SUBSCRIPTION_PRICE_STARS"):
        Settings(
            database_url="postgresql+asyncpg://u:p@db/app",
            redis_url="redis://redis:6379/0",
            telegram_bot_token="1:secret",
            public_base_url="https://example.test",
            session_encryption_keys=(
                "v1:YWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWE"
            ),
            session_encryption_active_version="v1",
            hh_identity_hmac_keys=IDENTITY_KEY,
            hh_identity_hmac_active_version="v1",
        )


def test_settings_require_dedicated_versioned_hh_identity_hmac_key(
    monkeypatch,
):
    monkeypatch.delenv("HH_IDENTITY_HMAC_KEYS", raising=False)
    monkeypatch.delenv("HH_IDENTITY_HMAC_ACTIVE_VERSION", raising=False)
    with pytest.raises(ValidationError, match="HH_IDENTITY_HMAC_KEYS"):
        Settings(
            database_url="postgresql+asyncpg://u:p@db/app",
            redis_url="redis://redis:6379/0",
            telegram_bot_token="1:secret",
            public_base_url="https://example.test",
            session_encryption_keys=(
                "v1:YWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWE"
            ),
            session_encryption_active_version="v1",
        )


def test_settings_parses_numeric_administrator_telegram_ids():
    settings = Settings(
        database_url="postgresql+asyncpg://u:p@db/app",
        redis_url="redis://redis:6379/0",
        telegram_bot_token="1:secret",
        public_base_url="https://example.test",
        session_encryption_keys="v1:YWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWE",
        session_encryption_active_version="v1",
        hh_identity_hmac_keys=IDENTITY_KEY,
        hh_identity_hmac_active_version="v1",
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
            hh_identity_hmac_keys=IDENTITY_KEY,
            hh_identity_hmac_active_version="v1",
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
    monkeypatch.setenv("HH_IDENTITY_HMAC_KEYS", IDENTITY_KEY)
    monkeypatch.setenv("HH_IDENTITY_HMAC_ACTIVE_VERSION", "v1")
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
            hh_identity_hmac_keys=IDENTITY_KEY,
            hh_identity_hmac_active_version="v1",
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
            hh_identity_hmac_keys=IDENTITY_KEY,
            hh_identity_hmac_active_version="v1",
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
    monkeypatch.setenv("HH_IDENTITY_HMAC_KEYS", IDENTITY_KEY)
    monkeypatch.setenv("HH_IDENTITY_HMAC_ACTIVE_VERSION", "v1")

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
    monkeypatch.setenv("HH_IDENTITY_HMAC_KEYS", IDENTITY_KEY)
    monkeypatch.setenv("HH_IDENTITY_HMAC_ACTIVE_VERSION", "v1")

    with pytest.raises(ValidationError):
        Settings()


def test_hh_auth_configuration_is_fail_closed_and_bounded():
    settings = Settings(
        database_url="postgresql+asyncpg://u:p@db/app",
        redis_url="redis://redis:6379/0",
        telegram_bot_token="1:secret",
        public_base_url="https://example.test",
        session_encryption_keys="v1:YWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWE",
        session_encryption_active_version="v1",
        hh_identity_hmac_keys=IDENTITY_KEY,
        hh_identity_hmac_active_version="v1",
        hh_auth_enabled=True,
        hh_display_orchestrator_url="http://127.0.0.1:8099",
        hh_display_public_base_url="https://display.example.test",
        hh_display_orchestrator_token="x" * 32,
        hh_auth_max_global_sessions=4,
        hh_auth_max_sessions_per_user=1,
        hh_login_token_retention_seconds=86400,
    )

    assert settings.hh_auth_max_global_sessions == 4
    assert settings.hh_auth_max_sessions_per_user == 1
    assert settings.hh_login_token_retention_seconds == 86400


def test_enabled_hh_auth_rejects_public_or_credentialed_orchestrator_and_unsafe_display():
    common = dict(
        database_url="postgresql+asyncpg://u:p@db/app",
        redis_url="redis://redis:6379/0",
        telegram_bot_token="1:secret",
        public_base_url="https://example.test",
        session_encryption_keys="v1:YWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWE",
        session_encryption_active_version="v1",
        hh_identity_hmac_keys=IDENTITY_KEY,
        hh_identity_hmac_active_version="v1",
        hh_auth_enabled=True,
        hh_display_orchestrator_token="x" * 32,
    )
    with pytest.raises(ValidationError):
        Settings(
            **common,
            hh_display_orchestrator_url="http://public.example.test",
            hh_display_public_base_url="https://display.example.test",
        )
    with pytest.raises(ValidationError):
        Settings(
            **common,
            hh_display_orchestrator_url="http://user:pass@127.0.0.1:8099",
            hh_display_public_base_url="https://display.example.test/path",
        )
    with pytest.raises(ValidationError, match="per-user"):
        Settings(
            **common,
            hh_display_orchestrator_url="http://127.0.0.1:8099",
            hh_display_public_base_url="https://display.example.test",
            hh_auth_max_global_sessions=1,
            hh_auth_max_sessions_per_user=2,
        )
    with pytest.raises(ValidationError, match="distinct"):
        Settings(
            **{**common, "public_base_url": "https://same.example.test"},
            hh_display_orchestrator_url="http://127.0.0.1:8099",
            hh_display_public_base_url="https://same.example.test",
        )
