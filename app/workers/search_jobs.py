"""ARQ adapter for one durable, owner-bound profile search."""

import re

from arq import Retry

from app.workers.scheduler import SearchJobDeferred


_FAILURE_CODE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


def _failure_code(exc):
    name = exc.__class__.__name__
    value = re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()
    value = re.sub(r"[^a-z0-9_]", "_", value)[:64]
    return value if _FAILURE_CODE.fullmatch(value) else "search_failed"


async def run_profile_search(ctx, job_id, user_id, profile_version_id):
    """Claim PostgreSQL work before opening a browser; stale duplicates no-op."""

    schedules = ctx["search_schedule_repository"]
    claim = await schedules.claim_job(
        job_id,
        user_id,
        profile_version_id,
        lease_seconds=ctx.get("search_job_timeout_seconds", 600),
    )
    if isinstance(claim, SearchJobDeferred):
        raise Retry(defer=claim.retry_after_seconds)
    if claim is None:
        return None
    try:
        result = await ctx["search_service"].run_profile_search(
            claim.user_id, claim.profile_version_id
        )
    except Exception as exc:
        await schedules.complete_job(claim, failure_code=_failure_code(exc))
        raise
    completed = await schedules.complete_job(claim)
    if not completed:
        raise RuntimeError("search job lease expired before completion")
    return result
