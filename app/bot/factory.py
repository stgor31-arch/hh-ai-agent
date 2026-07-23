"""Composition root for the new closed Telegram bot."""

from aiogram import Bot, Dispatcher, Router

from app.bot.middleware import TenantContextMiddleware
from app.bot.onboarding import OnboardingService, register_onboarding_handlers
from app.config import get_settings
from app.db import async_session_factory
from app.repositories.users import UsersRepository


def create_bot() -> Bot:
    """Construct the Bot from validated configuration only."""

    return Bot(token=get_settings().telegram_bot_token)


def create_dispatcher(users_repository=None, *, administrator_telegram_ids=()) -> Dispatcher:
    """Build a dispatcher for the additive multi-user flow, not legacy routes."""

    repository = users_repository or UsersRepository(
        async_session_factory,
        administrator_telegram_ids=administrator_telegram_ids,
    )
    router = Router(name="onboarding")
    router.message.outer_middleware(TenantContextMiddleware(repository))
    router.callback_query.outer_middleware(TenantContextMiddleware(repository))
    register_onboarding_handlers(router, OnboardingService(repository))
    dispatcher = Dispatcher()
    dispatcher.include_router(router)
    return dispatcher
