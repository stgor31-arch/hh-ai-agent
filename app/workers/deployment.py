"""Narrow ARQ settings used by isolated Compose processes."""

import os

from arq import func
from arq.connections import RedisSettings

from app.workers.settings import WorkerSettings
from app.workers.submission_jobs import SubmissionWorkerSettings
from app.workers.scheduler import SearchScheduleRepository, SearchScheduler


async def deployment_noop(_ctx):
    """Registered only so the scheduler/AI queues fail closed until jobs exist."""

    return None


async def scheduler_startup(ctx):
    """Build scheduling-only dependencies without opening a browser."""

    from app.db import async_session_factory

    repository = SearchScheduleRepository(async_session_factory)
    ctx["search_scheduler"] = SearchScheduler(
        repository,
        ctx["redis"],
        job_timeout_seconds=WorkerSettings.job_timeout,
        uniqueness_ttl_seconds=WorkerSettings.uniqueness_ttl_seconds,
    )


class SchedulerWorkerSettings:
    functions = [func(deployment_noop)]
    cron_jobs = WorkerSettings.cron_jobs + SubmissionWorkerSettings.cron_jobs
    max_jobs = 1
    queue_read_limit = 1
    keep_result = 0
    queue_name = "hh-scheduler"
    redis_settings = RedisSettings.from_dsn(os.environ["REDIS_URL"])
    on_startup = scheduler_startup


class SearchWorkerSettings(WorkerSettings):
    cron_jobs = []


class DeployedSubmissionWorkerSettings(SubmissionWorkerSettings):
    pass


class AIWorkerSettings:
    functions = [func(deployment_noop)]
    max_jobs = 1
    queue_read_limit = 1
    keep_result = 0
    queue_name = "hh-ai"
    redis_settings = RedisSettings.from_dsn(os.environ["REDIS_URL"])
