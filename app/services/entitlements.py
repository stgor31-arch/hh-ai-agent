"""Atomic paid/trial entitlement checks for Telegram vacancy-card delivery."""

import uuid
from dataclasses import dataclass

from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert

from app.enums import (
    EntitlementKind,
    HHAccountState,
    SubscriptionState,
    VacancyState,
)
from app.models import (
    HHAccount,
    Subscription,
    TrialIdentity,
    User,
    Vacancy,
    VacancyEvent,
)
from app.security import configured_hh_identity_versions
from app.services.resumes import internal_user_id


class CardLimitReached(PermissionError):
    """No paid entitlement or unreserved trial card remains."""


class CardNotOwned(LookupError):
    """The vacancy is absent from the supplied internal tenant."""


@dataclass(frozen=True)
class TrialStatus:
    eligible: bool
    remaining_cards: int
    reason: str


def _internal_vacancy_id(value):
    try:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(value)
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError("vacancy_id must be an internal UUID") from exc


class EntitlementService:
    """Reserve delivery capacity under the owner's PostgreSQL row lock."""

    def __init__(self, session_factory, *, trial_card_limit=3):
        if (
            isinstance(trial_card_limit, bool)
            or not isinstance(trial_card_limit, int)
            or trial_card_limit != 3
        ):
            raise ValueError("trial_card_limit must be exactly 3")
        self._session_factory = session_factory
        self._trial_card_limit = trial_card_limit

    async def can_deliver_card(self, user_id):
        user_id = internal_user_id(user_id)
        async with self._session_factory() as session:
            async with session.begin():
                user, account = await self._lock_entitlement_owner(
                    session, user_id
                )
                if user is None or user.identity_conflicted_at is not None:
                    return False
                now = await session.scalar(select(func.clock_timestamp()))
                if await self._has_paid(session, user_id, now):
                    return True
                identity = await self._bind_trial_identity(
                    session, user_id, user=user, account=account
                )
                if identity is None:
                    return False
                reserved = await self._reserved_trial_count(session, user_id)
                return identity.cards_delivered + reserved < self._trial_card_limit

    async def remaining_trial_cards(self, user_id):
        user_id = internal_user_id(user_id)
        async with self._session_factory() as session:
            async with session.begin():
                user, account = await self._lock_entitlement_owner(
                    session, user_id
                )
                if user is None or user.identity_conflicted_at is not None:
                    return 0
                identity = await self._bind_trial_identity(
                    session, user_id, user=user, account=account
                )
                if identity is None:
                    return 0
                reserved = await self._reserved_trial_count(session, user_id)
                return max(
                    0,
                    self._trial_card_limit
                    - identity.cards_delivered
                    - reserved,
                )

    async def trial_status(self, user_id):
        user_id = internal_user_id(user_id)
        async with self._session_factory() as session:
            async with session.begin():
                user, account = await self._lock_entitlement_owner(
                    session, user_id
                )
                if user is not None and user.identity_conflicted_at is not None:
                    return TrialStatus(
                        eligible=False,
                        remaining_cards=0,
                        reason="identity_conflict",
                    )
                identity = await self._bind_trial_identity(
                    session, user_id, user=user, account=account
                )
                if identity is None:
                    return TrialStatus(
                        eligible=False,
                        remaining_cards=0,
                        reason="identity_unavailable",
                    )
                reserved = await self._reserved_trial_count(session, user_id)
                remaining = max(
                    0,
                    self._trial_card_limit
                    - identity.cards_delivered
                    - reserved,
                )
                return TrialStatus(
                    eligible=remaining > 0,
                    remaining_cards=remaining,
                    reason="available" if remaining else "exhausted",
                )

    async def reserve_trial_card(self, user_id, vacancy_id):
        """Reserve a paid or trial delivery slot; the name is the plan contract."""

        user_id = internal_user_id(user_id)
        vacancy_id = _internal_vacancy_id(vacancy_id)
        async with self._session_factory() as session:
            async with session.begin():
                user, account = await self._lock_entitlement_owner(
                    session, user_id
                )
                if user is None:
                    raise LookupError("user is unavailable")
                vacancy = await session.scalar(
                    select(Vacancy)
                    .where(
                        Vacancy.id == vacancy_id,
                        Vacancy.user_id == user_id,
                    )
                    .with_for_update()
                )
                if vacancy is None:
                    raise CardNotOwned("vacancy is unavailable for this owner")
                if vacancy.state != VacancyState.PREPARED:
                    if (
                        vacancy.state == VacancyState.DELIVERED
                        and vacancy.telegram_message_id is not None
                    ):
                        return False
                    raise ValueError("vacancy is not prepared for delivery")
                if user.identity_conflicted_at is not None:
                    raise CardLimitReached(
                        "identity conflict requires manual review"
                    )
                if vacancy.delivery_reserved_at is not None:
                    return True
                now = await session.scalar(select(func.clock_timestamp()))
                if await self._has_paid(session, user_id, now):
                    kind = EntitlementKind.PAID
                else:
                    identity = await self._bind_trial_identity(
                        session,
                        user_id,
                        user=user,
                        account=account,
                    )
                    if identity is None:
                        raise CardLimitReached(
                            "verified Telegram and HH trial identity is unavailable"
                        )
                    reserved = await self._reserved_trial_count(session, user_id)
                    if (
                        identity.cards_delivered + reserved
                        >= self._trial_card_limit
                    ):
                        raise CardLimitReached("three-card trial is exhausted")
                    kind = EntitlementKind.TRIAL
                vacancy.delivery_reserved_at = now
                vacancy.delivery_entitlement_kind = kind
                return True

    async def release_failed_delivery(
        self, user_id, vacancy_id, *, connection=None
    ):
        user_id = internal_user_id(user_id)
        vacancy_id = _internal_vacancy_id(vacancy_id)
        session_options = {} if connection is None else {"bind": connection}
        async with self._session_factory(**session_options) as session:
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
                    raise CardNotOwned("vacancy is unavailable for this owner")
                if (
                    vacancy.state != VacancyState.PREPARED
                    or vacancy.telegram_message_id is not None
                    or vacancy.delivery_reserved_at is None
                ):
                    return False
                vacancy.delivery_reserved_at = None
                vacancy.delivery_entitlement_kind = None
                return True

    async def record_card_delivery(
        self,
        user_id,
        vacancy_id,
        telegram_message_id,
        *,
        connection=None,
    ):
        """Consume a trial card only with a positive Telegram message identifier."""

        user_id = internal_user_id(user_id)
        vacancy_id = _internal_vacancy_id(vacancy_id)
        if (
            isinstance(telegram_message_id, bool)
            or not isinstance(telegram_message_id, int)
            or telegram_message_id <= 0
        ):
            raise ValueError("telegram_message_id must be a positive integer")
        session_options = {} if connection is None else {"bind": connection}
        async with self._session_factory(**session_options) as session:
            async with session.begin():
                user, account = await self._lock_entitlement_owner(
                    session, user_id
                )
                vacancy = await session.scalar(
                    select(Vacancy)
                    .where(
                        Vacancy.id == vacancy_id,
                        Vacancy.user_id == user_id,
                    )
                    .with_for_update()
                )
                if user is None or vacancy is None:
                    raise CardNotOwned("vacancy is unavailable for this owner")
                if user.identity_conflicted_at is not None:
                    raise CardLimitReached(
                        "identity conflict requires manual review"
                    )
                if vacancy.state == VacancyState.DELIVERED:
                    if vacancy.telegram_message_id != telegram_message_id:
                        raise ValueError(
                            "delivered vacancy has different Telegram evidence"
                        )
                    return False
                if (
                    vacancy.state != VacancyState.PREPARED
                    or vacancy.delivery_reserved_at is None
                    or vacancy.delivery_entitlement_kind is None
                ):
                    raise ValueError("vacancy has no active delivery reservation")
                now = await session.scalar(select(func.clock_timestamp()))
                if vacancy.delivery_entitlement_kind == EntitlementKind.TRIAL:
                    identity = await self._bind_trial_identity(
                        session,
                        user_id,
                        user=user,
                        account=account,
                    )
                    if identity is None:
                        raise CardLimitReached(
                            "verified trial identity is unavailable"
                        )
                    if identity.cards_delivered >= self._trial_card_limit:
                        raise CardLimitReached("three-card trial is exhausted")
                    identity.cards_delivered += 1
                    user.trial_cards_delivered += 1
                vacancy.state = VacancyState.DELIVERED
                vacancy.delivered_at = now
                vacancy.telegram_message_id = telegram_message_id
                vacancy.delivery_reserved_at = None
                if vacancy.profile_version_id is not None:
                    await session.execute(
                        insert(VacancyEvent)
                        .values(
                            user_id=user_id,
                            vacancy_id=vacancy_id,
                            profile_version_id=vacancy.profile_version_id,
                            event_type="delivered",
                            occurred_at=now,
                        )
                        .on_conflict_do_nothing(
                            index_elements=(
                                VacancyEvent.vacancy_id,
                                VacancyEvent.event_type,
                            )
                        )
                    )
                return True

    @staticmethod
    async def _has_paid(session, user_id, now):
        return (
            await session.scalar(
                select(Subscription.id)
                .join(User, User.id == Subscription.user_id)
                .where(
                    Subscription.user_id == user_id,
                    User.identity_conflicted_at.is_(None),
                    Subscription.kind == EntitlementKind.PAID,
                    Subscription.state == SubscriptionState.ACTIVE,
                    Subscription.starts_at <= now,
                    Subscription.ends_at > now,
                )
                .limit(1)
            )
            is not None
        )

    async def _lock_entitlement_owner(self, session, user_id):
        """Acquire pseudonym, User, then HHAccount without reversing quarantine."""

        configured_versions = configured_hh_identity_versions()
        snapshot = (
            await session.execute(
                select(
                    User.telegram_id,
                    HHAccount.id,
                    HHAccount.state,
                    HHAccount.identity_conflicted_at,
                    HHAccount.hh_identity_hash,
                    HHAccount.hh_identity_version,
                )
                .outerjoin(HHAccount, HHAccount.user_id == User.id)
                .where(User.id == user_id)
            )
        ).one_or_none()
        if snapshot is None:
            return None, None
        (
            telegram_id,
            account_id,
            account_state,
            account_conflicted_at,
            identity_hash,
            identity_version,
        ) = snapshot
        lock_keys = [int(telegram_id)]
        usable_account_snapshot = (
            account_id is not None
            and account_state == HHAccountState.CONNECTED
            and account_conflicted_at is None
            and identity_hash is not None
            and identity_version in configured_versions
        )
        if usable_account_snapshot:
            lock_keys.append(int(identity_hash[:16], 16))
        signed_lock_keys = sorted(
            {
                key if key < 2**63 else key - 2**64
                for key in lock_keys
            }
        )
        for signed in signed_lock_keys:
            await session.execute(select(func.pg_advisory_xact_lock(signed)))
        user = await session.scalar(
            select(User).where(User.id == user_id).with_for_update()
        )
        if user is None or user.identity_conflicted_at is not None:
            return user, None
        if not usable_account_snapshot:
            return user, None
        account = await session.scalar(
            select(HHAccount)
            .where(
                HHAccount.id == account_id,
                HHAccount.user_id == user_id,
                HHAccount.state == HHAccountState.CONNECTED,
                HHAccount.identity_conflicted_at.is_(None),
                HHAccount.hh_identity_hash == identity_hash,
                HHAccount.hh_identity_version == identity_version,
            )
            .with_for_update()
        )
        return user, account

    async def _bind_trial_identity(
        self,
        session,
        user_id,
        *,
        user,
        account=None,
    ):
        """Bind once across both identifiers; historical rows survive deletion."""

        configured_versions = configured_hh_identity_versions()
        if (
            account is None
            and user is not None
            and user.identity_conflicted_at is None
        ):
            # Submission completion already owns the User row and may be
            # reconciling a historical delivered card.  Public entitlement
            # entry points always pass the account after acquiring pseudonym
            # locks in the global order; this compatibility path only locks
            # the account and existing trial identity beneath that User lock.
            account = await session.scalar(
                select(HHAccount)
                .where(
                    HHAccount.user_id == user_id,
                    HHAccount.state == HHAccountState.CONNECTED,
                    HHAccount.identity_conflicted_at.is_(None),
                    HHAccount.hh_identity_hash.is_not(None),
                    HHAccount.hh_identity_version.in_(configured_versions),
                )
                .with_for_update()
            )
        if (
            user is None
            or user.identity_conflicted_at is not None
            or account is None
        ):
            return None
        matches = list(
            await session.scalars(
                select(TrialIdentity)
                .where(
                    or_(
                        TrialIdentity.telegram_id == user.telegram_id,
                        (
                            TrialIdentity.hh_identity_version
                            == account.hh_identity_version
                        )
                        & (
                            TrialIdentity.hh_identity_hash
                            == account.hh_identity_hash
                        ),
                    )
                )
                .with_for_update()
            )
        )
        if not matches:
            identity = TrialIdentity(
                id=uuid.uuid4(),
                user_id=user_id,
                telegram_id=user.telegram_id,
                hh_identity_hash=account.hh_identity_hash,
                hh_identity_version=account.hh_identity_version,
                cards_delivered=user.trial_cards_delivered,
                responses_submitted=user.trial_responses_submitted,
            )
            session.add(identity)
            await session.flush()
            return identity
        if len(matches) != 1:
            return None
        identity = matches[0]
        if identity.identity_conflicted_at is not None:
            return None
        if (
            identity.hh_identity_version is not None
            and identity.hh_identity_version not in configured_versions
        ):
            return None
        if (
            identity.telegram_id == user.telegram_id
            and identity.hh_identity_hash is None
            and identity.hh_identity_version is None
        ):
            identity.hh_identity_hash = account.hh_identity_hash
            identity.hh_identity_version = account.hh_identity_version
        if (
            identity.telegram_id != user.telegram_id
            or identity.hh_identity_hash != account.hh_identity_hash
            or identity.hh_identity_version != account.hh_identity_version
        ):
            return None
        if identity.user_id is None:
            identity.user_id = user_id
        user.trial_cards_delivered = max(
            user.trial_cards_delivered, identity.cards_delivered
        )
        user.trial_responses_submitted = max(
            user.trial_responses_submitted, identity.responses_submitted
        )
        return identity

    @staticmethod
    async def _reserved_trial_count(session, user_id):
        return int(
            await session.scalar(
                select(func.count(Vacancy.id)).where(
                    Vacancy.user_id == user_id,
                    Vacancy.state == VacancyState.PREPARED,
                    Vacancy.delivery_reserved_at.is_not(None),
                    Vacancy.delivery_entitlement_kind == EntitlementKind.TRIAL,
                )
            )
            or 0
        )


async def can_deliver_card(user_id, *, service):
    return await service.can_deliver_card(user_id)


async def record_card_delivery(
    user_id, vacancy_id, telegram_message_id, *, service
):
    return await service.record_card_delivery(
        user_id, vacancy_id, telegram_message_id
    )
