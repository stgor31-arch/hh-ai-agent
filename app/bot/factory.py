"""Composition root for the new closed Telegram bot."""

from aiogram import Bot, Dispatcher, Router

from app.bot.middleware import TenantContextMiddleware
from app.bot.billing_handlers import StarsBillingController, register_billing_handlers
from app.bot.onboarding import OnboardingService, register_onboarding_handlers
from app.bot.settings_handlers import SettingsController, register_settings_handlers
from app.config import get_settings
from app.db import async_session_factory
from app.repositories.profiles import ProfileRepository
from app.repositories.billing import BillingRepository
from app.repositories.users import UsersRepository
from app.services.profile_editor import HHAreaResolver, ProfileEditor
from app.services.hh_sessions import HHSessions
from app.services.status import StatusService
from app.bot.status_handlers import StatusController, register_status_handlers
from app.bot.vacancy_handlers import VacancyController, register_vacancy_handlers
from app.services.submissions import SubmissionService
from app.services.robokassa import RobokassaClient, RobokassaConfig
from app.web.billing_routes import AccountBillingService


def create_bot() -> Bot:
    """Construct the Bot from validated configuration only."""

    return Bot(token=get_settings().telegram_bot_token)


def create_dispatcher(
    users_repository=None,
    status_service=None,
    hh_sessions=None,
    billing_repository=None,
) -> Dispatcher:
    """Build a dispatcher for the additive multi-user flow, not legacy routes."""

    repository = users_repository
    settings = get_settings()
    if repository is None:
        repository = UsersRepository(
            async_session_factory,
            administrator_telegram_ids=settings.administrator_telegram_ids,
        )
    router = Router(name="onboarding")
    router.message.outer_middleware(TenantContextMiddleware(repository))
    router.callback_query.outer_middleware(TenantContextMiddleware(repository))
    router.pre_checkout_query.outer_middleware(
        TenantContextMiddleware(repository)
    )
    authorization_sessions = hh_sessions or HHSessions(
        async_session_factory,
        public_base_url=getattr(
            settings, "public_base_url", "https://example.invalid"
        ),
    )
    register_onboarding_handlers(
        router, OnboardingService(repository, authorization_sessions)
    )
    profiles_repository = ProfileRepository(
        async_session_factory, max_active_profiles=settings.max_active_profiles
    )
    register_status_handlers(
        router,
        StatusController(
            status_service
            or StatusService(
                async_session_factory,
                max_active_profiles=settings.max_active_profiles,
                trial_card_limit=getattr(settings, "trial_card_limit", 3),
            )
        ),
    )
    register_vacancy_handlers(
        router, VacancyController(SubmissionService(async_session_factory))
    )
    billing = billing_repository or BillingRepository(
        async_session_factory,
        subscription_price_stars=settings.subscription_price_stars,
        regular_price_stars=settings.regular_price_stars,
    )
    account_service = None
    if getattr(settings, "robokassa_enabled", False):
        account_service = AccountBillingService(
            async_session_factory,
            billing,
            RobokassaClient(
                RobokassaConfig(
                    merchant_login=settings.robokassa_merchant_login,
                    password1=settings.robokassa_password1,
                    password2=settings.robokassa_password2,
                    test_password1=settings.robokassa_test_password1,
                    test_password2=settings.robokassa_test_password2,
                    test_mode=settings.robokassa_test_mode,
                    payment_method=settings.robokassa_payment_method,
                )
            ),
            offer_url=settings.billing_offer_url,
            refund_url=settings.billing_refund_url,
            privacy_url=settings.billing_privacy_url,
        )
    register_billing_handlers(
        router,
        StarsBillingController(
            billing,
            account_service=account_service,
            public_base_url=getattr(
                settings, "public_base_url", "https://example.invalid"
            ),
        ),
    )
    register_settings_handlers(
        router,
        SettingsController(
            ProfileEditor(profiles_repository, area_lookup=HHAreaResolver()),
            profiles_repository,
        ),
    )
    dispatcher = Dispatcher()
    dispatcher.include_router(router)
    return dispatcher
