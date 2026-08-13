import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from arq import Retry
from arq.connections import RedisSettings
from arq.worker import Worker

from app.workers.scheduler import (
    RedisOwnerRequestLimiter,
    SearchJobDeferred,
    SearchScheduler,
    deterministic_jitter_seconds,
    enqueue_due_profiles,
)
from app.workers.settings import WorkerSettings
from app.workers.search_jobs import run_profile_search
from vacancy_rules import SalaryData, is_salary_eligible


class StrictRedis:
    def __init__(self):
        self.keys = {}
        self.jobs = []

    async def set(self, key, value, *, nx, ex):
        assert isinstance(ex, int)
        if key.startswith("heartbeat:"):
            assert nx is False
            self.keys[key] = (value, ex)
            return True
        assert nx is True
        if key in self.keys:
            return False
        self.keys[key] = (value, ex)
        return True

    async def delete(self, key):
        self.keys.pop(key, None)

    async def enqueue_job(self, function, *args, **kwargs):
        self.jobs.append((function, args, kwargs))
        return SimpleNamespace(job_id=kwargs["_job_id"])


class DueRepository:
    def __init__(self, due):
        self.due = list(due)
        self.claim_calls = 0
        self.marked = []

    async def schedule_due(self, *, interval_seconds, jitter):
        self.claim_calls += 1
        await asyncio.sleep(0)
        rows, self.due = self.due, []
        return rows

    async def jobs_needing_enqueue(self):
        return []

    async def mark_enqueued(self, job_id, user_id):
        self.marked.append((job_id, user_id))
        return True


@pytest.mark.asyncio
async def test_scheduler_enqueues_each_due_profile_once_under_concurrency():
    user_id = uuid.uuid4()
    version_id = uuid.uuid4()
    job_id = uuid.uuid4()
    slot = datetime(2026, 7, 24, 10, tzinfo=timezone.utc)
    repository = DueRepository(
        [
            SimpleNamespace(
                id=job_id,
                user_id=user_id,
                profile_version_id=version_id,
                scheduled_slot=slot,
            )
        ]
    )
    redis = StrictRedis()
    scheduler = SearchScheduler(repository, redis)

    await asyncio.gather(
        scheduler.enqueue_due_profiles(slot),
        scheduler.enqueue_due_profiles(slot),
    )

    assert len(redis.jobs) == 1
    assert redis.jobs[0][0] == "run_profile_search"
    assert redis.jobs[0][1] == (str(job_id), str(user_id), str(version_id))
    key = "search:%s:%s" % (version_id, slot.isoformat())
    assert redis.jobs[0][2]["_job_id"] == key
    assert redis.keys[key][1] > scheduler.job_timeout_seconds
    assert repository.marked == [(job_id, user_id)]


def test_deterministic_jitter_is_stable_bounded_and_preserves_exact_base_interval():
    profile_id = uuid.UUID("00000000-0000-0000-0000-000000000077")

    jitter = deterministic_jitter_seconds(profile_id)

    assert jitter == deterministic_jitter_seconds(profile_id)
    assert -180 <= jitter <= 180
    assert 1620 <= 1800 + jitter <= 1980


@pytest.mark.asyncio
async def test_worker_settings_bound_browser_context_concurrency_and_timeout():
    assert 1 <= WorkerSettings.max_jobs <= 4
    assert WorkerSettings.job_timeout > 0
    assert WorkerSettings.uniqueness_ttl_seconds > WorkerSettings.job_timeout
    assert isinstance(WorkerSettings.redis_settings, RedisSettings)
    assert WorkerSettings.on_startup is not None
    assert WorkerSettings.on_shutdown is not None
    assert len(WorkerSettings.cron_jobs) == 1
    assert WorkerSettings.cron_jobs[0].coroutine is enqueue_due_profiles

    worker = Worker(
        functions=WorkerSettings.functions,
        cron_jobs=WorkerSettings.cron_jobs,
        redis_settings=WorkerSettings.redis_settings,
        on_startup=WorkerSettings.on_startup,
        on_shutdown=WorkerSettings.on_shutdown,
        handle_signals=False,
    )
    assert "run_profile_search" in worker.functions
    assert worker.functions["run_profile_search"].max_tries >= 21


@pytest.mark.asyncio
async def test_owner_request_limiter_spaces_requests_per_tenant(monkeypatch):
    class RateRedis:
        def __init__(self):
            self.calls = []
            self.results = iter((True, False, True))

        async def set(self, key, value, *, nx, px):
            self.calls.append((key, value, nx, px))
            return next(self.results)

    redis = RateRedis()
    limiter = RedisOwnerRequestLimiter(redis, interval_seconds=1.25)
    user_id = uuid.uuid4()
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr("app.workers.scheduler.asyncio.sleep", fake_sleep)

    await limiter.wait(user_id)
    await limiter.wait(user_id)

    assert [call[0] for call in redis.calls] == [
        "hh-request:%s" % user_id,
        "hh-request:%s" % user_id,
        "hh-request:%s" % user_id,
    ]
    assert all(call[2:] == (True, 1250) for call in redis.calls)
    assert sleeps == [0.1]


@pytest.mark.asyncio
async def test_worker_startup_populates_the_actual_arq_context_contract():
    class Resource:
        def __init__(self):
            self.closed = False
            self.close_calls = 0

        async def close(self):
            self.closed = True
            self.close_calls += 1

        async def stop(self):
            self.closed = True
            self.close_calls += 1

        async def shutdown(self):
            self.closed = True

    browser = Resource()
    playwright = Resource()
    hh_sessions = Resource()

    async def browser_factory():
        return playwright, browser

    ctx = {
        "redis": StrictRedis(),
        "search_settings": SimpleNamespace(
            public_base_url="https://service.example"
        ),
        "search_session_factory": object(),
        "search_browser_factory": browser_factory,
        "search_hh_sessions": hh_sessions,
    }

    await WorkerSettings.on_startup(ctx)

    assert ctx["search_schedule_repository"] is not None
    assert ctx["search_service"] is not None
    assert ctx["search_scheduler"] is not None
    assert ctx["search_job_timeout_seconds"] == WorkerSettings.job_timeout

    await WorkerSettings.on_shutdown(ctx)
    await WorkerSettings.on_shutdown(ctx)

    assert browser.closed
    assert playwright.closed
    assert browser.close_calls == 1
    assert playwright.close_calls == 1
    assert not hh_sessions.closed


@pytest.mark.asyncio
async def test_busy_owner_job_is_deferred_in_arq_instead_of_consumed():
    class BusySchedules:
        async def claim_job(
            self, job_id, user_id, profile_version_id, **_kwargs
        ):
            return SearchJobDeferred(
                uuid.UUID(job_id),
                uuid.UUID(user_id),
                uuid.UUID(profile_version_id),
            )

    class SearchService:
        async def run_profile_search(self, *_args):
            raise AssertionError("a deferred owner job must not open a browser")

    ctx = {
        "search_schedule_repository": BusySchedules(),
        "search_service": SearchService(),
        "search_job_timeout_seconds": 600,
    }

    with pytest.raises(Retry) as caught:
        await run_profile_search(
            ctx, str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        )

    assert caught.value.defer_score == 30_000


def test_profile_salary_policy_honors_explicit_without_salary_setting():
    assert not is_salary_eligible(
        None, 290_000, include_without_salary=False
    )
    assert is_salary_eligible(
        None, 290_000, include_without_salary=True
    )
    assert not is_salary_eligible(
        SalaryData(None, 289_999, "RUB", "до 289 999 ₽"),
        290_000,
        include_without_salary=True,
    )
    assert is_salary_eligible(
        SalaryData(None, 290_000, "RUB", "до 290 000 ₽"),
        290_000,
        include_without_salary=False,
    )


@pytest.mark.asyncio
async def test_enqueue_failure_releases_uniqueness_key_for_durable_retry():
    class FailingRedis(StrictRedis):
        async def enqueue_job(self, function, *args, **kwargs):
            raise OSError("redis queue unavailable")

    version_id = uuid.uuid4()
    slot = datetime(2026, 7, 24, 10, tzinfo=timezone.utc)
    repository = DueRepository(
        [
            SimpleNamespace(
                id=uuid.uuid4(),
                user_id=uuid.uuid4(),
                profile_version_id=version_id,
                scheduled_slot=slot,
            )
        ]
    )
    redis = FailingRedis()
    scheduler = SearchScheduler(repository, redis)

    with pytest.raises(OSError, match="queue unavailable"):
        await scheduler.enqueue_due_profiles(slot)

    assert redis.keys == {}
