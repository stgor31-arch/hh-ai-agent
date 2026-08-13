import io
import json
import logging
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
from app.observability import RedactingJsonFormatter, redact_sensitive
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


def _secret_file(directory, name, value):
    path = directory / name
    if path.exists():
        path.chmod(0o600)
    path.write_text(value, encoding="utf-8")
    path.chmod(0o400)
    return str(path)


def _settings(secret_dir=None, **overrides):
    values = {
        "redis_url": "redis://redis:6379/0",
        "public_base_url": "https://service.acme.ru",
        "session_encryption_active_version": "v1",
        "hh_identity_hmac_active_version": "v1",
        "subscription_price_stars": 41,
        "regular_price_stars": 83,
        "trial_identity_retention_days": 365,
        "trial_identity_legal_reviewed": True,
        "trial_identity_policy_url": "https://service.acme.ru/privacy",
        "environment": "production",
        "billing_offer_url": "https://service.acme.ru/offer",
        "billing_refund_url": "https://service.acme.ru/refund",
        "billing_privacy_url": "https://service.acme.ru/privacy",
        "operator_name": "ИП Иванов Иван Иванович",
        "operator_inn": "123456789012",
        "backup_enabled": True,
        "backup_restore_verified": True,
        "encryption_key_rotation_confirmed": True,
        "secure_cookies": True,
        "tls_enabled": True,
        "trusted_proxy_cidrs": "172.20.0.0/24",
    }
    if secret_dir is None:
        values.update(
            {
                "database_url": "postgresql+asyncpg://u:p@db/app",
                "telegram_bot_token": "1:secret",
                "session_encryption_keys": SESSION_KEY,
                "hh_identity_hmac_keys": IDENTITY_KEY,
                "internal_health_token": "h" * 32,
            }
        )
    else:
        values.update(
            {
                "database_url_file": _secret_file(
                    secret_dir, "database_url", "postgresql+asyncpg://u:p@db/app"
                ),
                "telegram_bot_token_file": _secret_file(
                    secret_dir, "telegram_token", "1:secret"
                ),
                "session_encryption_keys_file": _secret_file(
                    secret_dir, "session_keys", SESSION_KEY
                ),
                "hh_identity_hmac_keys_file": _secret_file(
                    secret_dir, "identity_keys", IDENTITY_KEY
                ),
                "internal_health_token_file": _secret_file(
                    secret_dir, "health_token", "h" * 32
                ),
            }
        )
    values.update(overrides)
    return Settings(**values)


def test_public_health_is_minimal_and_internal_health_requires_token(
    monkeypatch, tmp_path
):
    redis = AsyncMock()
    redis.get.side_effect = [b"ok"] * 8
    monkeypatch.setattr(web_app, "engine", _Engine())
    monkeypatch.setattr(web_app.Redis, "from_url", lambda url: redis)
    app = web_app.create_app(settings_override=_settings(tmp_path))

    public = TestClient(app).get("/health")
    unauthorized = TestClient(app).get("/internal/health")
    internal = TestClient(app).get(
        "/internal/health", headers={"X-Internal-Health-Token": "h" * 32}
    )

    assert public.status_code == 200
    assert public.json() == {"ok": True}
    assert unauthorized.status_code == 403
    assert internal.status_code == 200
    assert internal.json() == {
        "ok": True,
        "database": "ok",
        "redis": "ok",
        "workers": {
            "bot": "ok",
            "scheduler": "ok",
            "search-worker": "ok",
            "submission-worker": "ok",
        },
    }


def test_health_fails_closed_when_a_worker_heartbeat_is_missing(
    monkeypatch, tmp_path
):
    redis = AsyncMock()
    redis.get.side_effect = [b"ok", None, b"ok", b"ok"]
    monkeypatch.setattr(web_app, "engine", _Engine())
    monkeypatch.setattr(web_app.Redis, "from_url", lambda url: redis)

    response = TestClient(web_app.create_app(settings_override=_settings(tmp_path))).get(
        "/health"
    )

    assert response.status_code == 503
    assert response.json() == {"ok": False}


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


def test_logging_formatter_redacts_emitted_nested_data_and_exception_message():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(RedactingJsonFormatter())
    logger = logging.getLogger("test.secure.logging")
    logger.handlers[:] = [handler]
    logger.propagate = False
    logger.setLevel(logging.INFO)

    try:
        raise RuntimeError("password=do-not-log")
    except RuntimeError:
        logger.exception(
            "worker_failed",
            extra={
                "event_data": {
                    "resume": "private",
                    "nested": [{"authorization": "Bearer secret"}],
                    "safe_code": "model_timeout",
                }
            },
        )

    emitted = json.loads(stream.getvalue())
    serialized = json.dumps(emitted)
    assert "private" not in serialized
    assert "Bearer secret" not in serialized
    assert "do-not-log" not in serialized
    assert emitted["event_data"]["safe_code"] == "model_timeout"
    assert emitted["exception"] == {"type": "RuntimeError"}


def test_production_reads_core_secrets_only_from_read_only_owned_files(tmp_path):
    settings = _settings(tmp_path)

    assert settings.database_url == "postgresql+asyncpg://u:p@db/app"
    assert settings.telegram_bot_token == "1:secret"
    assert settings.internal_health_token == "h" * 32

    token_path = Path(tmp_path / "writable_token")
    token_path.write_text("1:secret")
    token_path.chmod(0o600)
    with pytest.raises(ValueError, match="read-only"):
        _settings(tmp_path, telegram_bot_token_file=str(token_path))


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
def test_production_configuration_fails_closed(tmp_path, overrides, message):
    with pytest.raises(ValidationError, match=message):
        _settings(tmp_path, **overrides)


@pytest.mark.parametrize(
    "field",
    [
        "billing_offer_url",
        "billing_refund_url",
        "billing_privacy_url",
        "trial_identity_policy_url",
    ],
)
@pytest.mark.parametrize(
    "url",
    [
        "https://localhost/document",
        "https://127.0.0.1/document",
        "https://10.1.2.3/document",
        "https://user:pass@legal.example.ru/document",
        "https://legal.example.ru/document#fragment",
        "https://legal.acme.ru/change_me",
        "https://legal.acme.ru/%63hange%5Fme",
        "https://legal.acme.ru/%25252563hange%2525255Fme",
        "https://legal.acme.ru/document?version=placeholder",
        "https://legal.acme.ru/document?version=%63hangeme",
        "https://legal.acme.ru/example/offer",
        "https://legal.acme.ru/document?value=%25",
        "https://legal.acme.ru/document?value=%ZZ",
    ],
)
def test_production_rejects_non_public_or_credentialed_legal_urls(
    tmp_path, field, url
):
    with pytest.raises(ValidationError, match="legal URLs"):
        _settings(tmp_path, **{field: url})


def test_production_allows_legitimate_domain_containing_example_substring(
    tmp_path
):
    settings = _settings(
        tmp_path,
        billing_offer_url="https://myexamplebusiness.ru/legal/offer?version=2",
    )

    assert settings.billing_offer_url.endswith("?version=2")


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
