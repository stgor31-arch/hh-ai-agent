"""Invitation, consent, and Telegram access repository operations."""

import secrets
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.enums import UserState
from app.models import AccountDeletionRequest, AuditEvent, Invitation, User
from app.security import hash_token


class InvitationUnavailable(Exception):
    """Raised when an invitation is missing, expired, or already redeemed."""


class ConsentUnavailable(Exception):
    """Raised when consent cannot be accepted for the user's current state."""


class UsersRepository:
    """Store users and invitations in short tenant-safe transactions."""

    def __init__(self, session_factory, *, administrator_telegram_ids=()):
        self._session_factory = session_factory
        self._administrator_telegram_ids = frozenset(administrator_telegram_ids)

    async def create_invitation(self, admin_user_id, expires_at: datetime) -> str:
        """Create a single-use invitation and return its never-persisted token."""

        if expires_at.tzinfo is None:
            raise ValueError("expires_at must be timezone-aware")
        raw_token = secrets.token_urlsafe(32)
        async with self._session_factory() as session:
            async with session.begin():
                administrator = await session.scalar(
                    select(User)
                    .where(
                        User.id == admin_user_id,
                        User.telegram_id.in_(self._administrator_telegram_ids),
                    )
                    .with_for_update()
                )
                if administrator is None or administrator.state in (
                    UserState.SUSPENDED,
                    UserState.DELETED,
                ):
                    raise InvitationUnavailable("invitation issuer is unavailable")
                invitation = Invitation(
                    token_hash=hash_token(raw_token),
                    issued_by_user_id=admin_user_id,
                    expires_at=expires_at.astimezone(timezone.utc),
                )
                session.add(invitation)
                session.add(
                    AuditEvent(
                        user_id=administrator.id,
                        actor_user_id=administrator.id,
                        event_type="invitation_created",
                        entity_type="invitation",
                        entity_id=invitation.id,
                        details=None,
                    )
                )
        return raw_token

    async def redeem_invitation(self, raw_token: str, telegram_id: int) -> User:
        """Atomically redeem an invitation for one Telegram account."""

        token_hash = hash_token(raw_token)
        async with self._session_factory() as session:
            async with session.begin():
                invitation = await session.scalar(
                    select(Invitation)
                    .where(Invitation.token_hash == token_hash)
                    .with_for_update()
                )
                now = await session.scalar(select(func.clock_timestamp()))
                if (
                    invitation is None
                    or invitation.redeemed_at is not None
                    or invitation.expires_at <= now
                ):
                    raise InvitationUnavailable("invitation is unavailable")

                # Invitations are independent rows.  This lock also prevents two
                # different invitation links from racing to create the same user.
                await session.execute(select(func.pg_advisory_xact_lock(telegram_id)))
                user = await session.scalar(
                    select(User)
                    .where(User.telegram_id == telegram_id)
                    .with_for_update()
                )
                if user is not None and user.state in (
                    UserState.SUSPENDED,
                    UserState.DELETED,
                ):
                    raise InvitationUnavailable("invitation is unavailable")
                if user is None:
                    user = User(telegram_id=telegram_id, state=UserState.TERMS_PENDING)
                    session.add(user)
                    await session.flush()

                invitation.redeemed_at = now
                invitation.redeemed_by_user_id = user.id
                session.add(
                    AuditEvent(
                        user_id=user.id,
                        actor_user_id=invitation.issued_by_user_id,
                        event_type="invitation_redeemed",
                        entity_type="invitation",
                        entity_id=invitation.id,
                        details={"telegram_id": telegram_id},
                    )
                )
            return user

    async def get_by_telegram_id(
        self, telegram_id: int, session: Optional[AsyncSession] = None
    ) -> Optional[User]:
        """Find exactly the tenant represented by a numeric Telegram ID."""

        if session is not None:
            return await session.scalar(
                select(User).where(User.telegram_id == telegram_id)
            )
        async with self._session_factory() as owned_session:
            return await owned_session.scalar(
                select(User).where(User.telegram_id == telegram_id)
            )

    async def has_pending_deletion(self, user_id) -> bool:
        """Return only the coarse resumable-deletion authorization state."""

        async with self._session_factory() as session:
            return bool(
                await session.scalar(
                    select(AccountDeletionRequest.id).where(
                        AccountDeletionRequest.user_id == user_id,
                        AccountDeletionRequest.completed_at.is_(None),
                    )
                )
            )

    async def accept_consent(
        self,
        user_id,
        offer_version: str,
        privacy_version: str,
        consent_version: str,
    ) -> User:
        """Record all accepted document versions and advance onboarding to HH."""

        now = datetime.now(timezone.utc)
        async with self._session_factory() as session:
            async with session.begin():
                user = await session.scalar(
                    select(User)
                    .where(User.id == user_id)
                    .with_for_update()
                )
                if user is None or user.state != UserState.TERMS_PENDING:
                    raise ConsentUnavailable("consent is unavailable")
                user.offer_version = offer_version
                user.privacy_version = privacy_version
                user.consent_version = consent_version
                user.consented_at = now
                user.state = UserState.HH_PENDING
                session.add(
                    AuditEvent(
                        user_id=user.id,
                        actor_user_id=user.id,
                        event_type="consent_accepted",
                        entity_type="user",
                        entity_id=user.id,
                        details={
                            "offer_version": offer_version,
                            "privacy_version": privacy_version,
                            "consent_version": consent_version,
                        },
                    )
                )
            return user
