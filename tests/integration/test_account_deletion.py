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
    HHAuthorizationSession,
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
from app.bot.middleware import TenantContextMiddleware
from app.repositories.users import UsersRepository
from app.security import hash_token
from app.services.account_deletion import (
    AccountDeletionService,
    DeletionTokenUnavailable,
)
from app.services.advisory_locks import hold_user_external_boundary
from app.services.hh_display import DisplaySessionHandle
from app.services.hh_sessions import HHSessions


pytestmark = pytest.mark.asyncio


class FakeHHSessions:
    def __init__(self, *, pending=False):
        self.pending = pending
        self.calls = []

    async def destroy_user_runtimes(self, user_id):
        self.calls.append(user_id)
        if self.pending:
            from app.services.hh_sessions import HHRuntimeDestructionPending

            raise HHRuntimeDestructionPending("runtime destruction pending")


class BlockingDisplayOrchestrator:
    def __init__(self):
        self.create_entered = asyncio.Event()
        self.create_release = asyncio.Event()
        self.destroyed = []

    async def create(self, request):
        self.create_entered.set()
        await self.create_release.wait()
        return DisplaySessionHandle(
            runtime_id="runtime-deletion-race",
            display_url=(
                "https://display.example.test/session/runtime-deletion-race"
                "#access=display-access-token-123456"
            ),
            authorization_session_id=request.authorization_session_id,
        )

    async def destroy(self, runtime_id):
        self.destroyed.append(runtime_id)

    async def snapshot(self, runtime_id):
        raise AssertionError(runtime_id)

    async def aclose(self):
        return None


def _deletion_service(factory, *, pending=False, retention_days=365):
    hh_sessions = FakeHHSessions(pending=pending)
    return (
        AccountDeletionService(
            factory,
            hh_sessions=hh_sessions,
            trial_identity_retention_days=retention_days,
            trial_identity_hmac_key=b"k" * 32,
        ),
        hh_sessions,
    )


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
    service, hh_sessions = _deletion_service(deletion_database)

    token = await service.request_deletion(user.id)
    result = await service.confirm_deletion(user.id, token)

    assert result.completed is True
    assert hh_sessions.calls == [user.id]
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
    service, _ = _deletion_service(deletion_database)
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
    service, _ = _deletion_service(deletion_database)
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
    service, _ = _deletion_service(deletion_database)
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


async def test_cancelled_boundary_wait_releases_pool_and_resumes_same_request(
    deletion_database,
):
    user = await _seed_sensitive_user(deletion_database, telegram_id=12009)
    service, _ = _deletion_service(deletion_database)
    token = await service.request_deletion(user.id)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def outbound():
        async with hold_user_external_boundary(deletion_database, user.id):
            entered.set()
            await release.wait()

    holder = asyncio.create_task(outbound())
    await entered.wait()
    confirmation = asyncio.create_task(
        service.confirm_deletion(user.id, token)
    )
    await asyncio.sleep(0.05)
    confirmation.cancel()
    with pytest.raises(asyncio.CancelledError):
        await confirmation
    release.set()
    await holder

    resumed = await asyncio.wait_for(
        service.confirm_deletion(user.id, token), timeout=3
    )
    assert resumed.completed is True


async def test_trial_identity_retention_requires_bounded_explicit_policy_and_cleanup(
    deletion_database,
):
    with pytest.raises(ValueError):
        AccountDeletionService(
            deletion_database,
            hh_sessions=FakeHHSessions(),
            trial_identity_retention_days=None,
            trial_identity_hmac_key=b"k" * 32,
        )
    with pytest.raises(ValueError):
        AccountDeletionService(
            deletion_database,
            hh_sessions=FakeHHSessions(),
            trial_identity_retention_days=0,
            trial_identity_hmac_key=b"k" * 32,
        )

    user = await _seed_sensitive_user(deletion_database, telegram_id=12005)
    service, _ = _deletion_service(
        deletion_database, retention_days=30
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


async def test_deletion_stays_pending_until_runtime_destroy_is_acknowledged(
    deletion_database,
):
    user = await _seed_sensitive_user(deletion_database, telegram_id=12007)
    service, hh_sessions = _deletion_service(
        deletion_database, pending=True
    )
    token = await service.request_deletion(user.id)

    pending = await service.confirm_deletion(user.id, token)

    assert pending.completed is False
    async with deletion_database() as session:
        stored_user = await session.get(User, user.id)
        request = await session.scalar(
            select(AccountDeletionRequest).where(
                AccountDeletionRequest.user_id == user.id
            )
        )
        account = await session.scalar(
            select(HHAccount).where(HHAccount.user_id == user.id)
        )
    assert stored_user.state == UserState.SUSPENDED
    assert stored_user.deleted_at is None
    assert request.stopped_at is not None
    assert request.completed_at is None
    assert account.encrypted_session is None

    hh_sessions.pending = False
    completed = await service.confirm_deletion(user.id, token)
    assert completed.completed is True
    assert hh_sessions.calls == [user.id, user.id]


async def test_consumed_token_does_not_expire_while_waiting_for_boundary(
    deletion_database,
):
    user = await _seed_sensitive_user(deletion_database, telegram_id=12008)
    service, _ = _deletion_service(deletion_database)
    token = await service.request_deletion(user.id)
    initiated = asyncio.Event()
    release = asyncio.Event()
    original_stop = service._stop_new_work

    async def delayed_stop(user_id, digest):
        initiated.set()
        await release.wait()
        await original_stop(user_id, digest)

    service._stop_new_work = delayed_stop
    confirmation = asyncio.create_task(
        service.confirm_deletion(user.id, token)
    )
    await initiated.wait()
    async with deletion_database() as session:
        async with session.begin():
            request = await session.scalar(
                select(AccountDeletionRequest)
                .where(AccountDeletionRequest.user_id == user.id)
                .with_for_update()
            )
            assert request.consumed_at is not None
            request.expires_at = (
                await session.scalar(select(func.clock_timestamp()))
            ) - timedelta(seconds=1)
    release.set()
    result = await asyncio.wait_for(confirmation, timeout=3)
    assert result.completed is True


async def test_deletion_waits_for_inflight_runtime_create_then_destroys_it(
    deletion_database,
):
    user = await _seed_sensitive_user(deletion_database, telegram_id=12010)
    orchestrator = BlockingDisplayOrchestrator()
    hh_sessions = HHSessions(
        deletion_database,
        public_base_url="https://accounts.example.test",
        display_orchestrator=orchestrator,
    )
    service = AccountDeletionService(
        deletion_database,
        hh_sessions=hh_sessions,
        trial_identity_retention_days=365,
        trial_identity_hmac_key=b"k" * 32,
    )
    token = await service.request_deletion(user.id)
    creation = asyncio.create_task(
        hh_sessions.begin_web_login(user.id, "r" * 32)
    )
    await orchestrator.create_entered.wait()
    deletion = asyncio.create_task(
        service.confirm_deletion(user.id, token)
    )
    await asyncio.sleep(0.05)
    assert not deletion.done()

    orchestrator.create_release.set()
    await asyncio.wait_for(creation, timeout=3)
    result = await asyncio.wait_for(deletion, timeout=3)

    assert result.completed is True
    assert orchestrator.destroyed == ["runtime-deletion-race"]


async def test_replacement_and_confirmation_share_user_then_request_lock_order(
    deletion_database,
):
    user = await _seed_sensitive_user(deletion_database, telegram_id=12011)
    service, _ = _deletion_service(deletion_database)
    token = await service.request_deletion(user.id)
    initiated = asyncio.Event()
    release = asyncio.Event()
    original_stop = service._stop_new_work

    async def delayed_stop(user_id, digest):
        initiated.set()
        await release.wait()
        await original_stop(user_id, digest)

    service._stop_new_work = delayed_stop
    confirmation = asyncio.create_task(
        service.confirm_deletion(user.id, token)
    )
    await initiated.wait()
    replacement = asyncio.create_task(service.request_deletion(user.id))
    replacement_result = await asyncio.gather(
        replacement, return_exceptions=True
    )
    assert isinstance(replacement_result[0], DeletionTokenUnavailable)
    release.set()
    assert (
        await asyncio.wait_for(confirmation, timeout=3)
    ).completed is True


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
            second_job = SearchJob(
                user_id=owner.id,
                profile_id=profile.id,
                profile_version_id=version.id,
                scheduled_slot=(
                    await session.scalar(select(func.clock_timestamp()))
                )
                + timedelta(minutes=1),
                state=SearchJobState.FAILED,
                failure_code="TRANSIENT",
            )
            session.add_all((job, second_job))
        job_id = job.id
        second_job_id = second_job.id

    operations = AdminOperations(
        deletion_database,
        UsersRepository(deletion_database, administrator_telegram_ids=(12901,)),
        hh_sessions=FakeHHSessions(),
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
    with pytest.raises(AdminUnavailable):
        await operations.retry_failed_job(
            admin.id, owner.id, second_job_id, "same-retry-key"
        )
    async with deletion_database() as session:
        async with session.begin():
            stored_owner = await session.get(User, owner.id)
            stored_owner.state = UserState.SUSPENDED
    with pytest.raises(AdminUnavailable):
        await operations.retry_failed_job(
            admin.id, owner.id, second_job_id, "new-key"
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


async def test_admin_suspend_uses_external_boundary_and_atomically_revokes_work(
    deletion_database,
):
    admin = User(telegram_id=12911, state=UserState.READY)
    owner = User(telegram_id=12912, state=UserState.READY)
    async with deletion_database() as session:
        async with session.begin():
            session.add_all((admin, owner))
            await session.flush()
            resume = Resume(
                user_id=owner.id,
                hh_resume_id="suspend-resume",
                title="Suspend",
            )
            profile = SearchProfile(
                user_id=owner.id, name="Suspend", is_active=True
            )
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
                scheduled_slot=await session.scalar(
                    select(func.clock_timestamp())
                ),
                state=SearchJobState.RUNNING,
                claim_id=uuid.uuid4(),
            )
            session.add(job)
            session.add(
                HHAccount(
                    user_id=owner.id,
                    state=HHAccountState.CONNECTED,
                    encrypted_session="private",
                )
            )
            session.add(
                HHAuthorizationSession(
                    user_id=owner.id,
                    generation=1,
                    nonce_hash="f" * 64,
                    status="active",
                    expires_at=(
                        await session.scalar(select(func.clock_timestamp()))
                    )
                    + timedelta(minutes=15),
                )
            )
    hh_sessions = FakeHHSessions()
    operations = AdminOperations(
        deletion_database,
        UsersRepository(
            deletion_database, administrator_telegram_ids=(12911,)
        ),
        hh_sessions=hh_sessions,
    )
    entered = asyncio.Event()
    release = asyncio.Event()

    async def outbound():
        async with hold_user_external_boundary(deletion_database, owner.id):
            entered.set()
            await release.wait()

    holder = asyncio.create_task(outbound())
    await entered.wait()
    suspension = asyncio.create_task(
        operations.suspend_user(admin.id, owner.id)
    )
    await asyncio.sleep(0.05)
    assert not suspension.done()
    release.set()
    await asyncio.wait_for(suspension, timeout=3)
    await holder

    async with deletion_database() as session:
        stored = await session.get(User, owner.id)
        profile = await session.scalar(
            select(SearchProfile).where(SearchProfile.user_id == owner.id)
        )
        account = await session.scalar(
            select(HHAccount).where(HHAccount.user_id == owner.id)
        )
        job = await session.scalar(
            select(SearchJob).where(SearchJob.user_id == owner.id)
        )
        authorization = await session.scalar(
            select(HHAuthorizationSession).where(
                HHAuthorizationSession.user_id == owner.id
            )
        )
        audit = await session.scalar(
            select(AuditEvent).where(
                AuditEvent.event_type == "user_suspended"
            )
        )
    assert stored.state == UserState.SUSPENDED
    assert profile.is_active is False
    assert account.encrypted_session is None
    assert job.state == SearchJobState.FAILED
    assert job.claim_id is None
    assert authorization.status.value == "revoked"
    assert audit.details is None
    assert hh_sessions.calls == [owner.id]


async def test_middleware_allows_only_pending_deletion_commands_for_suspended_owner(
    deletion_database,
):
    owner = await _seed_sensitive_user(deletion_database, telegram_id=12921)
    service, _ = _deletion_service(deletion_database, pending=True)
    token = await service.request_deletion(owner.id)
    await service.confirm_deletion(owner.id, token)
    replacement_token = await service.request_deletion(owner.id)
    middleware = TenantContextMiddleware(UsersRepository(deletion_database))
    handled = []

    async def handler(event, data):
        handled.append(data["user_id"])
        return "handled"

    confirm = type(
        "Event",
        (),
        {
            "from_user": type("TelegramUser", (), {"id": 12921})(),
            "text": "/confirm_delete " + replacement_token,
        },
    )()
    ordinary = type(
        "Event",
        (),
        {
            "from_user": type("TelegramUser", (), {"id": 12921})(),
            "text": "/status",
            "answer": None,
        },
    )()
    assert await middleware(handler, confirm, {}) == "handled"
    assert await middleware(handler, ordinary, {}) is None
    assert handled == [owner.id]
