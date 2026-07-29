import os
from types import SimpleNamespace

import pytest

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
