import asyncio
import os
import uuid
from datetime import timedelta

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.enums import (
    HHAccountState,
    NotificationState,
    PaymentProvider,
    PaymentState,
    SearchJobState,
    SubmissionState,
    UserState,
)
from app.models import (
    AccountDeletionRequest,
    AuditEvent,
    Base,
    HHAccount,
    HHLoginToken,
    Notification,
    Payment,
    Resume,
    SearchJob,
    SearchProfile,
    SearchProfileVersion,
    SubmissionAttempt,
    TrialIdentity,
    User,
    Vacancy,
)
from app.bot.admin_handlers import AdminOperations, AdminUnavailable
from app.repositories.users import UsersRepository
from app.security import hash_token
from app.services.account_deletion import (
    AccountDeletionService,
    DeletionTokenUnavailable,
)
from app.services.advisory_locks import hold_user_external_boundary


pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def deletion_database():
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.fail("TEST_DATABASE_URL is required for account deletion tests")
    schema = "task12_%s" % uuid.uuid4().hex
    bootstrap = create_async_engine(url)
    async with bootstrap.begin() as connection:
        await connection.execute(text('CREATE SCHEMA "%s"' % schema))
    engine = create_async_engine(
        url,
        pool_size=2,
        max_overflow=0,
        connect_args={"server_settings": {"search_path": schema}},
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield factory
    finally:
        await engine.dispose()
        async with bootstrap.begin() as connection:
            await connection.execute(text('DROP SCHEMA "%s" CASCADE' % schema))
        await bootstrap.dispose()


async def _seed_sensitive_user(factory, telegram_id=12001):
    user = User(telegram_id=telegram_id, state=UserState.READY)
    async with factory() as session:
        async with session.begin():
            session.add(user)
            await session.flush()
            session.add(
                HHAccount(
                    user_id=user.id,
                    state=HHAccountState.CONNECTED,
                    encrypted_session="encrypted-cookie",
                    hh_identity_hash=("%064x" % (telegram_id + 100000))[-64:],
                    hh_identity_version="v1",
                )
            )
            session.add(
                HHLoginToken(
                    user_id=user.id,
                    token_hash=("%064x" % telegram_id)[-64:],
                    expires_at=func.clock_timestamp() + text("interval '10 minutes'"),
                )
            )
            resume = Resume(
                user_id=user.id,
                hh_resume_id="hh-resume",
                title="Private resume",
                encrypted_artifact="encrypted-pdf",
                artifact_digest="c" * 64,
                candidate_summary_encrypted="encrypted-summary",
            )
            session.add(resume)
            session.add(
                TrialIdentity(
                    user_id=user.id,
                    telegram_id=telegram_id,
                    hh_identity_hash=("%064x" % (telegram_id + 200000))[-64:],
                    hh_identity_version="v1",
                )
            )
        return user


async def test_confirmed_deletion_removes_sensitive_artifacts(deletion_database):
    user = await _seed_sensitive_user(deletion_database)
    service = AccountDeletionService(
        deletion_database,
        trial_identity_retention_days=365,
        trial_identity_hmac_key=b"k" * 32,
    )

    token = await service.request_deletion(user.id)
    result = await service.confirm_deletion(user.id, token)

    assert result.completed is True
    async with deletion_database() as session:
        stored_user = await session.get(User, user.id)
        account = await session.scalar(
            select(HHAccount).where(HHAccount.user_id == user.id)
        )
        resume = await session.scalar(select(Resume).where(Resume.user_id == user.id))
        identity = await session.scalar(
            select(TrialIdentity).where(TrialIdentity.user_id == user.id)
        )
        request = await session.scalar(
            select(AccountDeletionRequest).where(
                AccountDeletionRequest.user_id == user.id
            )
        )
        audit = await session.scalar(
            select(AuditEvent).where(
                AuditEvent.user_id == user.id,
                AuditEvent.event_type == "account_deletion_completed",
            )
        )
    assert stored_user.state == UserState.DELETED
    assert stored_user.telegram_id < 0
    assert account.state == HHAccountState.DELETED
    assert account.encrypted_session is None
    assert account.hh_identity_hash is None
    assert resume is None
    assert identity is None
    assert request.completed_at is not None
    assert request.token_hash != hash_token(token)
    assert request.completed_token_hash == hash_token(token)
    assert audit.details == {"retained_financial_records": True}


async def test_deletion_token_is_hashed_bound_single_use_and_db_clock_expiry(
    deletion_database,
):
    first = await _seed_sensitive_user(deletion_database, telegram_id=12002)
    second = await _seed_sensitive_user(deletion_database, telegram_id=12003)
    service = AccountDeletionService(
        deletion_database,
        trial_identity_retention_days=365,
        trial_identity_hmac_key=b"k" * 32,
    )
    token = await service.request_deletion(first.id)
    async with deletion_database() as session:
        request = await session.scalar(
            select(AccountDeletionRequest).where(
                AccountDeletionRequest.user_id == first.id
            )
        )
        assert request.token_hash == hash_token(token)
        assert token not in request.token_hash
    with pytest.raises(DeletionTokenUnavailable):
        await service.confirm_deletion(second.id, token)
    await service.confirm_deletion(first.id, token)
    replay = await service.confirm_deletion(first.id, token)
    assert replay.completed is True


async def test_expired_db_clock_token_cannot_suspend_or_delete(
    deletion_database,
):
    user = await _seed_sensitive_user(deletion_database, telegram_id=12006)
    service = AccountDeletionService(
        deletion_database,
        trial_identity_retention_days=365,
        trial_identity_hmac_key=b"k" * 32,
    )
    token = await service.request_deletion(user.id)
    async with deletion_database() as session:
        async with session.begin():
            request = await session.scalar(
                select(AccountDeletionRequest)
                .where(AccountDeletionRequest.user_id == user.id)
                .with_for_update()
            )
            request.expires_at = (
                await session.scalar(select(func.clock_timestamp()))
            ) - timedelta(seconds=1)

    with pytest.raises(DeletionTokenUnavailable):
        await service.confirm_deletion(user.id, token)

    async with deletion_database() as session:
        stored = await session.get(User, user.id)
    assert stored.state == UserState.READY


async def test_deletion_serializes_with_external_boundary_without_tiny_pool_deadlock(
    deletion_database,
):
    user = await _seed_sensitive_user(deletion_database, telegram_id=12004)
    service = AccountDeletionService(
        deletion_database,
        trial_identity_retention_days=365,
        trial_identity_hmac_key=b"k" * 32,
    )
    token = await service.request_deletion(user.id)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def outbound():
        async with hold_user_external_boundary(deletion_database, user.id):
            entered.set()
            await release.wait()

    outbound_task = asyncio.create_task(outbound())
    await entered.wait()
    deletion_task = asyncio.create_task(service.confirm_deletion(user.id, token))
    await asyncio.sleep(0.05)
    assert not deletion_task.done()
    release.set()
    result = await asyncio.wait_for(deletion_task, timeout=3)
    await outbound_task
    assert result.completed is True


async def test_trial_identity_retention_requires_bounded_explicit_policy_and_cleanup(
    deletion_database,
):
    with pytest.raises(ValueError):
        AccountDeletionService(
            deletion_database,
            trial_identity_retention_days=None,
            trial_identity_hmac_key=b"k" * 32,
        )
    with pytest.raises(ValueError):
        AccountDeletionService(
            deletion_database,
            trial_identity_retention_days=0,
            trial_identity_hmac_key=b"k" * 32,
        )

    user = await _seed_sensitive_user(deletion_database, telegram_id=12005)
    service = AccountDeletionService(
        deletion_database,
        trial_identity_retention_days=30,
        trial_identity_hmac_key=b"k" * 32,
    )
    await service.confirm_deletion(user.id, await service.request_deletion(user.id))
    async with deletion_database() as session:
        async with session.begin():
            request = await session.scalar(
                select(AccountDeletionRequest)
                .where(AccountDeletionRequest.user_id == user.id)
                .with_for_update()
            )
            request.trial_digest_expires_at = (
                await session.scalar(select(func.clock_timestamp()))
            ) - timedelta(seconds=1)

    assert await service.cleanup_expired_trial_digests() == 1
    async with deletion_database() as session:
        request = await session.scalar(
            select(AccountDeletionRequest).where(
                AccountDeletionRequest.user_id == user.id
            )
        )
    assert request.trial_identity_digest is None


async def test_admin_retry_is_tenant_bound_idempotent_and_compare_and_set(
    deletion_database,
):
    admin = User(telegram_id=12901, state=UserState.READY)
    owner = User(telegram_id=12902, state=UserState.READY)
    other = User(telegram_id=12903, state=UserState.READY)
    async with deletion_database() as session:
        async with session.begin():
            session.add_all((admin, owner, other))
            await session.flush()
            resume = Resume(
                user_id=owner.id,
                hh_resume_id="admin-retry-resume",
                title="Retry",
            )
            profile = SearchProfile(user_id=owner.id, name="Retry")
            session.add_all((resume, profile))
            await session.flush()
            version = SearchProfileVersion(
                user_id=owner.id,
                profile_id=profile.id,
                version=1,
                queries=["sales"],
                target_titles=["Sales"],
                hh_area_id="77",
                hh_area_name="Москва",
                minimum_salary_rub=290000,
                include_without_salary=False,
                work_formats=[],
                resume_id=resume.id,
            )
            session.add(version)
            await session.flush()
            profile.current_version_id = version.id
            job = SearchJob(
                user_id=owner.id,
                profile_id=profile.id,
                profile_version_id=version.id,
                scheduled_slot=await session.scalar(select(func.clock_timestamp())),
                state=SearchJobState.FAILED,
                failure_code="TRANSIENT",
            )
            session.add(job)
        job_id = job.id

    operations = AdminOperations(
        deletion_database,
        UsersRepository(deletion_database, administrator_telegram_ids=(12901,)),
    )
    first, second = await asyncio.gather(
        operations.retry_failed_job(
            admin.id, owner.id, job_id, "same-retry-key"
        ),
        operations.retry_failed_job(
            admin.id, owner.id, job_id, "same-retry-key"
        ),
    )
    assert first is second is True
    with pytest.raises(AdminUnavailable):
        await operations.retry_failed_job(
            admin.id, other.id, job_id, "cross-tenant-key"
        )
    async with deletion_database() as session:
        stored = await session.get(SearchJob, job_id)
        events = list(
            await session.scalars(
                select(AuditEvent).where(
                    AuditEvent.event_type == "admin_job_retry"
                )
            )
        )
    assert stored.state == SearchJobState.SCHEDULED
    assert len(events) == 1
    assert events[0].details is None
