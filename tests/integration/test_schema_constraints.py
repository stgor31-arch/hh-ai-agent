import asyncio
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models import (
    Base,
    Notification,
    Payment,
    Resume,
    SearchProfile,
    Subscription,
    User,
    Vacancy,
)


EXPECTED_TABLES = {
    "users",
    "invitations",
    "hh_accounts",
    "resumes",
    "search_profiles",
    "search_profile_versions",
    "search_profile_drafts",
    "vacancies",
    "submission_attempts",
    "subscriptions",
    "payments",
    "audit_events",
    "notifications",
}


def _test_database_url():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.fail(
            "TEST_DATABASE_URL is required for PostgreSQL schema integration tests",
            pytrace=False,
        )
    if not url.startswith("postgresql"):
        pytest.fail(
            "TEST_DATABASE_URL must target PostgreSQL; SQLite is not supported",
            pytrace=False,
        )
    return url


@pytest_asyncio.fixture
async def migrated_engine():
    database_url = _test_database_url()
    config = Config(str(Path(__file__).parents[2] / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", database_url)
    await asyncio.to_thread(command.upgrade, config, "head")

    engine = create_async_engine(database_url)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def db_session(migrated_engine):
    connection = await migrated_engine.connect()
    transaction = await connection.begin()
    factory = async_sessionmaker(connection, expire_on_commit=False)
    session = factory()
    try:
        yield session
    finally:
        await session.close()
        if transaction.is_active:
            await transaction.rollback()
        await connection.close()


@pytest.mark.asyncio
async def test_migration_creates_complete_core_schema(migrated_engine):
    async with migrated_engine.connect() as connection:
        table_names = await connection.run_sync(
            lambda sync_connection: set(inspect(sync_connection).get_table_names())
        )

    assert EXPECTED_TABLES <= table_names
    assert set(Base.metadata.tables) == EXPECTED_TABLES


@pytest.mark.asyncio
async def test_profile_requires_owner(db_session):
    db_session.add(SearchProfile(user_id=uuid.uuid4(), name="Sales"))

    with pytest.raises(IntegrityError):
        await db_session.commit()


@pytest.mark.asyncio
async def test_user_telegram_id_is_unique(db_session):
    db_session.add_all([User(telegram_id=100), User(telegram_id=100)])

    with pytest.raises(IntegrityError):
        await db_session.commit()


@pytest.mark.asyncio
async def test_provider_charge_is_unique(db_session):
    user = User(telegram_id=101)
    db_session.add(user)
    await db_session.flush()
    db_session.add_all(
        [
            Payment(
                user_id=user.id,
                provider="telegram_stars",
                provider_charge_id="charge-1",
                currency="XTR",
                gross_amount=290,
            ),
            Payment(
                user_id=user.id,
                provider="telegram_stars",
                provider_charge_id="charge-1",
                currency="XTR",
                gross_amount=290,
            ),
        ]
    )

    with pytest.raises(IntegrityError):
        await db_session.commit()


@pytest.mark.asyncio
async def test_vacancy_is_unique_per_user_hh_id_and_resume(db_session):
    user = User(telegram_id=102)
    db_session.add(user)
    await db_session.flush()
    resume = Resume(user_id=user.id, hh_resume_id="resume-1", title="Primary")
    db_session.add(resume)
    await db_session.flush()
    db_session.add_all(
        [
            Vacancy(
                user_id=user.id,
                hh_vacancy_id="vacancy-1",
                resume_id=resume.id,
            ),
            Vacancy(
                user_id=user.id,
                hh_vacancy_id="vacancy-1",
                resume_id=resume.id,
            ),
        ]
    )

    with pytest.raises(IntegrityError):
        await db_session.commit()


@pytest.mark.asyncio
async def test_notification_cannot_reference_another_users_vacancy(db_session):
    owner = User(telegram_id=103)
    other_user = User(telegram_id=104)
    db_session.add_all([owner, other_user])
    await db_session.flush()
    resume = Resume(user_id=owner.id, hh_resume_id="resume-2", title="Primary")
    db_session.add(resume)
    await db_session.flush()
    vacancy = Vacancy(
        user_id=owner.id,
        hh_vacancy_id="vacancy-2",
        resume_id=resume.id,
    )
    db_session.add(vacancy)
    await db_session.flush()
    db_session.add(
        Notification(
            user_id=other_user.id,
            vacancy_id=vacancy.id,
            kind="vacancy_card",
            deduplication_key="cross-tenant-notification",
            telegram_chat_id=104,
            payload={},
        )
    )

    with pytest.raises(IntegrityError):
        await db_session.commit()


@pytest.mark.asyncio
async def test_payment_cannot_reference_another_users_subscription(db_session):
    owner = User(telegram_id=105)
    other_user = User(telegram_id=106)
    db_session.add_all([owner, other_user])
    await db_session.flush()
    now = datetime.now(timezone.utc)
    subscription = Subscription(
        user_id=owner.id,
        kind="paid",
        starts_at=now,
        ends_at=now + timedelta(days=30),
    )
    db_session.add(subscription)
    await db_session.flush()
    db_session.add(
        Payment(
            user_id=other_user.id,
            subscription_id=subscription.id,
            provider="telegram_stars",
            provider_charge_id="cross-tenant-payment",
            currency="XTR",
            gross_amount=290,
        )
    )

    with pytest.raises(IntegrityError):
        await db_session.commit()
