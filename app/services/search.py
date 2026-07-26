"""Isolated, immutable-profile vacancy discovery orchestration."""

import uuid
from dataclasses import dataclass
from typing import Callable, Tuple

from sqlalchemy import select

from app.enums import HHAccountState, UserState
from app.models import (
    HHAccount,
    Resume,
    ResumeSummaryVersion,
    SearchProfile,
    SearchProfileVersion,
    User,
)
from app.services.hh_sessions import HHSessionStateInvalid
from app.services.resumes import internal_user_id
from vacancy_rules import (
    VacancyDiscoveryBatch,
    is_salary_eligible,
    is_title_eligible,
    is_work_format_eligible,
)


@dataclass(frozen=True)
class ImmutableSearchValues:
    profile_id: uuid.UUID
    profile_version_id: uuid.UUID
    queries: Tuple[str, ...]
    target_titles: Tuple[str, ...]
    hh_area_id: str
    minimum_salary_rub: int
    include_without_salary: bool
    work_formats: Tuple[str, ...]
    resume_id: uuid.UUID
    confirmed_summary_version_id: uuid.UUID


@dataclass(frozen=True)
class SearchResult:
    discovered: int
    created: int
    filtered: int
    failed: int


class SearchUnavailable(RuntimeError):
    """The exact tenant/profile/session snapshot is not eligible to run."""


class SearchService:
    """Open exactly one fresh owner context and perform discovery only."""

    def __init__(
        self,
        session_factory,
        vacancy_repository,
        hh_sessions,
        browser,
        *,
        client_factory=None,
        request_limiter=None,
    ):
        self._session_factory = session_factory
        self._vacancies = vacancy_repository
        self._hh_sessions = hh_sessions
        self._browser = browser
        self._client_factory = client_factory
        self._request_limiter = request_limiter

    async def _load_snapshot(self, user_id, profile_version_id):
        user_id = internal_user_id(user_id)
        try:
            profile_version_id = (
                profile_version_id
                if isinstance(profile_version_id, uuid.UUID)
                else uuid.UUID(profile_version_id)
            )
        except (AttributeError, TypeError, ValueError) as exc:
            raise ValueError("profile_version_id must be an internal UUID") from exc
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(
                        SearchProfileVersion,
                        SearchProfile,
                        Resume.current_summary_version_id,
                    )
                    .join(
                        SearchProfile,
                        (SearchProfile.id == SearchProfileVersion.profile_id)
                        & (SearchProfile.user_id == user_id),
                    )
                    .join(
                        User,
                        (User.id == user_id)
                        & (User.id == SearchProfileVersion.user_id),
                    )
                    .join(
                        HHAccount,
                        HHAccount.user_id == user_id,
                    )
                    .join(
                        Resume,
                        (Resume.id == SearchProfileVersion.resume_id)
                        & (Resume.user_id == user_id),
                    )
                    .where(
                        SearchProfileVersion.id == profile_version_id,
                        SearchProfileVersion.user_id == user_id,
                        SearchProfile.is_active.is_(True),
                        SearchProfile.archived_at.is_(None),
                        User.state == UserState.READY,
                        HHAccount.state == HHAccountState.CONNECTED,
                        Resume.archived_at.is_(None),
                        Resume.current_summary_version_id.is_not(None),
                    )
                )
            ).first()
            if row is None:
                raise SearchUnavailable(
                    "profile version is unavailable for this owner"
                )
            version, profile, summary_version_id = row
            summary_exists = await session.scalar(
                select(ResumeSummaryVersion.id).where(
                    ResumeSummaryVersion.id == summary_version_id,
                    ResumeSummaryVersion.user_id == user_id,
                    ResumeSummaryVersion.resume_id == version.resume_id,
                )
            )
            if summary_exists is None:
                raise SearchUnavailable(
                    "confirmed summary version is unavailable"
                )
            if (
                not isinstance(version.queries, list)
                or not 1 <= len(version.queries) <= 20
                or any(
                    not isinstance(query, str)
                    or not query.strip()
                    or len(query) > 200
                    for query in version.queries
                )
                or not isinstance(version.target_titles, list)
                or len(version.target_titles) > 50
                or any(
                    not isinstance(title, str) or len(title) > 200
                    for title in version.target_titles
                )
            ):
                raise SearchUnavailable("immutable search values are invalid")
        return ImmutableSearchValues(
            profile_id=profile.id,
            profile_version_id=version.id,
            queries=tuple(version.queries),
            target_titles=tuple(version.target_titles),
            hh_area_id=version.hh_area_id,
            minimum_salary_rub=version.minimum_salary_rub or 0,
            include_without_salary=version.include_without_salary,
            work_formats=tuple(version.work_formats),
            resume_id=version.resume_id,
            confirmed_summary_version_id=summary_version_id,
        )

    async def run_profile_search(self, user_id, profile_version_id):
        user_id = internal_user_id(user_id)
        values = await self._load_snapshot(user_id, profile_version_id)
        session_snapshot = None
        try:
            load_snapshot = getattr(
                self._hh_sessions, "load_storage_snapshot", None
            )
            if load_snapshot is None:
                storage_state = await self._hh_sessions.load_storage_state(
                    user_id
                )
            else:
                session_snapshot = await load_snapshot(user_id)
                storage_state = session_snapshot.storage_state
        except HHSessionStateInvalid as exc:
            await self._pause_owner(
                user_id,
                "reauth_required",
                expected_generation=exc.expected_generation,
                expected_ciphertext_hash=exc.expected_ciphertext_hash,
            )
            raise SearchUnavailable("owner HH session requires reauthentication")

        context = await self._browser.new_context(storage_state=storage_state)
        try:
            if self._client_factory is None:
                from hh_client import HHDiscoveryClient

                async def request_gate():
                    if self._request_limiter is not None:
                        await self._request_limiter.wait(user_id)

                client = HHDiscoveryClient(
                    context=context,
                    search_values=values,
                    request_gate=request_gate,
                )
            else:
                client = self._client_factory(context, values)
            try:
                discovery = await client.discover()
                if isinstance(discovery, VacancyDiscoveryBatch):
                    records = discovery.records
                    failures = discovery.failures
                else:
                    records = tuple(discovery)
                    failures = ()
            except Exception as exc:
                from hh_client import HHCaptchaDetected, HHReauthenticationRequired

                if isinstance(exc, HHCaptchaDetected):
                    await self._pause_owner_from_snapshot(
                        user_id, "captcha", session_snapshot
                    )
                elif isinstance(exc, HHReauthenticationRequired):
                    await self._pause_owner_from_snapshot(
                        user_id, "reauth_required", session_snapshot
                    )
                raise

            created = 0
            filtered = 0
            failed = 0
            for record in records:
                reason = None
                if not is_title_eligible(record.title, values.target_titles):
                    reason = "title"
                elif not is_salary_eligible(
                    record.salary,
                    values.minimum_salary_rub,
                    include_without_salary=values.include_without_salary,
                ):
                    reason = "salary"
                elif not is_work_format_eligible(
                    record.work_format, values.work_formats
                ):
                    reason = "work_format"
                write = await self._vacancies.record_discovery(
                    user_id,
                    values.profile_version_id,
                    values.confirmed_summary_version_id,
                    values.resume_id,
                    record,
                    filtered_reason=reason,
                )
                created += int(write.created)
                filtered += int(
                    (write.created or write.recovered)
                    and reason is not None
                )
            for failure in failures:
                write = await self._vacancies.record_discovery_failure(
                    user_id,
                    values.profile_version_id,
                    values.confirmed_summary_version_id,
                    values.resume_id,
                    failure,
                )
                created += int(write.created)
                failed += int(write.created)
            return SearchResult(
                discovered=len(records) + len(failures),
                created=created,
                filtered=filtered,
                failed=failed,
            )
        finally:
            try:
                await context.close()
            finally:
                await self._mark_last_run(user_id, values.profile_id)

    async def _pause_owner_from_snapshot(self, user_id, reason, snapshot):
        await self._pause_owner(
            user_id,
            reason,
            expected_generation=(
                snapshot.session_generation if snapshot is not None else None
            ),
            expected_ciphertext_hash=(
                snapshot.session_ciphertext_hash
                if snapshot is not None
                else None
            ),
        )

    async def _pause_owner(
        self,
        user_id,
        reason,
        *,
        expected_generation=None,
        expected_ciphertext_hash=None,
    ):
        pause = getattr(self._hh_sessions, "pause_owner", None)
        if pause is not None:
            if expected_generation is None:
                await pause(user_id, reason)
            else:
                await pause(
                    user_id,
                    reason,
                    expected_generation=expected_generation,
                    expected_ciphertext_hash=expected_ciphertext_hash,
                )

    async def _mark_last_run(self, user_id, profile_id):
        from sqlalchemy import func, update

        async with self._session_factory() as session:
            async with session.begin():
                await session.execute(
                    update(SearchProfile)
                    .where(
                        SearchProfile.id == profile_id,
                        SearchProfile.user_id == user_id,
                    )
                    .values(last_run_at=func.clock_timestamp())
                )


async def run_profile_search(user_id, profile_version_id, *, service):
    """Public dependency-explicit interface used by non-ARQ callers."""

    return await service.run_profile_search(user_id, profile_version_id)
