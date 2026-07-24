import os
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.bot.middleware import TenantContextMiddleware
from app.bot.onboarding import (
    CONSENT_VERSION,
    OFFER_VERSION,
    PRIVACY_VERSION,
    OnboardingService,
)
from app.enums import UserState
from app.models import Base, User
from app.repositories.users import UsersRepository


@pytest.mark.asyncio
async def test_hh_pending_resume_issues_protected_authorization_link():
    user = SimpleNamespace(id=uuid.uuid4(), state=UserState.HH_PENDING)

    class Repository:
        async def get_by_telegram_id(self, telegram_id):
            assert telegram_id == 7001
            return user

    class Sessions:
        async def issue_login_link(self, user_id):
            assert user_id == user.id
            return "https://accounts.example.test/hh/auth#token=secret"

    reply = await OnboardingService(Repository(), Sessions()).start(7001)

    assert reply.state == UserState.HH_PENDING
    assert "https://accounts.example.test/hh/auth#token=" in reply.text


def _test_database_url():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is required for onboarding PostgreSQL tests")
    return url


@pytest_asyncio.fixture
async def bot_harness():
    schema = "task3_%s" % uuid.uuid4().hex
    bootstrap_engine = create_async_engine(_test_database_url())
    async with bootstrap_engine.begin() as connection:
        await connection.execute(text('CREATE SCHEMA "%s"' % schema))
    engine = create_async_engine(
        _test_database_url(), connect_args={"server_settings": {"search_path": schema}}
    )
    async with engine.begin() as connection:
        await connection.run_sync(
            lambda sync_connection: Base.metadata.create_all(
                sync_connection, checkfirst=False
            )
        )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    repository = UsersRepository(factory, administrator_telegram_ids={1})

    class BotHarness:
        async def message(self, telegram_id, text):
            if not text.startswith("/start"):
                raise ValueError("only /start is modeled by this harness")
            parts = text.split(maxsplit=1)
            token = parts[1] if len(parts) == 2 else None
            return await OnboardingService(repository).start(telegram_id, token)

        async def user_count(self):
            async with factory() as session:
                users = await session.scalars(
                    __import__("sqlalchemy").select(User).where(User.telegram_id != 1)
                )
                return len(list(users))

    async with factory() as session:
        async with session.begin():
            admin = User(telegram_id=1)
            session.add(admin)
        admin_user_id = admin.id
    try:
        yield BotHarness(), repository, factory, admin_user_id
    finally:
        await engine.dispose()
        async with bootstrap_engine.begin() as connection:
            await connection.execute(text('DROP SCHEMA "%s" CASCADE' % schema))
        await bootstrap_engine.dispose()


@pytest.mark.asyncio
async def test_uninvited_start_does_not_create_user(bot_harness):
    harness, _, _, _ = bot_harness

    reply = await harness.message(telegram_id=404, text="/start")

    assert "приглашени" in reply.text.lower()
    assert await harness.user_count() == 0


@pytest.mark.asyncio
async def test_start_resumes_terms_then_hh_after_versioned_consent(bot_harness):
    harness, repository, factory, admin_user_id = bot_harness
    token = await repository.create_invitation(
        admin_user_id, datetime.now(timezone.utc) + timedelta(minutes=5)
    )

    invited = await harness.message(telegram_id=405, text="/start " + token)
    async with factory() as session:
        user = await repository.get_by_telegram_id(405, session=session)
    accepted = await OnboardingService(repository).accept_consent(user.id)
    resumed = await harness.message(telegram_id=405, text="/start")

    assert invited.state == UserState.TERMS_PENDING
    assert "услов" in invited.text.lower()
    assert accepted.state == UserState.HH_PENDING
    assert resumed.state == UserState.HH_PENDING
    assert "hh.ru" in resumed.text.lower()


@pytest.mark.asyncio
async def test_consent_stores_all_document_versions_and_utc_timestamp(bot_harness):
    harness, repository, factory, admin_user_id = bot_harness
    token = await repository.create_invitation(
        admin_user_id, datetime.now(timezone.utc) + timedelta(minutes=5)
    )
    await harness.message(telegram_id=406, text="/start " + token)

    async with factory() as session:
        user = await repository.get_by_telegram_id(406, session=session)

    await OnboardingService(repository).accept_consent(user.id)

    async with factory() as session:
        user = await repository.get_by_telegram_id(406, session=session)
    assert user.offer_version == OFFER_VERSION
    assert user.privacy_version == PRIVACY_VERSION
    assert user.consent_version == CONSENT_VERSION
    assert user.consented_at.tzinfo is not None
    assert user.consented_at.utcoffset().total_seconds() == 0


@pytest.mark.asyncio
async def test_middleware_rejects_unauthorized_and_suspended_users(bot_harness):
    _, repository, factory, _ = bot_harness
    middleware = TenantContextMiddleware(repository)
    handled = []

    async def handler(event, data):
        handled.append((data["tenant_user"].telegram_id, data["user_id"]))
        return "handled"

    unauthorized = SimpleNamespace(from_user=SimpleNamespace(id=407), text="/status")
    assert await middleware(handler, unauthorized, {}) is None
    assert handled == []

    async with factory() as session:
        async with session.begin():
            session.add(User(telegram_id=408, state=UserState.SUSPENDED))
    suspended = SimpleNamespace(from_user=SimpleNamespace(id=408), text="/status")
    assert await middleware(handler, suspended, {}) is None
    assert handled == []


@pytest.mark.asyncio
async def test_middleware_injects_internal_user_id_for_authorized_tenant(bot_harness):
    _, repository, factory, _ = bot_harness
    middleware = TenantContextMiddleware(repository)
    async with factory() as session:
        async with session.begin():
            user = User(telegram_id=410)
            session.add(user)
        user_id = user.id

    async def handler(event, data):
        return data["user_id"]

    event = SimpleNamespace(from_user=SimpleNamespace(id=410), text="/status")
    assert await middleware(handler, event, {}) == user_id


@pytest.mark.asyncio
async def test_consent_is_authorized_by_internal_user_id_not_telegram_id(bot_harness):
    harness, repository, factory, admin_user_id = bot_harness
    token = await repository.create_invitation(
        admin_user_id, datetime.now(timezone.utc) + timedelta(minutes=5)
    )
    await harness.message(telegram_id=411, text="/start " + token)
    async with factory() as session:
        invited = await repository.get_by_telegram_id(411, session=session)

    accepted = await OnboardingService(repository).accept_consent(invited.id)

    assert accepted.state == UserState.HH_PENDING
    async with factory() as session:
        persisted = await repository.get_by_telegram_id(411, session=session)
    assert persisted.id == invited.id
    assert persisted.state == UserState.HH_PENDING


@pytest.mark.asyncio
async def test_middleware_rejects_callback_without_message_text(bot_harness):
    _, repository, _, _ = bot_harness
    middleware = TenantContextMiddleware(repository)
    callback = SimpleNamespace(from_user=SimpleNamespace(id=409))

    async def handler(event, data):
        return "handled"

    assert await middleware(handler, callback, {}) is None
