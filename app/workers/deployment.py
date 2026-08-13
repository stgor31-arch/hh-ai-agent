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

    from app.config import get_settings
    from app.db import async_session_factory

    repository = SearchScheduleRepository(async_session_factory)
    ctx["search_scheduler"] = SearchScheduler(
        repository,
        ctx["redis"],
        job_timeout_seconds=WorkerSettings.job_timeout,
        uniqueness_ttl_seconds=WorkerSettings.uniqueness_ttl_seconds,
    )
    from app.observability import configure_logging
    from app.workers.heartbeats import start_worker_heartbeat
    from app.workers.readiness import mark_service_ready, verify_database_ready

    configure_logging()
    if get_settings().environment == "production":
        await verify_database_ready(async_session_factory)
    await start_worker_heartbeat(ctx, "scheduler")
    mark_service_ready("scheduler")


async def scheduler_shutdown(ctx):
    from app.workers.heartbeats import stop_worker_heartbeat

    await stop_worker_heartbeat(ctx)


class SchedulerWorkerSettings:
    functions = [func(deployment_noop)]
    cron_jobs = WorkerSettings.cron_jobs + SubmissionWorkerSettings.cron_jobs
    max_jobs = 1
    queue_read_limit = 1
    keep_result = 0
    queue_name = "hh-scheduler"
    redis_settings = RedisSettings.from_dsn(os.environ["REDIS_URL"])
    on_startup = scheduler_startup
    on_shutdown = scheduler_shutdown


class SearchWorkerSettings(WorkerSettings):
    cron_jobs = []


class DeployedSubmissionWorkerSettings(SubmissionWorkerSettings):
    pass
