"""Crash-resumable two-step account deletion under the external-effect lock."""

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import timedelta

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import Message
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.enums import (
    HHAccountState,
    HHAuthorizationStatus,
    NotificationState,
    SearchJobState,
    SubmissionState,
    UserState,
)
from app.models import (
    AccountCheckoutToken,
    AccountDeletionRequest,
    AccountLoginToken,
    AuditEvent,
    BillingQuote,
    HHAccount,
    HHAuthorizationSession,
    HHLoginToken,
    Notification,
    Payment,
    PaymentEventRecord,
    PDFDecodeLease,
    Resume,
    ResumeSummaryProposal,
    ResumeSummaryVersion,
    SearchJob,
    SearchProfile,
    SearchProfileDraft,
    SearchProfileVersion,
    SubmissionAttempt,
    TrialIdentity,
    User,
    Vacancy,
    VacancyEvent,
)
from app.security import hash_token
from app.services.advisory_locks import hold_user_external_boundary
from app.services.hh_sessions import HHRuntimeDestructionPending


class DeletionTokenUnavailable(Exception):
    """Raised for missing, expired, replayed or cross-user confirmation."""


@dataclass(frozen=True)
class DeletionResult:
    completed: bool


class AccountDeletionService:
    """Stop work, purge sensitive state and retain bounded pseudonyms."""

    def __init__(
        self,
        session_factory,
        *,
        hh_sessions,
        trial_identity_retention_days,
        trial_identity_hmac_key,
    ):
        if (
            isinstance(trial_identity_retention_days, bool)
            or not isinstance(trial_identity_retention_days, int)
            or not 1 <= trial_identity_retention_days <= 3650
        ):
            raise ValueError("trial identity retention must be 1..3650 days")
        if not isinstance(trial_identity_hmac_key, bytes) or len(
            trial_identity_hmac_key
        ) < 32:
            raise ValueError("trial identity HMAC key must be at least 32 bytes")
        self._session_factory = session_factory
        self._hh_sessions = hh_sessions
        self._retention = timedelta(days=trial_identity_retention_days)
        self._hmac_key = trial_identity_hmac_key

    async def request_deletion(self, user_id):
        raw_token = secrets.token_urlsafe(32)
        digest = hash_token(raw_token)
        async with self._session_factory() as session:
            async with session.begin():
                user = await session.scalar(
                    select(User).where(User.id == user_id).with_for_update()
                )
                if user is None or user.state == UserState.DELETED:
                    raise DeletionTokenUnavailable("deletion unavailable")
                now = await session.scalar(select(func.clock_timestamp()))
                request = await session.scalar(
                    select(AccountDeletionRequest)
                    .where(AccountDeletionRequest.user_id == user_id)
                    .with_for_update()
                )
                if request is None:
                    request = AccountDeletionRequest(
                        user_id=user_id,
                        token_hash=digest,
                        expires_at=now + timedelta(minutes=15),
                    )
                    session.add(request)
                else:
                    if (
                        request.consumed_at is not None
                        and request.stopped_at is None
                    ):
                        raise DeletionTokenUnavailable(
                            "deletion initiation is in progress"
                        )
                    request.token_hash = digest
                    request.expires_at = now + timedelta(minutes=15)
                    request.consumed_at = None
                    request.completed_at = None
                    request.completed_token_hash = None
        return raw_token

    async def confirm_deletion(self, user_id, raw_token):
        digest = hash_token(raw_token)
        await self._claim_initiation(user_id, digest)
        await self._stop_new_work(user_id, digest)
        try:
            await self._hh_sessions.destroy_user_runtimes(user_id)
        except HHRuntimeDestructionPending:
            return DeletionResult(completed=False)
        async with hold_user_external_boundary(
            self._session_factory, user_id
        ) as connection:
            session = AsyncSession(bind=connection, expire_on_commit=False)
            try:
                async with session.begin():
                    await session.scalars(
                        select(HHAuthorizationSession)
                        .where(HHAuthorizationSession.user_id == user_id)
                        .order_by(HHAuthorizationSession.id)
                        .with_for_update()
                    )
                    user = await session.scalar(
                        select(User).where(User.id == user_id).with_for_update()
                    )
                    if user is None:
                        raise DeletionTokenUnavailable(
                            "deletion unavailable"
                        )
                    await session.scalar(
                        select(HHAccount)
                        .where(HHAccount.user_id == user_id)
                        .with_for_update()
                    )
                    request = await self._valid_request(
                        session, user_id, digest, lock=True
                    )
                    if request.completed_at is not None:
                        return DeletionResult(completed=True)
                    now = await session.scalar(select(func.clock_timestamp()))
                    request.external_destroyed_at = now
                    await self._purge(session, user_id, request, now)
            finally:
                await session.close()
        return DeletionResult(completed=True)

    async def _claim_initiation(self, user_id, digest):
        async with self._session_factory() as session:
            async with session.begin():
                user = await session.scalar(
                    select(User).where(User.id == user_id).with_for_update()
                )
                if user is None:
                    raise DeletionTokenUnavailable("deletion unavailable")
                request = await self._valid_request(
                    session, user_id, digest, lock=True
                )
                if request.completed_at is not None:
                    return
                if user.state == UserState.DELETED:
                    raise DeletionTokenUnavailable("deletion unavailable")
                if request.completed_at is None and request.consumed_at is None:
                    request.consumed_at = await session.scalar(
                        select(func.clock_timestamp())
                    )

    async def _stop_new_work(self, user_id, digest):
        async with hold_user_external_boundary(
            self._session_factory, user_id
        ) as connection:
            session = AsyncSession(bind=connection, expire_on_commit=False)
            try:
                async with session.begin():
                    authorizations = list(
                        await session.scalars(
                            select(HHAuthorizationSession)
                            .where(HHAuthorizationSession.user_id == user_id)
                            .order_by(HHAuthorizationSession.id)
                            .with_for_update()
                        )
                    )
                    user = await session.scalar(
                        select(User).where(User.id == user_id).with_for_update()
                    )
                    if user is None:
                        raise DeletionTokenUnavailable(
                            "deletion unavailable"
                        )
                    account = await session.scalar(
                        select(HHAccount)
                        .where(HHAccount.user_id == user_id)
                        .with_for_update()
                    )
                    request = await self._valid_request(
                        session, user_id, digest, lock=True
                    )
                    if request.completed_at is not None:
                        return
                    now = await session.scalar(select(func.clock_timestamp()))
                    user.state = UserState.SUSPENDED
                    user.suspended_at = now
                    request.stopped_at = request.stopped_at or now
                    if account is not None:
                        account.auth_generation += 1
                        account.encrypted_session = None
                        account.session_expires_at = None
                        account.session_generation = 0
                        account.session_ciphertext_hash = None
                    for authorization in authorizations:
                        if authorization.status in (
                            HHAuthorizationStatus.PENDING,
                            HHAuthorizationStatus.ACTIVE,
                        ):
                            authorization.status = (
                                HHAuthorizationStatus.REVOKED
                            )
                            authorization.revoked_at = now
                        if authorization.runtime_id:
                            authorization.destroy_pending = True
                            authorization.destroy_last_error = None
                    await session.execute(
                        update(SearchProfile)
                        .where(SearchProfile.user_id == user_id)
                        .values(is_active=False, next_run_at=None)
                    )
                    await self._cancel_pending_work(session, user_id)
            finally:
                await session.close()

    async def _valid_request(self, session, user_id, digest, *, lock):
        statement = select(AccountDeletionRequest).where(
            AccountDeletionRequest.user_id == user_id
        )
        if lock:
            statement = statement.with_for_update()
        request = await session.scalar(statement)
        now = await session.scalar(select(func.clock_timestamp()))
        if request is None:
            raise DeletionTokenUnavailable("deletion unavailable")
        if request.completed_at is not None:
            if request.completed_token_hash != digest:
                raise DeletionTokenUnavailable("deletion unavailable")
            return request
        if request.token_hash != digest or (
            request.consumed_at is None and request.expires_at <= now
        ):
            raise DeletionTokenUnavailable("deletion unavailable")
        return request

    async def _cancel_pending_work(self, session, user_id):
        await session.execute(
            update(SearchJob)
            .where(
                SearchJob.user_id == user_id,
                SearchJob.state.in_(
                    (
                        SearchJobState.SCHEDULED,
                        SearchJobState.QUEUED,
                        SearchJobState.RUNNING,
                    )
                ),
            )
            .values(
                state=SearchJobState.FAILED,
                failure_code="ACCOUNT_DELETION_PENDING",
                claim_id=None,
                claimed_at=None,
                lease_expires_at=None,
            )
        )
        await session.execute(
            update(SubmissionAttempt)
            .where(
                SubmissionAttempt.user_id == user_id,
                SubmissionAttempt.state.in_(
                    (
                        SubmissionState.APPROVED,
                        SubmissionState.SUBMITTING,
                        SubmissionState.CLAIMED,
                        SubmissionState.FAILED,
                    )
                ),
            )
            .values(
                state=SubmissionState.CANCELLED,
                claim_id=None,
                claim_expires_at=None,
                error_class=None,
                error_detail=None,
            )
        )
        await session.execute(
            update(Notification)
            .where(
                Notification.user_id == user_id,
                Notification.status.in_(
                    (
                        NotificationState.PENDING,
                        NotificationState.SENDING,
                        NotificationState.DELIVERY_UNCERTAIN,
                        NotificationState.FAILED,
                    )
                ),
            )
            .values(
                status=NotificationState.DEAD,
                claim_id=None,
                payload_encrypted="deletion-pending",
                last_error_code="ACCOUNT_DELETION_PENDING",
            )
        )

    async def _purge(self, session, user_id, request, now):
        if request.external_destroyed_at is None:
            raise RuntimeError("external runtime destruction is unconfirmed")
        identity = await session.scalar(
            select(TrialIdentity)
            .where(TrialIdentity.user_id == user_id)
            .with_for_update()
        )
        if identity is not None:
            material = (
                "%s:%s:%s"
                % (
                    identity.telegram_id,
                    identity.hh_identity_version or "",
                    identity.hh_identity_hash or "",
                )
            ).encode()
            request.trial_identity_digest = hmac.new(
                self._hmac_key, material, hashlib.sha256
            ).hexdigest()
            request.trial_digest_expires_at = now + self._retention

        await self._cancel_pending_work(session, user_id)
        await session.execute(
            update(HHAuthorizationSession)
            .where(HHAuthorizationSession.user_id == user_id)
            .values(
                runtime_id=None,
                destroy_pending=False,
                destroy_last_error=None,
            )
        )
        account = await session.scalar(
            select(HHAccount)
            .where(HHAccount.user_id == user_id)
            .with_for_update()
        )
        if account is not None:
            account.state = HHAccountState.DELETED
            account.encrypted_session = None
            account.hh_identity_hash = None
            account.hh_identity_version = None
            account.session_expires_at = None
            account.session_ciphertext_hash = None
            account.last_error_code = None

        for model in (
            HHLoginToken,
            AccountLoginToken,
            AccountCheckoutToken,
            PDFDecodeLease,
            SearchProfileDraft,
        ):
            await session.execute(delete(model).where(model.user_id == user_id))
        # Financial rows remain reconcilable, while Telegram linkage and raw
        # provider payloads are minimized.
        await session.execute(
            update(BillingQuote)
            .where(BillingQuote.user_id == user_id)
            .values(expected_telegram_id=None, expected_bot_id=None)
        )
        await session.execute(
            update(Payment)
            .where(Payment.user_id == user_id)
            .values(provider_payload=None)
        )
        await session.execute(
            update(PaymentEventRecord)
            .where(PaymentEventRecord.user_id == user_id)
            .values(details=None)
        )
        await session.execute(
            update(AuditEvent)
            .where(AuditEvent.user_id == user_id)
            .values(actor_user_id=None, correlation_id=None, details=None)
        )
        # Delete tenant content explicitly; older imported vacancies may have no
        # profile-version reference and therefore cannot rely on profile cascade.
        for model in (
            Notification,
            SubmissionAttempt,
            VacancyEvent,
            Vacancy,
            SearchJob,
        ):
            await session.execute(delete(model).where(model.user_id == user_id))
        await session.execute(delete(SearchProfile).where(SearchProfile.user_id == user_id))
        await session.execute(
            update(Resume)
            .where(Resume.user_id == user_id)
            .values(current_summary_version_id=None)
        )
        await session.execute(
            delete(ResumeSummaryVersion).where(
                ResumeSummaryVersion.user_id == user_id
            )
        )
        await session.execute(
            delete(ResumeSummaryProposal).where(
                ResumeSummaryProposal.user_id == user_id
            )
        )
        await session.execute(delete(Resume).where(Resume.user_id == user_id))
        await session.execute(
            delete(TrialIdentity).where(TrialIdentity.user_id == user_id)
        )

        user = await session.scalar(
            select(User).where(User.id == user_id).with_for_update()
        )
        user.state = UserState.DELETED
        user.deleted_at = now
        user.telegram_id = -((user.id.int % (2**62 - 1)) + 1)
        user.timezone = "UTC"
        user.offer_version = None
        user.privacy_version = None
        user.consent_version = None
        user.consented_at = None
        request.completed_at = now
        request.completed_token_hash = request.token_hash
        request.token_hash = hash_token("completed:" + str(request.id))
        session.add(
            AuditEvent(
                user_id=user_id,
                actor_user_id=None,
                event_type="account_deletion_completed",
                entity_type="user",
                entity_id=user_id,
                details={"retained_financial_records": True},
            )
        )

    async def cleanup_expired_trial_digests(self):
        async with self._session_factory() as session:
            async with session.begin():
                now = await session.scalar(select(func.clock_timestamp()))
                result = await session.execute(
                    update(AccountDeletionRequest)
                    .where(
                        AccountDeletionRequest.trial_identity_digest.is_not(None),
                        AccountDeletionRequest.trial_digest_expires_at <= now,
                    )
                    .values(
                        trial_identity_digest=None,
                        trial_digest_expires_at=None,
                    )
                )
                return result.rowcount


def register_account_deletion_handlers(
    router: Router, service: AccountDeletionService
) -> None:
    """Register explicit two-step private-chat deletion commands."""

    @router.message(Command("delete_me"))
    async def request_deletion(message: Message, user_id) -> None:
        token = await service.request_deletion(user_id)
        await message.answer(
            "Поиск ещё не удалён. Для подтверждения в течение 15 минут "
            "отправьте:\n/confirm_delete %s" % token
        )

    @router.message(Command("confirm_delete"))
    async def confirm_deletion(message: Message, user_id) -> None:
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) != 2:
            await message.answer("Подтверждение недоступно.")
            return
        try:
            result = await service.confirm_deletion(user_id, parts[1])
        except DeletionTokenUnavailable:
            await message.answer("Подтверждение недоступно или истекло.")
            return
        if result.completed:
            await message.answer("Аккаунт и данные поиска удалены.")
        else:
            await message.answer(
                "Удаление начато. Завершаем отключение HH.ru; "
                "повторите эту команду позже."
            )
