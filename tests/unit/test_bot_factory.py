import os
from types import SimpleNamespace

import pytest
import httpx

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://u:p@db/app")
os.environ.setdefault("REDIS_URL", "redis://redis:6379/0")
os.environ.setdefault("TG_BOT_TOKEN", "1:secret")
os.environ.setdefault("PUBLIC_BASE_URL", "https://example.test")
os.environ.setdefault(
    "SESSION_ENCRYPTION_KEYS", "v1:YWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWE"
)
os.environ.setdefault("SESSION_ENCRYPTION_ACTIVE_VERSION", "v1")
os.environ.setdefault(
    "HH_IDENTITY_HMAC_KEYS", "v1:aWlpaWlpaWlpaWlpaWlpaWlpaWlpaWlpaWlpaWlpaWk"
)
os.environ.setdefault("HH_IDENTITY_HMAC_ACTIVE_VERSION", "v1")

import app.bot.factory as bot_factory
from aiogram import Bot
from aiogram.types import Message
from app.services.profile_editor import HHAreaResolver
import app.services.hh_display as hh_display


def test_aiogram_runtime_supports_stars_refund_updates():
    assert callable(getattr(Bot, "refund_star_payment", None))
    assert "refunded_payment" in Message.model_fields


@pytest.mark.asyncio
async def test_dispatcher_injects_configured_administrator_allowlist(monkeypatch):
    captured = {}

    class CapturingRepository:
        def __init__(self, session_factory, *, administrator_telegram_ids):
            captured["session_factory"] = session_factory
            captured["administrator_telegram_ids"] = administrator_telegram_ids

    monkeypatch.setattr(
        bot_factory,
        "get_settings",
        lambda: SimpleNamespace(
            administrator_telegram_ids=(501, 502),
            max_active_profiles=3,
            subscription_price_stars=41,
            regular_price_stars=83,
            hh_identity_hmac_keys=(
                "v1:aWlpaWlpaWlpaWlpaWlpaWlpaWlpaWlpaWlpaWlpaWk"
            ),
            hh_identity_hmac_active_version="v1",
            trial_identity_retention_days=365,
        ),
    )
    monkeypatch.setattr(bot_factory, "UsersRepository", CapturingRepository)

    bot_factory.create_dispatcher()

    assert captured["session_factory"] is bot_factory.async_session_factory
    assert captured["administrator_telegram_ids"] == (501, 502)


@pytest.mark.asyncio
async def test_dispatcher_wires_a_live_bounded_hh_area_resolver(monkeypatch):
    captured = {}

    class CapturingEditor:
        def __init__(self, profiles_repository, *, area_lookup):
            captured["area_lookup"] = area_lookup

    monkeypatch.setattr(
        bot_factory,
        "get_settings",
        lambda: SimpleNamespace(
            administrator_telegram_ids=(),
            max_active_profiles=3,
            subscription_price_stars=41,
            regular_price_stars=83,
            hh_identity_hmac_keys=(
                "v1:aWlpaWlpaWlpaWlpaWlpaWlpaWlpaWlpaWlpaWlpaWk"
            ),
            hh_identity_hmac_active_version="v1",
            trial_identity_retention_days=365,
        ),
    )
    monkeypatch.setattr(bot_factory, "ProfileEditor", CapturingEditor)

    bot_factory.create_dispatcher()

    assert isinstance(captured["area_lookup"], HHAreaResolver)


@pytest.mark.asyncio
async def test_status_handlers_precede_pending_profile_edit_catch_all(monkeypatch):
    monkeypatch.setattr(
        bot_factory,
        "get_settings",
        lambda: SimpleNamespace(
            administrator_telegram_ids=(),
            max_active_profiles=3,
            trial_card_limit=3,
            subscription_price_stars=41,
            regular_price_stars=83,
            hh_identity_hmac_keys=(
                "v1:aWlpaWlpaWlpaWlpaWlpaWlpaWlpaWlpaWlpaWlpaWk"
            ),
            hh_identity_hmac_active_version="v1",
            trial_identity_retention_days=365,
        ),
    )

    dispatcher = bot_factory.create_dispatcher()
    handlers = dispatcher.sub_routers[0].message.handlers
    names = [handler.callback.__name__ for handler in handlers]

    assert names.index("status") < names.index("draft_value")


@pytest.mark.asyncio
async def test_default_dispatcher_uses_http_runtime_destroy_and_closes_client(
    monkeypatch,
):
    calls = []
    captured = {}

    def handler(request):
        calls.append((request.method, request.url.path))
        if request.method == "DELETE":
            return httpx.Response(202)
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(
        hh_display.httpx, "AsyncClient", lambda **_kwargs: client
    )
    settings = SimpleNamespace(
        administrator_telegram_ids=(501,),
        max_active_profiles=3,
        trial_card_limit=3,
        subscription_price_stars=41,
        regular_price_stars=83,
        hh_identity_hmac_keys=(
            "v1:aWlpaWlpaWlpaWlpaWlpaWlpaWlpaWlpaWlpaWlpaWk"
        ),
        hh_identity_hmac_active_version="v1",
        trial_identity_retention_days=365,
        public_base_url="https://app.example.test",
        hh_auth_enabled=True,
        hh_display_orchestrator_url="https://orchestrator.example.test",
        hh_display_orchestrator_token="x" * 32,
        hh_display_public_base_url="https://display.example.test",
        hh_auth_max_global_sessions=4,
        hh_auth_max_sessions_per_user=1,
        hh_login_token_retention_seconds=86400,
    )
    monkeypatch.setattr(bot_factory, "get_settings", lambda: settings)
    original_register = bot_factory.register_account_deletion_handlers

    def capture_service(router, service):
        captured["service"] = service
        original_register(router, service)

    monkeypatch.setattr(
        bot_factory, "register_account_deletion_handlers", capture_service
    )
    monkeypatch.setattr(
        bot_factory,
        "register_admin_handlers",
        lambda _router, controller: captured.setdefault(
            "admin_controller", controller
        ),
    )

    dispatcher = bot_factory.create_dispatcher()
    sessions = captured["service"]._hh_sessions
    assert captured["admin_controller"]._repository._hh_sessions is sessions
    orchestrator = sessions._display_orchestrator

    async def shutdown_without_database():
        await orchestrator.aclose()

    sessions.shutdown = shutdown_without_database

    await orchestrator.destroy("runtime-composition")
    await dispatcher.emit_shutdown()

    assert calls == [
        ("DELETE", "/v1/hh-sessions/runtime-composition"),
        ("GET", "/v1/hh-sessions/runtime-composition"),
    ]
    assert client.is_closed


@pytest.mark.asyncio
async def test_disabled_dispatcher_keeps_runtime_creation_fail_closed(
    monkeypatch,
):
    captured = {}
    settings = SimpleNamespace(
        administrator_telegram_ids=(),
        max_active_profiles=3,
        trial_card_limit=3,
        subscription_price_stars=41,
        regular_price_stars=83,
        hh_identity_hmac_keys=(
            "v1:aWlpaWlpaWlpaWlpaWlpaWlpaWlpaWlpaWlpaWlpaWk"
        ),
        hh_identity_hmac_active_version="v1",
        trial_identity_retention_days=365,
        public_base_url="https://app.example.test",
        hh_auth_enabled=False,
    )
    monkeypatch.setattr(bot_factory, "get_settings", lambda: settings)
    monkeypatch.setattr(
        bot_factory,
        "register_account_deletion_handlers",
        lambda _router, service: captured.setdefault("service", service),
    )

    bot_factory.create_dispatcher()
    sessions = captured["service"]._hh_sessions

    assert sessions._display_orchestrator is None
