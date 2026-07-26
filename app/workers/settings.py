"""Bounded ARQ worker settings for browser-backed discovery."""

from app.config import get_settings
from app.workers.search_jobs import run_profile_search


class WorkerSettings:
    functions = [run_profile_search]
    max_jobs = 2
    queue_read_limit = 2
    job_timeout = 600
    max_tries = 1
    keep_result = 0
    uniqueness_ttl_seconds = 900

    @staticmethod
    def redis_settings():
        from arq.connections import RedisSettings

        return RedisSettings.from_dsn(get_settings().redis_url)
