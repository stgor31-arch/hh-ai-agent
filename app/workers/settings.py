"""Bounded ARQ worker settings for browser-backed discovery."""

import os

from arq import func
from arq.connections import RedisSettings
from arq.cron import cron

from app.config import get_settings
from app.workers.scheduler import (
    RedisOwnerRequestLimiter,
    SearchScheduleRepository,
    SearchScheduler,
    enqueue_due_profiles,
)
from app.workers.search_jobs import run_profile_search


async def _launch_search_browser():
    from playwright.async_api import async_playwright

    playwright = await async_playwright().start()
    try:
        browser = await playwright.chromium.launch(headless=True)
    except BaseException:
        await playwright.stop()
        raise
    return playwright, browser


async def startup(ctx):
    """Construct all search-worker dependencies in the ARQ worker context."""

    settings = ctx.get("search_settings") or get_settings()
    session_factory = ctx.get("search_session_factory")
    if session_factory is None:
        from app.db import async_session_factory

        session_factory = async_session_factory
    browser_factory = ctx.get("search_browser_factory") or _launch_search_browser
    playwright, browser = await browser_factory()

    from app.repositories.vacancies import VacancyRepository
    from app.services.hh_sessions import HHSessions
    from app.services.search import SearchService

    hh_sessions = ctx.get("search_hh_sessions") or HHSessions(
        session_factory,
        public_base_url=settings.public_base_url,
    )
    schedule_repository = SearchScheduleRepository(session_factory)
    request_limiter = RedisOwnerRequestLimiter(ctx["redis"])
    ctx.update(
        {
            "search_schedule_repository": schedule_repository,
            "search_service": SearchService(
                session_factory,
                VacancyRepository(session_factory),
                hh_sessions,
                browser,
                request_limiter=request_limiter,
            ),
            "search_scheduler": SearchScheduler(
                schedule_repository,
                ctx["redis"],
                job_timeout_seconds=WorkerSettings.job_timeout,
                uniqueness_ttl_seconds=WorkerSettings.uniqueness_ttl_seconds,
            ),
            "search_job_timeout_seconds": WorkerSettings.job_timeout,
            "_search_hh_sessions": hh_sessions,
            "_search_playwright": playwright,
            "_search_browser": browser,
        }
    )
    from app.observability import configure_logging
    from app.workers.heartbeats import start_worker_heartbeat
    from app.workers.readiness import mark_service_ready, verify_database_ready

    configure_logging()
    if getattr(settings, "environment", "development") == "production":
        await verify_database_ready(session_factory)
    await start_worker_heartbeat(ctx, "search-worker")
    mark_service_ready("search-worker")


async def shutdown(ctx):
    """Close only browser resources owned by this worker process."""

    from app.workers.cleanup import cleanup_owned
    from app.workers.heartbeats import stop_worker_heartbeat

    browser = ctx.pop("_search_browser", None)
    playwright = ctx.pop("_search_playwright", None)

    async def close_browser():
        if browser is not None:
            await browser.close()

    async def stop_playwright():
        if playwright is not None:
            await playwright.stop()

    await cleanup_owned(
        close_browser,
        stop_playwright,
        lambda: stop_worker_heartbeat(ctx),
    )


class WorkerSettings:
    functions = [func(run_profile_search, max_tries=25)]
    cron_jobs = [
        cron(
            enqueue_due_profiles,
            second={0, 30},
            run_at_startup=True,
            unique=True,
            timeout=60,
        )
    ]
    max_jobs = 2
    queue_read_limit = 2
    job_timeout = 600
    max_tries = 1
    keep_result = 0
    uniqueness_ttl_seconds = 900
    redis_settings = RedisSettings.from_dsn(
        os.environ.get("REDIS_URL", "redis://localhost:6379/0")
    )
    on_startup = startup
    on_shutdown = shutdown
