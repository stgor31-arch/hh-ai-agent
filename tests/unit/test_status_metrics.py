import base64
import os
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.security as security
from app.enums import (
    HHAccountState,
    NotificationState,
    SubmissionState,
    SubscriptionState,
    VacancyState,
)
from app.models import (
    Base,
    HHAccount,
    Notification,
    Resume,
    SearchProfile,
    SubmissionAttempt,
    Subscription,
    TrialIdentity,
    User,
    Vacancy,
)
from app.services.status import (
    SearchCondition,
    NullWorkerHealth,
    StatusService,
    WorkerHealth,
    _hh_condition,
    derive_search_condition,
)


def _test_database_url():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is required for status PostgreSQL tests")
    return url


@pytest_asyncio.fixture
async def status_service(monkeypatch):
    schema = "task5_%s" % uuid.uuid4().hex
    bootstrap = create_async_engine(_test_database_url())
    async with bootstrap.begin() as connection:
        await connection.execute(text('CREATE SCHEMA "%s"' % schema))
    engine = create_async_engine(
        _test_database_url(), connect_args={"server_settings": {"search_path": schema}}
    )
    async with engine.begin() as connection:
        await connection.run_sync(
            lambda sync_connection: Base.metadata.create_all(sync_connection, checkfirst=False)
        )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    identity_key = base64.urlsafe_b64encode(b"i" * 32).decode().rstrip("=")
    monkeypatch.setattr(
        security,
        "get_settings",
        lambda: SimpleNamespace(
            hh_identity_hmac_keys="v1:%s" % identity_key,
            hh_identity_hmac_active_version="v1",
        ),
    )
    async with factory() as session:
        async with session.begin():
            user = User(telegram_id=5001, timezone="Europe/Moscow")
            other = User(telegram_id=5002, timezone="Europe/Moscow")
            session.add_all([user, other])
        user_id, other_user_id = user.id, other.id
    try:
        yield StatusService(factory), factory, user_id, other_user_id
    finally:
        await engine.dispose()
        async with bootstrap.begin() as connection:
            await connection.execute(text('DROP SCHEMA "%s" CASCADE' % schema))
        await bootstrap.dispose()


async def _resume(session, user_id, suffix):
    resume = Resume(user_id=user_id, hh_resume_id="resume-%s" % suffix, title="Resume")
    session.add(resume)
    await session.flush()
    return resume


async def _vacancy(session, user_id, resume_id, number, state, **values):
    vacancy = Vacancy(
        user_id=user_id,
        hh_vacancy_id="vacancy-%s" % number,
        resume_id=resume_id,
        state=state,
        found_at=values.pop("found_at", datetime(2026, 7, 20, tzinfo=timezone.utc)),
        **values
    )
    session.add(vacancy)
    await session.flush()
    return vacancy


@pytest.mark.asyncio
async def test_status_separates_delivery_approval_and_submission(status_service):
    service, factory, user_id, _ = status_service
    event_time = datetime(2026, 7, 23, 8, tzinfo=timezone.utc)
    async with factory() as session:
        async with session.begin():
            resume = await _resume(session, user_id, "main")
            found = await _vacancy(session, user_id, resume.id, "found", VacancyState.FOUND, found_at=event_time)
            delivered = await _vacancy(
                session, user_id, resume.id, "delivered", VacancyState.DELIVERED,
                found_at=event_time, delivered_at=event_time
            )
            approved = await _vacancy(
                session, user_id, resume.id, "approved", VacancyState.APPROVED,
                found_at=event_time, delivered_at=event_time, decided_at=event_time
            )
            submitted = await _vacancy(
                session, user_id, resume.id, "submitted", VacancyState.SUBMITTED,
                found_at=event_time, delivered_at=event_time, decided_at=event_time
            )
            skipped = await _vacancy(
                session, user_id, resume.id, "skipped", VacancyState.SKIPPED,
                found_at=event_time, decided_at=event_time
            )
            failed = await _vacancy(
                session, user_id, resume.id, "failed", VacancyState.FAILED,
                found_at=event_time, decided_at=event_time, terminal_failure_at=event_time
            )
            session.add_all(
                [
                    Notification(
                        user_id=user_id, vacancy_id=delivered.id, kind="vacancy_card",
                        deduplication_key="delivered-card", payload_encrypted="x",
                        status=NotificationState.SENT, sent_at=event_time,
                    ),
                    # A retry is not a second delivery event.
                    Notification(
                        user_id=user_id, vacancy_id=delivered.id, kind="vacancy_card",
                        deduplication_key="delivered-card-retry", payload_encrypted="x",
                        status=NotificationState.SENT, sent_at=event_time,
                    ),
                    SubmissionAttempt(
                        user_id=user_id, vacancy_id=submitted.id, state=SubmissionState.SUBMITTED,
                        approved_at=event_time, submitted_at=event_time, attempt_count=2,
                    ),
                ]
            )

    status = await service.build_user_status(user_id, event_time + timedelta(hours=1))

    assert status.all_time.found == 6
    assert status.all_time.delivered == 3
    assert status.all_time.approved == 2
    assert status.all_time.submitted == 1
    assert status.all_time.skipped == 1
    assert status.all_time.errors == 1


@pytest.mark.asyncio
async def test_today_uses_user_timezone_and_durable_rows_after_restart(status_service):
    service, factory, user_id, _ = status_service
    found_at = datetime(2026, 7, 22, 21, 30, tzinfo=timezone.utc)
    async with factory() as session:
        async with session.begin():
            resume = await _resume(session, user_id, "timezone")
            await _vacancy(session, user_id, resume.id, "timezone", VacancyState.FOUND, found_at=found_at)

    # A new service instance has no in-memory state to recover.
    restarted_service = StatusService(factory)
    status = await restarted_service.build_user_status(
        user_id, datetime(2026, 7, 23, 9, tzinfo=timezone.utc)
    )

    assert status.today.found == 1  # 00:30 in Europe/Moscow
    assert status.all_time.found == 1


@pytest.mark.asyncio
async def test_today_excludes_future_rows_even_before_the_next_local_midnight(status_service):
    service, factory, user_id, _ = status_service
    now = datetime(2026, 7, 23, 9, tzinfo=timezone.utc)
    async with factory() as session:
        async with session.begin():
            resume = await _resume(session, user_id, "future")
            await _vacancy(
                session, user_id, resume.id, "future", VacancyState.FOUND,
                found_at=now + timedelta(hours=1),
            )

    status = await service.build_user_status(user_id, now)

    assert status.today.found == 0


@pytest.mark.asyncio
async def test_status_queries_are_strictly_tenant_scoped(status_service):
    service, factory, user_id, other_user_id = status_service
    event_time = datetime(2026, 7, 23, 8, tzinfo=timezone.utc)
    async with factory() as session:
        async with session.begin():
            owner_resume = await _resume(session, user_id, "owner")
            other_resume = await _resume(session, other_user_id, "other")
            await _vacancy(session, user_id, owner_resume.id, "owner", VacancyState.FOUND, found_at=event_time)
            await _vacancy(session, other_user_id, other_resume.id, "other", VacancyState.FOUND, found_at=event_time)

    owner = await service.build_user_status(user_id, event_time + timedelta(hours=1))
    other = await service.build_user_status(other_user_id, event_time + timedelta(hours=1))

    assert owner.all_time.found == 1
    assert other.all_time.found == 1


def test_condition_precedence_and_schema_enum_mapping():
    profiles = [SimpleNamespace(is_active=True, archived_at=None)]
    healthy = WorkerHealth()

    assert derive_search_condition(
        SimpleNamespace(blocked=False), HHAccountState.CONNECTED, profiles, healthy
    ) is SearchCondition.RUNNING
    assert derive_search_condition(
        SimpleNamespace(blocked=False), HHAccountState.CAPTCHA, profiles, healthy
    ) is SearchCondition.ATTENTION
    assert derive_search_condition(
        SimpleNamespace(blocked=False), HHAccountState.RECONNECT_REQUIRED, profiles, healthy
    ) is SearchCondition.ATTENTION
    assert derive_search_condition(
        SimpleNamespace(blocked=False), HHAccountState.EXPIRED, profiles, healthy
    ) is SearchCondition.STOPPED
    assert derive_search_condition(
        SimpleNamespace(blocked=False), HHAccountState.CONNECTED, profiles,
        WorkerHealth(workers_down=True, degraded_dependency=True),
    ) is SearchCondition.STOPPED
    assert derive_search_condition(
        SimpleNamespace(blocked=True), HHAccountState.CAPTCHA, profiles, healthy
    ) is SearchCondition.STOPPED
    assert derive_search_condition(
        SimpleNamespace(blocked=False), HHAccountState.CONNECTED, profiles, None
    ) is SearchCondition.ATTENTION


@pytest.mark.asyncio
async def test_status_counts_immutable_failure_operations_after_mutable_retry(status_service):
    service, factory, user_id, _ = status_service
    event_time = datetime(2026, 7, 23, 8, tzinfo=timezone.utc)
    async with factory() as session:
        async with session.begin():
            resume = await _resume(session, user_id, "failure")
            discovery = await _vacancy(
                session, user_id, resume.id, "discovery-failure", VacancyState.FAILED,
                found_at=event_time, terminal_failure_at=event_time,
            )
            submission = await _vacancy(
                session, user_id, resume.id, "submission-failure", VacancyState.APPROVED,
                found_at=event_time, decided_at=event_time,
            )
            attempt = SubmissionAttempt(
                user_id=user_id, vacancy_id=submission.id, state=SubmissionState.FAILED,
                approved_at=event_time, terminal_failure_at=event_time, attempt_count=3,
            )
            session.add(attempt)
        async with session.begin():
            await session.execute(
                update(SubmissionAttempt)
                .where(SubmissionAttempt.id == attempt.id)
                .values(state=SubmissionState.CLAIMED, attempt_count=4)
            )

    status = await service.build_user_status(user_id, event_time + timedelta(hours=1))

    assert discovery.id != submission.id
    assert status.all_time.errors == 2
    assert status.today.errors == 2


@pytest.mark.asyncio
async def test_status_uses_anti_abuse_trial_identity_as_authoritative_source(
    status_service,
):
    service, factory, user_id, _ = status_service
    now = datetime(2026, 7, 23, 9, tzinfo=timezone.utc)
    identity_hash = "c" * 64
    async with factory() as session:
        async with session.begin():
            user = await session.get(User, user_id)
            user.trial_cards_delivered = 0
            session.add(
                HHAccount(
                    user_id=user_id,
                    state=HHAccountState.CONNECTED,
                    hh_identity_hash=identity_hash,
                    hh_identity_version="v1",
                    encrypted_session="sealed",
                    session_expires_at=now + timedelta(days=1),
                    session_generation=1,
                    session_ciphertext_hash="d" * 64,
                )
            )
            session.add(
                TrialIdentity(
                    user_id=user_id,
                    telegram_id=user.telegram_id,
                    hh_identity_hash=identity_hash,
                    hh_identity_version="v1",
                    cards_delivered=3,
                    responses_submitted=0,
                )
            )

    status = await service.build_user_status(user_id, now)

    assert status.entitlement.blocked is True
    assert status.entitlement.label == "Пробный период исчерпан"


@pytest.mark.asyncio
async def test_absent_worker_adapter_degrades_status_instead_of_claiming_green_health():
    health = await NullWorkerHealth().for_user("tenant-id")

    assert health.degraded_dependency is True


@pytest.mark.asyncio
async def test_missing_or_stale_injected_health_never_claims_green():
    missing = StatusService(None, worker_health=lambda user_id: None)
    stale = StatusService(None, worker_health=lambda user_id: {"stale": True})

    assert (await missing._health_for("tenant-id")).degraded_dependency is True
    assert (await stale._health_for("tenant-id")).degraded_dependency is True


def test_hh_connected_requires_a_live_encrypted_session():
    now = datetime(2026, 7, 23, 9, tzinfo=timezone.utc)
    assert _hh_condition(
        SimpleNamespace(state=HHAccountState.CONNECTED, encrypted_session=None, session_expires_at=now + timedelta(minutes=1)), now
    ) == "disconnected"
    assert _hh_condition(
        SimpleNamespace(state=HHAccountState.CONNECTED, encrypted_session="sealed", session_expires_at=now), now
    ) == "disconnected"
    assert _hh_condition(
        SimpleNamespace(state=HHAccountState.CONNECTED, encrypted_session="sealed", session_expires_at=now + timedelta(minutes=1)), now
    ) == "connected"
