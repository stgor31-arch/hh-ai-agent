"""Owner-bound approval and PostgreSQL-authoritative submission claims."""

import json
import re
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from typing import Optional
from urllib.parse import urlsplit

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from app.enums import (
    EntitlementKind,
    NotificationState,
    SubmissionState,
    SubscriptionState,
    VacancyState,
)
from app.models import (
    Notification,
    Resume,
    ResumeSummaryVersion,
    SubmissionAttempt,
    Subscription,
    User,
    Vacancy,
    VacancyEvent,
)
from app.security import decrypt_bytes, encrypt_bytes
from app.services.entitlements import EntitlementService
from app.services.advisory_locks import hold_user_external_boundary
from app.services.notifications import NOTIFICATION_PAYLOAD_PURPOSE
from app.services.resumes import internal_user_id
from app.workers.ai_jobs import VACANCY_LETTER_PURPOSE


_CALLBACK_ID = re.compile(r"^[^\x00-\x1f\x7f]{1,128}$")
_FAILURE_CODE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_RETRY_CLASSIFICATIONS = {"safe_retry", "manual_review", "terminal"}
_EVIDENCE_MARKERS = {
    "success_marker": "vacancy-response-success",
    "already_responded": "already-responded",
}


class VacancyNotOwned(LookupError):
    """The opaque vacancy UUID is absent from the callback sender's tenant."""


class EntitlementRequired(PermissionError):
    """The delivered card no longer authorizes this approval."""


class SubmissionClaimLost(RuntimeError):
    """A stale worker cannot complete or fail another worker's claim."""


@dataclass(frozen=True)
class SubmissionDeferred:
    retry_after_seconds: int = 30


@dataclass(frozen=True)
class ApprovalResult:
    accepted: bool
    state: str


@dataclass(frozen=True)
class SubmissionClaim:
    user_id: uuid.UUID
    vacancy_id: uuid.UUID
    attempt_id: uuid.UUID
    claim_id: uuid.UUID
    recovery: bool


@dataclass(frozen=True)
class SubmissionMaterial:
    user_id: uuid.UUID
    vacancy_id: uuid.UUID
    hh_vacancy_id: str
    hh_url: str
    hh_resume_id: str
    letter_text: str


@dataclass(frozen=True)
class HHSubmissionEvidence:
    """A bounded positive HH UI marker, never an HTTP/navigation result."""

    evidence_type: str
    marker: str
    response_id: Optional[str] = None


class SubmissionService:
    def __init__(self, session_factory):
        self._session_factory = session_factory

    @asynccontextmanager
    async def hold_submission_boundary(self, user_id):
        user_id = internal_user_id(user_id)
        async with hold_user_external_boundary(
            self._session_factory, user_id
        ) as connection:
            yield connection

    async def approve_vacancy(
        self, user_id, vacancy_id, callback_id=None
    ) -> ApprovalResult:
        user_id = internal_user_id(user_id)
        vacancy_id = self._vacancy_id(vacancy_id)
        callback_id = self._callback_id(callback_id)
        async with self._session_factory() as session:
            async with session.begin():
                await session.execute(
                    select(
                        func.pg_advisory_xact_lock(
                            int.from_bytes(
                                user_id.bytes[:8], byteorder="big", signed=True
                            )
                        )
                    )
                )
                vacancy = await session.scalar(
                    select(Vacancy)
                    .where(Vacancy.id == vacancy_id)
                    .with_for_update()
                )
                if vacancy is None or vacancy.user_id != user_id:
                    raise VacancyNotOwned("vacancy is unavailable for this owner")
                if vacancy.state != VacancyState.DELIVERED:
                    return ApprovalResult(
                        accepted=False, state=self._state(vacancy.state)
                    )
                now = await session.scalar(select(func.clock_timestamp()))
                if not await self._vacancy_entitled(
                    session, vacancy, user_id, now
                ):
                    raise EntitlementRequired(
                        "vacancy is not covered by a current entitlement"
                    )
                vacancy.state = VacancyState.APPROVED
                vacancy.decided_at = now
                vacancy.decision_callback_id = callback_id
                attempt = SubmissionAttempt(
                    id=uuid.uuid4(),
                    user_id=user_id,
                    vacancy_id=vacancy_id,
                    state=SubmissionState.APPROVED,
                    approved_at=now,
                )
                session.add(attempt)
                await self._event(session, vacancy, "approved", now)
                return ApprovalResult(accepted=True, state="approved")

    async def reject_vacancy(
        self, user_id, vacancy_id, callback_id=None
    ) -> ApprovalResult:
        user_id = internal_user_id(user_id)
        vacancy_id = self._vacancy_id(vacancy_id)
        callback_id = self._callback_id(callback_id)
        async with self._session_factory() as session:
            async with session.begin():
                await session.execute(
                    select(
                        func.pg_advisory_xact_lock(
                            int.from_bytes(
                                user_id.bytes[:8], byteorder="big", signed=True
                            )
                        )
                    )
                )
                vacancy = await session.scalar(
                    select(Vacancy)
                    .where(Vacancy.id == vacancy_id)
                    .with_for_update()
                )
                if vacancy is None or vacancy.user_id != user_id:
                    raise VacancyNotOwned("vacancy is unavailable for this owner")
                if vacancy.state != VacancyState.DELIVERED:
                    return ApprovalResult(
                        accepted=False, state=self._state(vacancy.state)
                    )
                now = await session.scalar(select(func.clock_timestamp()))
                vacancy.state = VacancyState.REJECTED
                vacancy.decided_at = now
                vacancy.decision_callback_id = callback_id
                await self._event(session, vacancy, "rejected", now)
                return ApprovalResult(accepted=True, state="rejected")

    async def claim_approved_submission(
        self, user_id, vacancy_id, *, lease_seconds=300
    ):
        user_id = internal_user_id(user_id)
        vacancy_id = self._vacancy_id(vacancy_id)
        if (
            isinstance(lease_seconds, bool)
            or not isinstance(lease_seconds, int)
            or not 30 <= lease_seconds <= 900
        ):
            raise ValueError("lease_seconds must be between 30 and 900")
        async with self._session_factory() as session:
            async with session.begin():
                await session.execute(
                    select(
                        func.pg_advisory_xact_lock(
                            int.from_bytes(
                                user_id.bytes[:8], byteorder="big", signed=True
                            )
                        )
                    )
                )
                vacancy = await session.scalar(
                    select(Vacancy)
                    .where(
                        Vacancy.id == vacancy_id,
                        Vacancy.user_id == user_id,
                    )
                    .with_for_update()
                )
                if vacancy is None:
                    raise VacancyNotOwned("vacancy is unavailable for this owner")
                attempt = await session.scalar(
                    select(SubmissionAttempt)
                    .where(
                        SubmissionAttempt.user_id == user_id,
                        SubmissionAttempt.vacancy_id == vacancy_id,
                    )
                    .with_for_update()
                )
                if attempt is None:
                    return None
                now = await session.scalar(select(func.clock_timestamp()))
                recovery = False
                if (
                    vacancy.state == VacancyState.APPROVED
                    and attempt.state == SubmissionState.APPROVED
                ):
                    if not await self._vacancy_entitled(
                        session, vacancy, user_id, now
                    ):
                        raise EntitlementRequired(
                            "vacancy is not covered by a current entitlement"
                        )
                elif (
                    vacancy.state == VacancyState.SUBMITTING
                    and attempt.state == SubmissionState.SUBMITTING
                    and attempt.claim_expires_at is not None
                    and attempt.claim_expires_at <= now
                ):
                    recovery = True
                else:
                    return None
                owner_busy = await session.scalar(
                    select(SubmissionAttempt.id)
                    .where(
                        SubmissionAttempt.user_id == user_id,
                        SubmissionAttempt.vacancy_id != vacancy_id,
                        SubmissionAttempt.state == SubmissionState.SUBMITTING,
                        SubmissionAttempt.claim_expires_at > now,
                    )
                    .limit(1)
                )
                if owner_busy is not None:
                    return SubmissionDeferred()
                claim_id = uuid.uuid4()
                attempt.state = SubmissionState.SUBMITTING
                attempt.claim_id = claim_id
                attempt.claimed_at = now
                attempt.claim_expires_at = now + timedelta(seconds=lease_seconds)
                attempt.attempt_count += 1
                attempt.error_class = None
                attempt.error_detail = None
                attempt.retry_classification = None
                vacancy.state = VacancyState.SUBMITTING
                await self._event(session, vacancy, "submitting", now)
                return SubmissionClaim(
                    user_id=user_id,
                    vacancy_id=vacancy_id,
                    attempt_id=attempt.id,
                    claim_id=claim_id,
                    recovery=recovery,
                )

    async def load_submission_material(self, claim):
        if not isinstance(claim, SubmissionClaim):
            raise TypeError("claim must be SubmissionClaim")
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(Vacancy, Resume, SubmissionAttempt.id)
                    .join(
                        Resume,
                        (Resume.id == Vacancy.resume_id)
                        & (Resume.user_id == claim.user_id),
                    )
                    .join(
                        SubmissionAttempt,
                        (SubmissionAttempt.id == claim.attempt_id)
                        & (SubmissionAttempt.user_id == claim.user_id)
                        & (SubmissionAttempt.vacancy_id == Vacancy.id),
                    )
                    .join(
                        ResumeSummaryVersion,
                        (
                            ResumeSummaryVersion.id
                            == Vacancy.confirmed_summary_version_id
                        )
                        & (ResumeSummaryVersion.user_id == claim.user_id)
                        & (ResumeSummaryVersion.resume_id == Resume.id),
                    )
                    .where(
                        Vacancy.id == claim.vacancy_id,
                        Vacancy.user_id == claim.user_id,
                        Vacancy.state == VacancyState.SUBMITTING,
                        SubmissionAttempt.state == SubmissionState.SUBMITTING,
                        SubmissionAttempt.claim_id == claim.claim_id,
                        SubmissionAttempt.claim_expires_at
                        > func.clock_timestamp(),
                        Vacancy.letter_text_encrypted.is_not(None),
                        Resume.archived_at.is_(None),
                    )
                )
            ).first()
        if row is None:
            raise SubmissionClaimLost("submission material claim is stale")
        vacancy, resume, _ = row
        if not self._canonical_vacancy_url(
            vacancy.hh_url, vacancy.hh_vacancy_id
        ):
            raise ValueError("stored HH vacancy URL is invalid")
        if (
            not isinstance(resume.hh_resume_id, str)
            or not resume.hh_resume_id
            or len(resume.hh_resume_id) > 128
        ):
            raise ValueError("stored HH resume identity is invalid")
        try:
            letter = decrypt_bytes(
                claim.user_id,
                vacancy.letter_text_encrypted,
                purpose=VACANCY_LETTER_PURPOSE,
            ).decode("utf-8")
        except Exception as exc:
            raise ValueError("stored cover letter is unavailable") from exc
        if not letter or len(letter) > 3_000:
            raise ValueError("stored cover letter is invalid")
        return SubmissionMaterial(
            user_id=claim.user_id,
            vacancy_id=claim.vacancy_id,
            hh_vacancy_id=vacancy.hh_vacancy_id,
            hh_url=vacancy.hh_url,
            hh_resume_id=resume.hh_resume_id,
            letter_text=letter,
        )

    async def recheck_claim_entitlement(self, claim, *, connection=None):
        """Use PostgreSQL time immediately before the irreversible HH action."""

        session_options = {} if connection is None else {"bind": connection}
        async with self._session_factory(**session_options) as session:
            async with session.begin():
                _, vacancy, now = await self._claimed_rows(session, claim)
                return await self._vacancy_entitled(
                    session, vacancy, claim.user_id, now
                )

    async def defer_submission(self, claim, reason):
        """Release a stale-session claim for safe recovery without terminal state."""

        if not isinstance(reason, str) or not _FAILURE_CODE.fullmatch(reason):
            raise ValueError("defer reason is invalid")
        async with self._session_factory() as session:
            async with session.begin():
                attempt, vacancy, _ = await self._claimed_rows(session, claim)
                attempt.state = SubmissionState.APPROVED
                attempt.claim_id = None
                attempt.claim_expires_at = None
                attempt.error_class = reason
                attempt.error_detail = "submission evidence belonged to a stale session"
                attempt.retry_classification = "safe_retry"
                vacancy.state = VacancyState.APPROVED
        return True

    async def complete_submission(
        self, claim, evidence, *, connection=None
    ):
        payload = self._positive_evidence(evidence)
        session_options = {} if connection is None else {"bind": connection}
        async with self._session_factory(**session_options) as session:
            async with session.begin():
                attempt, vacancy, now = await self._claimed_rows(session, claim)
                attempt.state = SubmissionState.SUBMITTED
                attempt.submitted_at = now
                attempt.hh_evidence = payload
                attempt.claim_id = None
                attempt.claim_expires_at = None
                attempt.error_class = None
                attempt.error_detail = None
                attempt.retry_classification = None
                vacancy.state = VacancyState.SUBMITTED
                if vacancy.delivery_entitlement_kind == EntitlementKind.TRIAL:
                    user = await session.scalar(
                        select(User)
                        .where(User.id == claim.user_id)
                        .with_for_update()
                    )
                    if user is None:
                        raise SubmissionClaimLost("submission owner disappeared")
                    identity = await EntitlementService(
                        self._session_factory
                    )._bind_trial_identity(
                        session,
                        claim.user_id,
                        user=user,
                    )
                    if (
                        identity is None
                        or identity.responses_submitted >= 3
                    ):
                        raise EntitlementRequired(
                            "three trial responses are already submitted"
                        )
                    identity.responses_submitted += 1
                    user.trial_responses_submitted += 1
                await self._event(session, vacancy, "submitted", now)
        return True

    async def fail_submission(
        self,
        claim,
        failure_code,
        *,
        retry_classification="terminal",
        connection=None,
    ):
        if (
            not isinstance(failure_code, str)
            or not _FAILURE_CODE.fullmatch(failure_code)
        ):
            raise ValueError("failure_code is invalid")
        if retry_classification not in _RETRY_CLASSIFICATIONS:
            raise ValueError("retry_classification is invalid")
        session_options = {} if connection is None else {"bind": connection}
        async with self._session_factory(**session_options) as session:
            async with session.begin():
                attempt, vacancy, now = await self._claimed_rows(session, claim)
                attempt.state = SubmissionState.FAILED
                attempt.claim_id = None
                attempt.claim_expires_at = None
                attempt.error_class = failure_code
                attempt.error_detail = "submission was not positively confirmed"
                attempt.retry_classification = retry_classification
                attempt.terminal_failure_at = (
                    attempt.terminal_failure_at or now
                )
                vacancy.state = VacancyState.FAILED
                vacancy.failure_code = failure_code
                vacancy.terminal_failure_at = vacancy.terminal_failure_at or now
                await self._event(
                    session,
                    vacancy,
                    "submission_failure",
                    now,
                    failure_code=failure_code,
                )
                payload = encrypt_bytes(
                    claim.user_id,
                    json.dumps(
                        {
                            "kind": "submission_error",
                            "vacancy_id": str(claim.vacancy_id),
                            "failure_code": failure_code,
                        },
                        separators=(",", ":"),
                        sort_keys=True,
                    ).encode("utf-8"),
                    purpose=NOTIFICATION_PAYLOAD_PURPOSE,
                )
                await session.execute(
                    insert(Notification)
                    .values(
                        id=uuid.uuid4(),
                        user_id=claim.user_id,
                        vacancy_id=claim.vacancy_id,
                        kind="submission_error",
                        deduplication_key="submission-error:%s"
                        % claim.vacancy_id,
                        payload_encrypted=payload,
                        status=NotificationState.PENDING,
                    )
                    .on_conflict_do_nothing(
                        index_elements=(Notification.deduplication_key,)
                    )
                )
        return True

    async def _claimed_rows(self, session, claim):
        if not isinstance(claim, SubmissionClaim):
            raise TypeError("claim must be SubmissionClaim")
        attempt = await session.scalar(
            select(SubmissionAttempt)
            .where(
                SubmissionAttempt.id == claim.attempt_id,
                SubmissionAttempt.user_id == claim.user_id,
                SubmissionAttempt.vacancy_id == claim.vacancy_id,
            )
            .with_for_update()
        )
        vacancy = await session.scalar(
            select(Vacancy)
            .where(
                Vacancy.id == claim.vacancy_id,
                Vacancy.user_id == claim.user_id,
            )
            .with_for_update()
        )
        now = await session.scalar(select(func.clock_timestamp()))
        if (
            attempt is None
            or vacancy is None
            or attempt.state != SubmissionState.SUBMITTING
            or vacancy.state != VacancyState.SUBMITTING
            or attempt.claim_id != claim.claim_id
            or attempt.claim_expires_at is None
            or attempt.claim_expires_at <= now
        ):
            raise SubmissionClaimLost("submission claim is stale")
        return attempt, vacancy, now

    async def _vacancy_entitled(self, session, vacancy, user_id, now):
        user = await session.scalar(
            select(User).where(User.id == user_id).with_for_update()
        )
        if user is None or user.identity_conflicted_at is not None:
            return False
        if vacancy.delivery_entitlement_kind == EntitlementKind.TRIAL:
            if vacancy.delivered_at is None:
                return False
            identity = await EntitlementService(
                self._session_factory
            )._bind_trial_identity(session, user_id, user=user)
            return (
                identity is not None
                and identity.responses_submitted < 3
            )
        if vacancy.delivery_entitlement_kind != EntitlementKind.PAID:
            return False
        return (
            await session.scalar(
                select(Subscription.id)
                .where(
                    Subscription.user_id == user_id,
                    Subscription.kind == EntitlementKind.PAID,
                    Subscription.state == SubscriptionState.ACTIVE,
                    Subscription.starts_at <= now,
                    Subscription.ends_at > now,
                )
                .limit(1)
            )
            is not None
        )

    @staticmethod
    def _positive_evidence(value):
        if not isinstance(value, HHSubmissionEvidence):
            raise ValueError("typed positive HH evidence is required")
        expected_marker = _EVIDENCE_MARKERS.get(value.evidence_type)
        if expected_marker is None or value.marker != expected_marker:
            raise ValueError("HH evidence marker is not positive")
        response_id = value.response_id
        if response_id is not None and (
            not isinstance(response_id, str)
            or not response_id
            or len(response_id) > 128
            or any(ord(character) < 32 for character in response_id)
        ):
            raise ValueError("HH response evidence identifier is invalid")
        return {
            "evidence_type": value.evidence_type,
            "marker": value.marker,
            "response_id": response_id,
        }

    @staticmethod
    async def _event(
        session, vacancy, event_type, now, *, failure_code=None
    ):
        if vacancy.profile_version_id is None:
            raise ValueError("vacancy profile version is unavailable")
        await session.execute(
            insert(VacancyEvent)
            .values(
                user_id=vacancy.user_id,
                vacancy_id=vacancy.id,
                profile_version_id=vacancy.profile_version_id,
                event_type=event_type,
                occurred_at=now,
                failure_code=failure_code,
            )
            .on_conflict_do_nothing(
                index_elements=(
                    VacancyEvent.vacancy_id,
                    VacancyEvent.event_type,
                )
            )
        )

    @staticmethod
    def _callback_id(value):
        if value is None:
            return None
        if not isinstance(value, str) or not _CALLBACK_ID.fullmatch(value):
            raise ValueError("callback_id is invalid")
        return value

    @staticmethod
    def _canonical_vacancy_url(value, hh_vacancy_id):
        if not isinstance(value, str) or not hh_vacancy_id:
            return False
        parts = urlsplit(value)
        return (
            parts.scheme == "https"
            and parts.hostname == "hh.ru"
            and parts.username is None
            and parts.password is None
            and parts.port in (None, 443)
            and parts.path == "/vacancy/%s" % hh_vacancy_id
            and not parts.query
            and not parts.fragment
        )

    @staticmethod
    def _vacancy_id(value):
        try:
            return value if isinstance(value, uuid.UUID) else uuid.UUID(value)
        except (AttributeError, TypeError, ValueError) as exc:
            raise ValueError("vacancy_id must be an internal UUID") from exc

    @staticmethod
    def _state(value):
        return str(getattr(value, "value", value))


async def approve_vacancy(user_id, vacancy_id, *, service, callback_id=None):
    return await service.approve_vacancy(
        user_id, vacancy_id, callback_id=callback_id
    )


async def claim_approved_submission(user_id, vacancy_id, *, service):
    return await service.claim_approved_submission(user_id, vacancy_id)
