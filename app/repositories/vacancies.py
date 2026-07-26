"""Tenant-scoped idempotent persistence for vacancy discovery."""

import json
import re
import uuid
from dataclasses import dataclass
from typing import Optional, Tuple

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from app.enums import VacancyState
from app.models import Vacancy, VacancyEvent
from app.security import encrypt_bytes
from app.services.resumes import internal_user_id
from vacancy_rules import (
    VacancyData,
    VacancyDiscoveryFailure,
    is_retryable_discovery_failure_code,
)


VACANCY_EXTRACTED_PURPOSE = "vacancy-extracted-v1"
_FAILURE_CODE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


def _internal_uuid(value, name):
    try:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(value)
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError("%s must be an internal UUID" % name) from exc


def _bounded_text(value, maximum, name, *, optional=False):
    if optional and value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("%s must be text" % name)
    normalized = " ".join(value.replace("\x00", "").split())
    if not normalized or len(normalized) > maximum:
        raise ValueError("%s is invalid" % name)
    return normalized


def _payload(data: VacancyData):
    salary = data.salary
    return {
        "description": _bounded_text(data.description, 100_000, "description"),
        "employer": _bounded_text(data.employer, 255, "employer"),
        "location": _bounded_text(data.location, 500, "location"),
        "work_format": data.work_format,
        "salary": (
            None
            if salary is None
            else {
                "currency": salary.currency,
                "display": _bounded_text(salary.display, 255, "salary display"),
                "lower": salary.lower,
                "period": salary.period,
                "upper": salary.upper,
            }
        ),
    }


@dataclass(frozen=True)
class VacancyWrite:
    vacancy: Vacancy
    created: bool
    recovered: bool = False


class VacancyRepository:
    """Never read or write a vacancy without its internal tenant key."""

    def __init__(self, session_factory):
        self._session_factory = session_factory

    async def record_discovery(
        self,
        user_id,
        profile_version_id,
        confirmed_summary_version_id,
        resume_id,
        data: VacancyData,
        *,
        filtered_reason: Optional[str] = None,
    ) -> VacancyWrite:
        user_id = internal_user_id(user_id)
        profile_version_id = _internal_uuid(
            profile_version_id, "profile_version_id"
        )
        confirmed_summary_version_id = _internal_uuid(
            confirmed_summary_version_id, "confirmed_summary_version_id"
        )
        resume_id = _internal_uuid(resume_id, "resume_id")
        if not isinstance(data, VacancyData):
            raise TypeError("data must be VacancyData")
        hh_vacancy_id = _bounded_text(data.job_id, 128, "hh_vacancy_id")
        if not hh_vacancy_id.isdecimal():
            raise ValueError("HH vacancy id must be numeric")
        title = _bounded_text(data.title, 255, "title")
        employer = _bounded_text(data.employer, 255, "employer")
        url = _bounded_text(data.url, 500, "url")
        payload = json.dumps(
            _payload(data),
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        encrypted = encrypt_bytes(
            user_id, payload, purpose=VACANCY_EXTRACTED_PURPOSE
        )
        state = (
            VacancyState.FILTERED
            if filtered_reason is not None
            else VacancyState.FOUND
        )
        async with self._session_factory() as session:
            async with session.begin():
                row_id = await session.scalar(
                    insert(Vacancy)
                    .values(
                        user_id=user_id,
                        hh_vacancy_id=hh_vacancy_id,
                        resume_id=resume_id,
                        profile_version_id=profile_version_id,
                        confirmed_summary_version_id=confirmed_summary_version_id,
                        state=state,
                        title=title,
                        employer_name=employer,
                        hh_url=url,
                        extracted_data_encrypted=encrypted,
                        filtered_at=(
                            func.clock_timestamp()
                            if state == VacancyState.FILTERED
                            else None
                        ),
                    )
                    .on_conflict_do_nothing(
                        index_elements=(
                            Vacancy.user_id,
                            Vacancy.hh_vacancy_id,
                            Vacancy.resume_id,
                        )
                    )
                    .returning(Vacancy.id)
                )
                created = row_id is not None
                vacancy = await session.scalar(
                    select(Vacancy)
                    .where(
                        Vacancy.user_id == user_id,
                        Vacancy.hh_vacancy_id == hh_vacancy_id,
                        Vacancy.resume_id == resume_id,
                    )
                    .with_for_update()
                )
                if vacancy is None:
                    raise RuntimeError("vacancy upsert did not produce a row")
                recovered = False
                if created:
                    await self._record_event(
                        session, vacancy, profile_version_id, "found"
                    )
                    if state == VacancyState.FILTERED:
                        await self._record_event(
                            session, vacancy, profile_version_id, "filtered"
                        )
                elif (
                    vacancy.state == VacancyState.FAILED
                    and is_retryable_discovery_failure_code(
                        vacancy.failure_code
                    )
                    and vacancy.profile_version_id == profile_version_id
                    and vacancy.confirmed_summary_version_id
                    == confirmed_summary_version_id
                ):
                    vacancy.state = state
                    vacancy.title = title
                    vacancy.employer_name = employer
                    vacancy.hh_url = url
                    vacancy.extracted_data_encrypted = encrypted
                    vacancy.failure_code = None
                    if state == VacancyState.FILTERED:
                        vacancy.filtered_at = func.clock_timestamp()
                        await self._record_event(
                            session,
                            vacancy,
                            profile_version_id,
                            "filtered",
                        )
                    recovered = True
            return VacancyWrite(
                vacancy=vacancy,
                created=created,
                recovered=recovered,
            )

    async def record_discovery_failure(
        self,
        user_id,
        profile_version_id,
        confirmed_summary_version_id,
        resume_id,
        failure: VacancyDiscoveryFailure,
    ) -> VacancyWrite:
        """Persist one failed extraction without discarding successful records."""

        user_id = internal_user_id(user_id)
        profile_version_id = _internal_uuid(
            profile_version_id, "profile_version_id"
        )
        confirmed_summary_version_id = _internal_uuid(
            confirmed_summary_version_id, "confirmed_summary_version_id"
        )
        resume_id = _internal_uuid(resume_id, "resume_id")
        if not isinstance(failure, VacancyDiscoveryFailure):
            raise TypeError("failure must be VacancyDiscoveryFailure")
        hh_vacancy_id = _bounded_text(
            failure.job_id, 128, "hh_vacancy_id"
        )
        if not hh_vacancy_id.isdecimal():
            raise ValueError("HH vacancy id must be numeric")
        title = _bounded_text(failure.title, 255, "title")
        url = _bounded_text(failure.url, 500, "url")
        if not _FAILURE_CODE.fullmatch(failure.failure_code):
            raise ValueError("failure_code is invalid")
        async with self._session_factory() as session:
            async with session.begin():
                row_id = await session.scalar(
                    insert(Vacancy)
                    .values(
                        user_id=user_id,
                        hh_vacancy_id=hh_vacancy_id,
                        resume_id=resume_id,
                        profile_version_id=profile_version_id,
                        confirmed_summary_version_id=confirmed_summary_version_id,
                        state=VacancyState.FAILED,
                        title=title,
                        hh_url=url,
                        failure_code=failure.failure_code,
                        terminal_failure_at=func.clock_timestamp(),
                    )
                    .on_conflict_do_nothing(
                        index_elements=(
                            Vacancy.user_id,
                            Vacancy.hh_vacancy_id,
                            Vacancy.resume_id,
                        )
                    )
                    .returning(Vacancy.id)
                )
                created = row_id is not None
                vacancy = await session.scalar(
                    select(Vacancy).where(
                        Vacancy.user_id == user_id,
                        Vacancy.hh_vacancy_id == hh_vacancy_id,
                        Vacancy.resume_id == resume_id,
                    )
                )
                if vacancy is None:
                    raise RuntimeError("vacancy failure upsert did not produce a row")
                if created:
                    await self._record_event(
                        session, vacancy, profile_version_id, "found"
                    )
                    await self._record_event(
                        session,
                        vacancy,
                        profile_version_id,
                        "failure",
                        failure_code=failure.failure_code,
                    )
            return VacancyWrite(vacancy=vacancy, created=created)

    async def record_failure(
        self, user_id, vacancy_id, profile_version_id, failure_code
    ) -> bool:
        user_id = internal_user_id(user_id)
        vacancy_id = _internal_uuid(vacancy_id, "vacancy_id")
        profile_version_id = _internal_uuid(
            profile_version_id, "profile_version_id"
        )
        if not isinstance(failure_code, str) or not _FAILURE_CODE.fullmatch(
            failure_code
        ):
            raise ValueError("failure_code is invalid")
        async with self._session_factory() as session:
            async with session.begin():
                vacancy = await session.scalar(
                    select(Vacancy)
                    .where(
                        Vacancy.id == vacancy_id,
                        Vacancy.user_id == user_id,
                    )
                    .with_for_update()
                )
                if vacancy is None:
                    raise PermissionError("vacancy is unavailable")
                if (
                    vacancy.profile_version_id != profile_version_id
                    or vacancy.state != VacancyState.FOUND
                ):
                    return False
                vacancy.state = VacancyState.FAILED
                vacancy.failure_code = failure_code
                if vacancy.terminal_failure_at is None:
                    vacancy.terminal_failure_at = await session.scalar(
                        select(func.clock_timestamp())
                    )
                return await self._record_event(
                    session,
                    vacancy,
                    profile_version_id,
                    "failure",
                    failure_code=failure_code,
                )

    async def record_delivered(
        self, user_id, vacancy_id, profile_version_id
    ) -> bool:
        user_id = internal_user_id(user_id)
        vacancy_id = _internal_uuid(vacancy_id, "vacancy_id")
        profile_version_id = _internal_uuid(
            profile_version_id, "profile_version_id"
        )
        async with self._session_factory() as session:
            async with session.begin():
                vacancy = await session.scalar(
                    select(Vacancy)
                    .where(
                        Vacancy.id == vacancy_id,
                        Vacancy.user_id == user_id,
                    )
                    .with_for_update()
                )
                if vacancy is None:
                    raise PermissionError("vacancy is unavailable")
                if (
                    vacancy.profile_version_id != profile_version_id
                    or vacancy.state != VacancyState.PREPARED
                ):
                    return False
                vacancy.state = VacancyState.DELIVERED
                if vacancy.delivered_at is None:
                    vacancy.delivered_at = await session.scalar(
                        select(func.clock_timestamp())
                    )
                return await self._record_event(
                    session, vacancy, profile_version_id, "delivered"
                )

    @staticmethod
    async def _record_event(
        session,
        vacancy,
        profile_version_id,
        event_type,
        *,
        failure_code=None,
    ):
        event_id = await session.scalar(
            insert(VacancyEvent)
            .values(
                user_id=vacancy.user_id,
                vacancy_id=vacancy.id,
                profile_version_id=profile_version_id,
                event_type=event_type,
                failure_code=failure_code,
            )
            .on_conflict_do_nothing(
                index_elements=(VacancyEvent.vacancy_id, VacancyEvent.event_type)
            )
            .returning(VacancyEvent.id)
        )
        return event_id is not None
