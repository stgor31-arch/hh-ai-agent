"""PostgreSQL-authoritative profile scheduling with Redis wake-ups."""

import asyncio
import hashlib
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert

from app.enums import HHAccountState, SearchJobState, UserState
from app.models import (
    HHAccount,
    Resume,
    SearchJob,
    SearchProfile,
    SearchProfileVersion,
    User,
)


SEARCH_INTERVAL_SECONDS = 1800
SEARCH_JITTER_SECONDS = 180
DEFAULT_JOB_TIMEOUT_SECONDS = 600
DEFAULT_UNIQUENESS_TTL_SECONDS = 900
_DISPATCH_STALE_SECONDS = 660
DEFAULT_REQUEST_INTERVAL_SECONDS = 1.0
DEFAULT_REQUEST_WAIT_SECONDS = 30.0
OWNER_BUSY_RETRY_SECONDS = 30


def deterministic_jitter_seconds(profile_id) -> int:
    """Map a stable profile UUID into every integer in [-180, 180]."""

    try:
        profile_id = (
            profile_id
            if isinstance(profile_id, uuid.UUID)
            else uuid.UUID(str(profile_id))
        )
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError("profile_id must be an internal UUID") from exc
    digest = hashlib.sha256(profile_id.bytes).digest()
    return int.from_bytes(digest[:4], "big") % 361 - SEARCH_JITTER_SECONDS


def _aware_utc(value):
    if value is None:
        return None
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
    ):
        raise ValueError("now_utc must be timezone-aware")
    return value.astimezone(timezone.utc)


def _owner_advisory_key(user_id: uuid.UUID) -> int:
    value = int.from_bytes(user_id.bytes[:8], "big", signed=False)
    return value if value < 2**63 else value - 2**64


class RedisOwnerRequestLimiter:
    """Space browser navigations for one HH account across worker processes."""

    def __init__(
        self,
        redis,
        *,
        interval_seconds=DEFAULT_REQUEST_INTERVAL_SECONDS,
        max_wait_seconds=DEFAULT_REQUEST_WAIT_SECONDS,
    ):
        if not isinstance(interval_seconds, (int, float)) or interval_seconds <= 0:
            raise ValueError("request interval must be positive")
        if not isinstance(max_wait_seconds, (int, float)) or max_wait_seconds <= 0:
            raise ValueError("request wait must be positive")
        self._redis = redis
        self._interval_seconds = float(interval_seconds)
        self._max_wait_seconds = float(max_wait_seconds)

    async def wait(self, user_id) -> None:
        user_id = uuid.UUID(str(user_id))
        key = "hh-request:%s" % user_id
        deadline = time.monotonic() + self._max_wait_seconds
        ttl_ms = max(1, round(self._interval_seconds * 1000))
        while True:
            acquired = await self._redis.set(
                key, uuid.uuid4().hex, nx=True, px=ttl_ms
            )
            if acquired:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("HH per-owner request limiter timed out")
            await asyncio.sleep(min(self._interval_seconds, remaining, 0.1))


@dataclass(frozen=True)
class SearchJobClaim:
    job_id: uuid.UUID
    user_id: uuid.UUID
    profile_version_id: uuid.UUID
    claim_id: uuid.UUID


@dataclass(frozen=True)
class SearchJobDeferred:
    job_id: uuid.UUID
    user_id: uuid.UUID
    profile_version_id: uuid.UUID
    retry_after_seconds: int = OWNER_BUSY_RETRY_SECONDS
    deferred: bool = True


class SearchScheduleRepository:
    """Use PostgreSQL clock and row locks for every scheduling decision."""

    def __init__(self, session_factory, *, batch_size=100):
        self._session_factory = session_factory
        self._batch_size = batch_size

    async def schedule_due(self, *, interval_seconds, jitter):
        if interval_seconds != SEARCH_INTERVAL_SECONDS:
            raise ValueError("search interval must be exactly 1800 seconds")
        async with self._session_factory() as session:
            async with session.begin():
                now = await session.scalar(select(func.clock_timestamp()))
                profiles = list(
                    await session.scalars(
                        select(SearchProfile)
                        .join(User, User.id == SearchProfile.user_id)
                        .join(
                            HHAccount,
                            HHAccount.user_id == SearchProfile.user_id,
                        )
                        .join(
                            SearchProfileVersion,
                            SearchProfileVersion.id
                            == SearchProfile.current_version_id,
                        )
                        .join(
                            Resume,
                            (Resume.id == SearchProfileVersion.resume_id)
                            & (
                                Resume.user_id
                                == SearchProfileVersion.user_id
                            ),
                        )
                        .where(
                            SearchProfile.is_active.is_(True),
                            SearchProfile.archived_at.is_(None),
                            SearchProfile.next_run_at.is_not(None),
                            SearchProfile.next_run_at <= now,
                            User.state == UserState.READY,
                            HHAccount.state == HHAccountState.CONNECTED,
                            HHAccount.encrypted_session.is_not(None),
                            HHAccount.session_expires_at > now,
                            Resume.archived_at.is_(None),
                            Resume.current_summary_version_id.is_not(None),
                        )
                        .order_by(
                            SearchProfile.next_run_at, SearchProfile.id
                        )
                        .limit(self._batch_size)
                        .with_for_update(
                            skip_locked=True, of=SearchProfile
                        )
                    )
                )
                created_ids = []
                for profile in profiles:
                    scheduled_slot = profile.next_run_at
                    row_id = await session.scalar(
                        insert(SearchJob)
                        .values(
                            user_id=profile.user_id,
                            profile_id=profile.id,
                            profile_version_id=profile.current_version_id,
                            scheduled_slot=scheduled_slot,
                        )
                        .on_conflict_do_nothing(
                            index_elements=(
                                SearchJob.profile_version_id,
                                SearchJob.scheduled_slot,
                            )
                        )
                        .returning(SearchJob.id)
                    )
                    if row_id is not None:
                        created_ids.append(row_id)
                    profile.next_run_at = now + timedelta(
                        seconds=interval_seconds + jitter(profile.id)
                    )
                if not created_ids:
                    return []
                return list(
                    await session.scalars(
                        select(SearchJob)
                        .where(SearchJob.id.in_(created_ids))
                        .order_by(SearchJob.scheduled_slot, SearchJob.id)
                    )
                )

    async def jobs_needing_enqueue(self):
        async with self._session_factory() as session:
            now = await session.scalar(select(func.clock_timestamp()))
            stale = now - timedelta(seconds=_DISPATCH_STALE_SECONDS)
            return list(
                await session.scalars(
                    select(SearchJob)
                    .where(
                        or_(
                            SearchJob.state == SearchJobState.SCHEDULED,
                            (
                                (SearchJob.state == SearchJobState.QUEUED)
                                & (SearchJob.enqueued_at < stale)
                            ),
                            (
                                (SearchJob.state == SearchJobState.RUNNING)
                                & (SearchJob.lease_expires_at <= now)
                            ),
                        )
                    )
                    .order_by(SearchJob.scheduled_slot, SearchJob.id)
                    .limit(self._batch_size)
                )
            )

    async def mark_enqueued(self, job_id, user_id):
        job_id = uuid.UUID(str(job_id))
        user_id = uuid.UUID(str(user_id))
        async with self._session_factory() as session:
            async with session.begin():
                result = await session.execute(
                    update(SearchJob)
                    .where(
                        SearchJob.id == job_id,
                        SearchJob.user_id == user_id,
                        SearchJob.state.in_(
                            (
                                SearchJobState.SCHEDULED,
                                SearchJobState.QUEUED,
                            )
                        ),
                    )
                    .values(
                        state=SearchJobState.QUEUED,
                        enqueued_at=func.clock_timestamp(),
                    )
                )
                return result.rowcount == 1

    async def claim_job(
        self,
        job_id,
        user_id,
        profile_version_id,
        *,
        lease_seconds=DEFAULT_JOB_TIMEOUT_SECONDS,
    ):
        job_id = uuid.UUID(str(job_id))
        user_id = uuid.UUID(str(user_id))
        profile_version_id = uuid.UUID(str(profile_version_id))
        claim_id = uuid.uuid4()
        async with self._session_factory() as session:
            async with session.begin():
                await session.execute(
                    select(
                        func.pg_advisory_xact_lock(
                            _owner_advisory_key(user_id)
                        )
                    )
                )
                now = await session.scalar(select(func.clock_timestamp()))
                active_owner_job = await session.scalar(
                    select(SearchJob.id)
                    .where(
                        SearchJob.user_id == user_id,
                        SearchJob.id != job_id,
                        SearchJob.state == SearchJobState.RUNNING,
                        SearchJob.lease_expires_at > now,
                    )
                    .limit(1)
                )
                if active_owner_job is not None:
                    return SearchJobDeferred(
                        job_id=job_id,
                        user_id=user_id,
                        profile_version_id=profile_version_id,
                    )
                result = await session.execute(
                    update(SearchJob)
                    .where(
                        SearchJob.id == job_id,
                        SearchJob.user_id == user_id,
                        SearchJob.profile_version_id == profile_version_id,
                        or_(
                            SearchJob.state.in_(
                                (
                                    SearchJobState.SCHEDULED,
                                    SearchJobState.QUEUED,
                                )
                            ),
                            (
                                (SearchJob.state == SearchJobState.RUNNING)
                                & (SearchJob.lease_expires_at <= now)
                            ),
                        ),
                    )
                    .values(
                        state=SearchJobState.RUNNING,
                        claim_id=claim_id,
                        claimed_at=now,
                        lease_expires_at=now + timedelta(seconds=lease_seconds),
                        attempt_count=SearchJob.attempt_count + 1,
                        failure_code=None,
                    )
                )
                if result.rowcount != 1:
                    return None
                return SearchJobClaim(
                    job_id=job_id,
                    user_id=user_id,
                    profile_version_id=profile_version_id,
                    claim_id=claim_id,
                )

    async def complete_job(self, claim, *, failure_code=None):
        state = (
            SearchJobState.FAILED
            if failure_code is not None
            else SearchJobState.SUCCEEDED
        )
        async with self._session_factory() as session:
            async with session.begin():
                result = await session.execute(
                    update(SearchJob)
                    .where(
                        SearchJob.id == claim.job_id,
                        SearchJob.user_id == claim.user_id,
                        SearchJob.profile_version_id
                        == claim.profile_version_id,
                        SearchJob.claim_id == claim.claim_id,
                        SearchJob.state == SearchJobState.RUNNING,
                        SearchJob.lease_expires_at > func.clock_timestamp(),
                    )
                    .values(
                        state=state,
                        lease_expires_at=None,
                        completed_at=func.clock_timestamp(),
                        failure_code=failure_code,
                    )
                )
                return result.rowcount == 1


class SearchScheduler:
    """Persist first, use Redis NX only to wake one bounded worker."""

    def __init__(
        self,
        repository,
        redis,
        *,
        job_timeout_seconds=DEFAULT_JOB_TIMEOUT_SECONDS,
        uniqueness_ttl_seconds=DEFAULT_UNIQUENESS_TTL_SECONDS,
    ):
        if uniqueness_ttl_seconds <= job_timeout_seconds:
            raise ValueError("Redis uniqueness TTL must exceed job timeout")
        self._repository = repository
        self._redis = redis
        self.job_timeout_seconds = job_timeout_seconds
        self.uniqueness_ttl_seconds = uniqueness_ttl_seconds

    async def enqueue_due_profiles(self, now_utc=None):
        # The argument is compatibility/observability only. Eligibility and slots
        # always use PostgreSQL clock_timestamp().
        _aware_utc(now_utc)
        created = await self._repository.schedule_due(
            interval_seconds=SEARCH_INTERVAL_SECONDS,
            jitter=deterministic_jitter_seconds,
        )
        pending = list(created)
        known = {job.id for job in pending}
        for job in await self._repository.jobs_needing_enqueue():
            if job.id not in known:
                pending.append(job)
        enqueued = 0
        for job in pending:
            key = "search:%s:%s" % (
                job.profile_version_id,
                job.scheduled_slot.isoformat(),
            )
            acquired = await self._redis.set(
                key,
                str(job.id),
                nx=True,
                ex=self.uniqueness_ttl_seconds,
            )
            if not acquired:
                continue
            try:
                queued = await self._redis.enqueue_job(
                    "run_profile_search",
                    str(job.id),
                    str(job.user_id),
                    str(job.profile_version_id),
                    _job_id=key,
                    _job_try=1,
                )
                if queued is None:
                    raise RuntimeError("Redis did not acknowledge the search job")
                await self._repository.mark_enqueued(job.id, job.user_id)
                enqueued += 1
            except BaseException:
                await self._redis.delete(key)
                raise
        return enqueued


async def enqueue_due_profiles(ctx, now_utc=None):
    """ARQ cron adapter with explicit injected scheduler dependencies."""

    scheduler = ctx["search_scheduler"]
    return await scheduler.enqueue_due_profiles(now_utc)
