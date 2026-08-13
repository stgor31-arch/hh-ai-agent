import os
from unittest.mock import AsyncMock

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

from fastapi.testclient import TestClient

from app.web import app as web_app


class _Connection:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        return False

    execute = AsyncMock()


class _Engine:
    def __init__(self):
        self.connection = _Connection()

    def connect(self):
        return self.connection


def test_health_reports_database_and_redis_status(monkeypatch):
    engine = _Engine()
    redis = AsyncMock()
    monkeypatch.setattr(web_app, "engine", engine)
    monkeypatch.setattr(web_app.Redis, "from_url", lambda url: redis)

    response = TestClient(web_app.create_app()).get("/health")

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    engine.connection.execute.assert_awaited_once()
    redis.ping.assert_awaited_once()
    redis.aclose.assert_awaited_once()


def test_health_closes_redis_when_ping_fails(monkeypatch):
    engine = _Engine()
    redis = AsyncMock()
    redis.ping.side_effect = RuntimeError("Redis unavailable")
    monkeypatch.setattr(web_app, "engine", engine)
    monkeypatch.setattr(web_app.Redis, "from_url", lambda url: redis)

    response = TestClient(web_app.create_app(), raise_server_exceptions=False).get(
        "/health"
    )

    assert response.status_code == 503
    assert response.json() == {"ok": False}
    redis.ping.assert_awaited_once()
    redis.aclose.assert_awaited_once()


def test_create_app_mounts_hh_authorization_routes_when_service_is_injected():
    app = web_app.create_app(hh_sessions=object())

    paths = {route.path for route in app.routes}
    assert {"/hh/auth", "/hh/auth/exchange", "/hh/auth/complete"} <= paths
