import os
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://u:p@db/app")
os.environ.setdefault("REDIS_URL", "redis://redis:6379/0")
os.environ.setdefault("TG_BOT_TOKEN", "1:secret")
os.environ.setdefault("PUBLIC_BASE_URL", "https://example.test")
os.environ.setdefault(
    "SESSION_ENCRYPTION_KEYS",
    "v1:YWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWE",
)
os.environ.setdefault("SESSION_ENCRYPTION_ACTIVE_VERSION", "v1")
os.environ.setdefault(
    "HH_IDENTITY_HMAC_KEYS",
    "v1:aWlpaWlpaWlpaWlpaWlpaWlpaWlpaWlpaWlpaWlpaWk",
)
os.environ.setdefault("HH_IDENTITY_HMAC_ACTIVE_VERSION", "v1")
os.environ.setdefault("TRIAL_IDENTITY_RETENTION_DAYS", "365")
os.environ.setdefault("SUBSCRIPTION_PRICE_STARS", "41")
os.environ.setdefault("REGULAR_PRICE_STARS", "83")

from app.config import Settings
from app.observability import redact_sensitive
from app.web import app as web_app


IDENTITY_KEY = "v1:aWlpaWlpaWlpaWlpaWlpaWlpaWlpaWlpaWlpaWlpaWk"
SESSION_KEY = "v1:YWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWE"


class _Connection:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        return False

    execute = AsyncMock()


class _Engine:
    def connect(self):
        return _Connection()


def _settings(**overrides):
    values = {
        "database_url": "postgresql+asyncpg://u:p@db/app",
        "redis_url": "redis://redis:6379/0",
        "telegram_bot_token": "1:secret",
        "public_base_url": "https://service.example.ru",
        "session_encryption_keys": SESSION_KEY,
        "session_encryption_active_version": "v1",
        "hh_identity_hmac_keys": IDENTITY_KEY,
        "hh_identity_hmac_active_version": "v1",
        "subscription_price_stars": 41,
        "regular_price_stars": 83,
        "trial_identity_retention_days": 365,
        "trial_identity_legal_reviewed": True,
        "trial_identity_policy_url": "https://service.example.ru/privacy",
        "environment": "production",
        "billing_offer_url": "https://service.example.ru/offer",
        "billing_refund_url": "https://service.example.ru/refund",
        "billing_privacy_url": "https://service.example.ru/privacy",
        "operator_name": "ИП Иванов Иван Иванович",
        "operator_inn": "123456789012",
        "backup_enabled": True,
        "backup_restore_verified": True,
        "encryption_key_rotation_confirmed": True,
        "secure_cookies": True,
        "tls_enabled": True,
        "trusted_proxy_cidrs": "172.20.0.0/24",
        "secrets_files_read_only": True,
    }
    values.update(overrides)
    return Settings(**values)


def test_health_requires_database_redis_and_all_fresh_worker_heartbeats(monkeypatch):
    redis = AsyncMock()
    redis.get.side_effect = [b"ok", b"ok", b"ok", b"ok"]
    monkeypatch.setattr(web_app, "engine", _Engine())
    monkeypatch.setattr(web_app.Redis, "from_url", lambda url: redis)

    response = TestClient(web_app.create_app(settings_override=_settings())).get(
        "/health"
    )

    assert response.status_code == 200
    assert response.json() == {
        "ok": True,
        "database": "ok",
        "redis": "ok",
        "workers": {
            "scheduler": "ok",
            "search-worker": "ok",
            "submission-worker": "ok",
            "ai-worker": "ok",
        },
    }


def test_health_fails_closed_when_a_worker_heartbeat_is_missing(monkeypatch):
    redis = AsyncMock()
    redis.get.side_effect = [b"ok", None, b"ok", b"ok"]
    monkeypatch.setattr(web_app, "engine", _Engine())
    monkeypatch.setattr(web_app.Redis, "from_url", lambda url: redis)

    response = TestClient(web_app.create_app(settings_override=_settings())).get(
        "/health"
    )

    assert response.status_code == 503
    assert response.json()["workers"]["search-worker"] == "stale"
    assert response.json()["ok"] is False


def test_recursive_redaction_covers_nested_lists_and_exception_metadata():
    event = {
        "authorization": "Bearer abc",
        "nested": [
            {"resume_text": "private CV"},
            {
                "exception": {
                    "type": "Failure",
                    "password": "secret",
                    "message": "safe error code",
                }
            },
        ],
        "storage-state": {"cookies": [{"value": "session"}]},
        "payment_signature": "signed",
        "result": "safe",
    }

    assert redact_sensitive(event) == {
        "authorization": "[REDACTED]",
        "nested": [
            {"resume_text": "[REDACTED]"},
            {
                "exception": {
                    "type": "Failure",
                    "password": "[REDACTED]",
                    "message": "safe error code",
                }
            },
        ],
        "storage-state": "[REDACTED]",
        "payment_signature": "[REDACTED]",
        "result": "safe",
    }


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"public_base_url": "http://service.example.ru"}, "HTTPS"),
        ({"backup_enabled": False}, "backups"),
        ({"backup_restore_verified": False}, "backup restore"),
        ({"encryption_key_rotation_confirmed": False}, "key rotation"),
        ({"trial_identity_legal_reviewed": False}, "retention legal review"),
        ({"secure_cookies": False}, "secure cookies"),
        ({"tls_enabled": False}, "TLS"),
        ({"trusted_proxy_cidrs": ""}, "trusted proxies"),
        ({"trusted_proxy_cidrs": "0.0.0.0/0"}, "trusted proxies"),
        ({"secrets_files_read_only": False}, "secret files"),
        ({"operator_name": "placeholder"}, "operator"),
        ({"operator_inn": "not-an-inn"}, "operator"),
        ({"billing_offer_url": "https://example.invalid/offer"}, "legal URLs"),
        ({"robokassa_test_mode": True}, "test payment"),
        (
            {"public_base_url": "https://user:pass@service.example.ru"},
            "PUBLIC_BASE_URL",
        ),
    ],
)
def test_production_configuration_fails_closed(overrides, message):
    with pytest.raises(ValidationError, match=message):
        _settings(**overrides)


def test_secret_and_generated_artifact_paths_are_ignored():
    repo_root = Path(__file__).resolve().parents[2]
    paths = (
        ".env",
        "state.json",
        "backups/test.dump",
        "backups/test.dump.age",
        "private/age.key",
        "browser-data/profile/Default/Cookies",
    )
    result = subprocess.run(
        ["git", "check-ignore", "--stdin"],
        cwd=repo_root,
        input="\n".join(paths),
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0
    assert tuple(result.stdout.splitlines()) == paths
