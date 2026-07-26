import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.workers.scheduler import SearchScheduler, deterministic_jitter_seconds
from app.workers.settings import WorkerSettings
from vacancy_rules import SalaryData, is_salary_eligible


class StrictRedis:
    def __init__(self):
        self.keys = {}
        self.jobs = []

    async def set(self, key, value, *, nx, ex):
        assert nx is True
        assert isinstance(ex, int)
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

    async def schedule_due(self, *, interval_seconds, jitter):
        self.claim_calls += 1
        await asyncio.sleep(0)
        rows, self.due = self.due, []
        return rows

    async def jobs_needing_enqueue(self):
        return []

    async def mark_enqueued(self, job_id):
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


def test_deterministic_jitter_is_stable_bounded_and_preserves_exact_base_interval():
    profile_id = uuid.UUID("00000000-0000-0000-0000-000000000077")

    jitter = deterministic_jitter_seconds(profile_id)

    assert jitter == deterministic_jitter_seconds(profile_id)
    assert -180 <= jitter <= 180
    assert 1620 <= 1800 + jitter <= 1980


def test_worker_settings_bound_browser_context_concurrency_and_timeout():
    assert 1 <= WorkerSettings.max_jobs <= 4
    assert WorkerSettings.job_timeout > 0
    assert WorkerSettings.uniqueness_ttl_seconds > WorkerSettings.job_timeout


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
