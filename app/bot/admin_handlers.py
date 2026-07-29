"""Fail-closed Telegram administrator controls with sanitized output."""

import re
import uuid
from datetime import datetime, timedelta, timezone

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import Message
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.enums import (
    HHAuthorizationStatus,
    NotificationState,
    SearchJobState,
    SubmissionState,
    UserState,
)
from app.models import (
    AuditEvent,
    HHAccount,
    HHAuthorizationSession,
    Notification,
    SearchJob,
    SearchProfile,
    SubmissionAttempt,
    Subscription,
    User,
)
from app.services.advisory_locks import hold_user_external_boundary
from app.services.hh_sessions import HHRuntimeDestructionPending


_ERROR_CODE = re.compile(r"^[A-Z0-9_:-]{1,64}$")


class AdminUnavailable(Exception):
    """Raised without disclosing whether an administrative target exists."""


class AdminOperations:
    """Concurrency-safe tenant administration backed by PostgreSQL."""

    def __init__(self, session_factory, users_repository, *, hh_sessions):
        self._session_factory = session_factory
        self._users_repository = users_repository
        self._hh_sessions = hh_sessions

    async def create_invitation(self, actor_user_id, expires_at):
        return await self._users_repository.create_invitation(
            actor_user_id, expires_at
        )

    async def suspend_user(self, actor_user_id, target_user_id):
        async with hold_user_external_boundary(
            self._session_factory, target_user_id
        ) as connection:
            session = AsyncSession(bind=connection, expire_on_commit=False)
            try:
                async with session.begin():
                    authorizations = list(
                        await session.scalars(
                            select(HHAuthorizationSession)
                            .where(
                                HHAuthorizationSession.user_id
                                == target_user_id
                            )
                            .order_by(HHAuthorizationSession.id)
                            .with_for_update()
                        )
                    )
                    target = await session.scalar(
                        select(User)
                        .where(User.id == target_user_id)
                        .with_for_update()
                    )
                    if target is None or target.state == UserState.DELETED:
                        raise AdminUnavailable("operation unavailable")
                    now = await session.scalar(select(func.clock_timestamp()))
                    target.state = UserState.SUSPENDED
                    target.suspended_at = now
                    account = await session.scalar(
                        select(HHAccount)
                        .where(HHAccount.user_id == target_user_id)
                        .with_for_update()
                    )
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
                        .where(SearchProfile.user_id == target_user_id)
                        .values(is_active=False, next_run_at=None)
                    )
                    await session.execute(
                        update(SearchJob)
                        .where(
                            SearchJob.user_id == target_user_id,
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
                            failure_code="USER_SUSPENDED",
                            claim_id=None,
                            claimed_at=None,
                            lease_expires_at=None,
                        )
                    )
                    await session.execute(
                        update(SubmissionAttempt)
                        .where(
                            SubmissionAttempt.user_id == target_user_id,
                            SubmissionAttempt.state.in_(
                                (
                                    SubmissionState.APPROVED,
                                    SubmissionState.SUBMITTING,
                                    SubmissionState.CLAIMED,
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
                            Notification.user_id == target_user_id,
                            Notification.status.in_(
                                (
                                    NotificationState.PENDING,
                                    NotificationState.SENDING,
                                    NotificationState.DELIVERY_UNCERTAIN,
                                )
                            ),
                        )
                        .values(
                            status=NotificationState.DEAD,
                            claim_id=None,
                            payload_encrypted="suspended",
                            last_error_code="USER_SUSPENDED",
                        )
                    )
                    session.add(
                        AuditEvent(
                            user_id=target.id,
                            actor_user_id=actor_user_id,
                            event_type="user_suspended",
                            entity_type="user",
                            entity_id=target.id,
                            details=None,
                        )
                    )
            finally:
                await session.close()
        try:
            await self._hh_sessions.destroy_user_runtimes(target_user_id)
        except HHRuntimeDestructionPending:
            return False
        return True

    async def retry_failed_job(
        self, actor_user_id, target_user_id, job_id, idempotency_key
    ):
        from app.security import hash_token

        correlation = hash_token(idempotency_key)
        async with self._session_factory() as session:
            async with session.begin():
                owner = await session.scalar(
                    select(User)
                    .where(User.id == target_user_id)
                    .with_for_update()
                )
                if owner is None or owner.state != UserState.READY:
                    raise AdminUnavailable("operation unavailable")
                replay = await session.scalar(
                    select(AuditEvent).where(
                        AuditEvent.user_id == target_user_id,
                        AuditEvent.event_type == "admin_job_retry",
                        AuditEvent.correlation_id == correlation,
                    )
                )
                if replay is not None:
                    if replay.entity_id == job_id:
                        return True
                    raise AdminUnavailable("idempotency key conflict")
                job = await session.scalar(
                    select(SearchJob)
                    .where(
                        SearchJob.id == job_id,
                        SearchJob.user_id == target_user_id,
                    )
                    .with_for_update()
                )
                replay = await session.scalar(
                    select(AuditEvent).where(
                        AuditEvent.user_id == target_user_id,
                        AuditEvent.event_type == "admin_job_retry",
                        AuditEvent.correlation_id == correlation,
                    )
                )
                if replay is not None:
                    if replay.entity_id == job_id:
                        return True
                    raise AdminUnavailable("idempotency key conflict")
                if job is None or job.state != SearchJobState.FAILED:
                    raise AdminUnavailable("operation unavailable")
                job.state = SearchJobState.SCHEDULED
                job.failure_code = None
                job.claim_id = None
                job.claimed_at = None
                job.lease_expires_at = None
                session.add(
                    AuditEvent(
                        user_id=target_user_id,
                        actor_user_id=actor_user_id,
                        event_type="admin_job_retry",
                        entity_type="search_job",
                        entity_id=job.id,
                        correlation_id=correlation,
                        details=None,
                    )
                )
        return True

    async def user_status(self, target_user_id):
        async with self._session_factory() as session:
            user = await session.get(User, target_user_id)
            if user is None:
                raise AdminUnavailable("operation unavailable")
            account = await session.scalar(
                select(HHAccount).where(HHAccount.user_id == target_user_id)
            )
            subscription = await session.scalar(
                select(Subscription)
                .where(Subscription.user_id == target_user_id)
                .order_by(Subscription.ends_at.desc())
                .limit(1)
            )
            return type(
                "AdminUserStatus",
                (),
                {
                    "user_id": user.id,
                    "telegram_id": user.telegram_id,
                    "service_state": user.state.value,
                    "entitlement_state": (
                        subscription.state.value if subscription else "none"
                    ),
                    "hh_health": account.state.value if account else "none",
                    "error_codes": (
                        (account.last_error_code,)
                        if account and account.last_error_code
                        else ()
                    ),
                },
            )()


class AdminController:
    """Authorize exclusively with validated numeric Telegram IDs."""

    def __init__(self, repository, *, administrator_telegram_ids):
        values = tuple(administrator_telegram_ids)
        if (
            not values
            or len(values) != len(set(values))
            or any(
                isinstance(value, bool)
                or not isinstance(value, int)
                or value <= 0
                for value in values
            )
        ):
            raise ValueError("administrator allowlist is unavailable")
        self._repository = repository
        self._allowlist = frozenset(values)

    def _authorize(self, actor):
        if getattr(actor, "telegram_id", None) not in self._allowlist:
            raise AdminUnavailable("operation unavailable")

    async def create_invitation(self, *, actor):
        self._authorize(actor)
        return await self._repository.create_invitation(
            actor.id,
            datetime.now(timezone.utc) + timedelta(hours=24),
        )

    async def suspend_user(self, *, actor, target_user_id):
        self._authorize(actor)
        return await self._repository.suspend_user(
            actor.id, self._uuid(target_user_id)
        )

    async def retry_failed_job(
        self, *, actor, target_user_id, job_id, idempotency_key
    ):
        self._authorize(actor)
        if not isinstance(idempotency_key, str) or not idempotency_key.strip():
            raise ValueError("idempotency key is required")
        return await self._repository.retry_failed_job(
            actor.id,
            self._uuid(target_user_id),
            self._uuid(job_id),
            idempotency_key,
        )

    @staticmethod
    def _uuid(value):
        if not isinstance(value, uuid.UUID):
            try:
                value = uuid.UUID(str(value))
            except (TypeError, ValueError) as exc:
                raise AdminUnavailable("operation unavailable") from exc
        return value

    @staticmethod
    def render_user_status(view):
        codes = tuple(
            code for code in getattr(view, "error_codes", ()) if _ERROR_CODE.fullmatch(code)
        )[:5]
        return "\n".join(
            (
                "User ID: %s" % view.user_id,
                "Telegram ID: %s" % view.telegram_id,
                "Service: %s" % view.service_state,
                "Entitlement: %s" % view.entitlement_state,
                "HH: %s" % view.hh_health,
                "Errors: %s" % (", ".join(codes) if codes else "none"),
            )
        )


def register_admin_handlers(router: Router, controller: AdminController) -> None:
    @router.message(Command("admin_invite"))
    async def invite(message: Message, tenant_user) -> None:
        try:
            token = await controller.create_invitation(actor=tenant_user)
            await message.answer("Приглашение: /start %s" % token)
        except AdminUnavailable:
            await message.answer("Команда недоступна.")

    @router.message(Command("admin_suspend"))
    async def suspend(message: Message, tenant_user) -> None:
        parts = (message.text or "").split(maxsplit=1)
        try:
            if len(parts) != 2:
                raise AdminUnavailable("operation unavailable")
            destroyed = await controller.suspend_user(
                actor=tenant_user, target_user_id=parts[1]
            )
            if destroyed is False:
                await message.answer(
                    "Пользователь приостановлен; отключение HH выполняется."
                )
            else:
                await message.answer("Пользователь приостановлен.")
        except AdminUnavailable:
            await message.answer("Команда недоступна.")

    @router.message(Command("admin_retry"))
    async def retry(message: Message, tenant_user) -> None:
        parts = (message.text or "").split(maxsplit=3)
        try:
            if len(parts) != 4:
                raise AdminUnavailable("operation unavailable")
            await controller.retry_failed_job(
                actor=tenant_user,
                target_user_id=parts[1],
                job_id=parts[2],
                idempotency_key=parts[3],
            )
            await message.answer("Повтор поставлен в очередь.")
        except (AdminUnavailable, ValueError):
            await message.answer("Команда недоступна.")

    @router.message(Command("admin_status"))
    async def status(message: Message, tenant_user) -> None:
        parts = (message.text or "").split(maxsplit=1)
        try:
            controller._authorize(tenant_user)
            if len(parts) != 2:
                raise AdminUnavailable("operation unavailable")
            view = await controller._repository.user_status(
                controller._uuid(parts[1])
            )
            await message.answer(controller.render_user_status(view))
        except AdminUnavailable:
            await message.answer("Команда недоступна.")
