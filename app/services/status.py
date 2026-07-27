"""Tenant-scoped, durable search status and status-card input data."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import inspect
from enum import Enum
from typing import Any, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import String, cast, func, literal, select, union_all

from app.enums import (
    HHAccountState,
    NotificationState,
    SubmissionState,
    SubscriptionState,
    VacancyState,
)
from app.models import (
    HHAccount,
    Notification,
    SearchProfile,
    SubmissionAttempt,
    Subscription,
    User,
    Vacancy,
)
from app.services.entitlements import EntitlementService


class SearchCondition(str, Enum):
    RUNNING = "running"
    ATTENTION = "attention"
    STOPPED = "stopped"


@dataclass(frozen=True)
class StatusCounters:
    found: int = 0
    delivered: int = 0
    approved: int = 0
    submitted: int = 0
    skipped: int = 0
    errors: int = 0


@dataclass(frozen=True)
class EntitlementStatus:
    blocked: bool
    label: str
    ends_at: Optional[datetime] = None
    kind: Optional[str] = None


@dataclass(frozen=True)
class WorkerHealth:
    """Worker/dependency state supplied by an injectable operational adapter."""

    workers_down: bool = False
    degraded_dependency: bool = False
    profile_errors: bool = False


@dataclass(frozen=True)
class UserStatus:
    condition: SearchCondition
    hh_state: str
    active_profiles: int
    profile_limit: int
    last_search_at: Optional[datetime]
    next_search_at: Optional[datetime]
    entitlement: EntitlementStatus
    today: StatusCounters
    all_time: StatusCounters
    timezone: str


class NullWorkerHealth:
    """Safe default that has no network side effects and never claims worker health."""

    async def for_user(self, user_id: Any) -> WorkerHealth:
        del user_id
        return WorkerHealth(degraded_dependency=True)


def _state_value(value: Any) -> str:
    return str(getattr(value, "value", value) or "").lower()


def _hh_condition(value: Any, now_utc: Optional[datetime] = None) -> str:
    if getattr(value, "identity_conflicted_at", None) is not None:
        return "identity_conflict"
    state = _state_value(getattr(value, "state", value))
    if state == "identity_conflict":
        return state
    if state == HHAccountState.CONNECTED.value:
        if hasattr(value, "state"):
            expires_at = getattr(value, "session_expires_at", None)
            if not getattr(value, "encrypted_session", None) or expires_at is None:
                return "disconnected"
            if now_utc is not None and expires_at <= now_utc:
                return "disconnected"
        return "connected"
    if state in (HHAccountState.CAPTCHA.value, "captcha"):
        return "captcha"
    if state in (HHAccountState.RECONNECT_REQUIRED.value, "reauth_required"):
        return "reauth_required"
    return "disconnected"


def _as_worker_health(value: Any) -> WorkerHealth:
    if value is None:
        return WorkerHealth(degraded_dependency=True)
    if isinstance(value, WorkerHealth):
        return value
    if isinstance(value, dict):
        if value.get("stale", False) or not {
            "workers_down", "degraded_dependency", "profile_errors"
        }.intersection(value):
            return WorkerHealth(degraded_dependency=True)
        return WorkerHealth(
            workers_down=bool(value.get("workers_down", False)),
            degraded_dependency=bool(value.get("degraded_dependency", False)),
            profile_errors=bool(value.get("profile_errors", False)),
        )
    if getattr(value, "stale", False) or not any(
        hasattr(value, field)
        for field in ("workers_down", "degraded_dependency", "profile_errors")
    ):
        return WorkerHealth(degraded_dependency=True)
    return WorkerHealth(
        workers_down=bool(getattr(value, "workers_down", False)),
        degraded_dependency=bool(getattr(value, "degraded_dependency", False)),
        profile_errors=bool(getattr(value, "profile_errors", False)),
    )


def _active_profiles(profiles: Any) -> int:
    if isinstance(profiles, int):
        return max(0, profiles)
    return sum(
        bool(getattr(profile, "is_active", True))
        and getattr(profile, "archived_at", None) is None
        for profile in (profiles or ())
    )


def _profiles_have_errors(profiles: Any) -> bool:
    if isinstance(profiles, int):
        return False
    return any(
        bool(getattr(profile, "has_error", False) or getattr(profile, "error", False))
        for profile in (profiles or ())
    )


def derive_search_condition(entitlement, hh_state, profiles, worker_health) -> SearchCondition:
    """Derive red/yellow/green using the product's deliberately strict precedence."""

    health = _as_worker_health(worker_health)
    blocked = bool(getattr(entitlement, "blocked", False))
    if (
        _state_value(getattr(entitlement, "kind", None))
        == "identity_conflict"
        or _hh_condition(hh_state) == "identity_conflict"
    ):
        return SearchCondition.ATTENTION
    if (
        blocked
        or _active_profiles(profiles) == 0
        or _hh_condition(hh_state) == "disconnected"
        or health.workers_down
    ):
        return SearchCondition.STOPPED
    if (
        _hh_condition(hh_state) in ("reauth_required", "captcha")
        or health.degraded_dependency
        or health.profile_errors
        or _profiles_have_errors(profiles)
    ):
        return SearchCondition.ATTENTION
    return SearchCondition.RUNNING


class StatusService:
    """Read status only from persistent tenant-owned rows and an injected health source."""

    def __init__(
        self,
        session_factory,
        *,
        worker_health=None,
        max_active_profiles: int = 3,
        trial_card_limit: int = 3,
        entitlement_service=None,
    ):
        self._session_factory = session_factory
        self._worker_health = worker_health or NullWorkerHealth()
        self._max_active_profiles = max_active_profiles
        self._trial_card_limit = trial_card_limit
        self._entitlements = entitlement_service or EntitlementService(
            session_factory, trial_card_limit=trial_card_limit
        )

    async def build_user_status(self, user_id, now_utc: datetime) -> UserStatus:
        """Build one user's status; every database query is scoped by ``user_id``."""

        now_utc = self._utc(now_utc)
        async with self._session_factory() as session:
            user = await session.scalar(select(User).where(User.id == user_id))
            if user is None:
                raise LookupError("user is unavailable")
            user_zone = self._zone(user.timezone)
            today_start, today_end = self._today_bounds(now_utc, user_zone)
            profiles = list(
                await session.scalars(
                    select(SearchProfile).where(
                        SearchProfile.user_id == user_id,
                        SearchProfile.archived_at.is_(None),
                    )
                )
            )
            active = [profile for profile in profiles if profile.is_active]
            hh_account = await session.scalar(
                select(HHAccount).where(HHAccount.user_id == user_id)
            )
            entitlement = await self._entitlement(session, user, now_utc)
            all_time = await self._counters(session, user_id, None, now_utc)
            today = await self._counters(session, user_id, today_start, min(today_end, now_utc))

        health = await self._health_for(user_id)
        return UserStatus(
            condition=derive_search_condition(
                entitlement,
                _hh_condition(hh_account, now_utc),
                active,
                health,
            ),
            hh_state=_hh_condition(hh_account, now_utc),
            active_profiles=len(active),
            profile_limit=self._max_active_profiles,
            last_search_at=self._last_search(active),
            next_search_at=self._next_search(active),
            entitlement=entitlement,
            today=today,
            all_time=all_time,
            timezone=user_zone.key,
        )

    async def _entitlement(self, session, user: User, now_utc: datetime) -> EntitlementStatus:
        if user.identity_conflicted_at is not None:
            return EntitlementStatus(
                blocked=True,
                label="Требуется внимание: конфликт идентичности HH.ru",
                kind="identity_conflict",
            )
        subscription = await session.scalar(
            select(Subscription)
            .where(
                Subscription.user_id == user.id,
                Subscription.state == SubscriptionState.ACTIVE,
                Subscription.starts_at <= now_utc,
                Subscription.ends_at > now_utc,
            )
            .order_by(Subscription.ends_at.desc(), Subscription.id)
        )
        if subscription is not None:
            kind = _state_value(subscription.kind)
            prefix = "Пробный период" if kind == "trial" else "Подписка"
            return EntitlementStatus(
                blocked=False,
                label="%s активен" % prefix,
                ends_at=subscription.ends_at,
                kind=kind,
            )
        trial = await self._entitlements.trial_status(user.id)
        if trial.remaining_cards:
            return EntitlementStatus(
                blocked=False,
                label="Пробный период: осталось %s из %s карточек"
                % (trial.remaining_cards, self._trial_card_limit),
                kind="trial",
            )
        if trial.reason == "identity_unavailable":
            return EntitlementStatus(
                blocked=True,
                label="Пробный период недоступен для этой связки Telegram / HH.ru",
                kind="trial",
            )
        return EntitlementStatus(
            blocked=True,
            label="Пробный период исчерпан",
            kind="trial",
        )

    async def _counters(self, session, user_id, start: Optional[datetime], end: datetime) -> StatusCounters:
        found = await self._count(
            session, Vacancy.id, Vacancy.user_id == user_id, Vacancy.found_at, start, end
        )
        delivered = await self._delivered_count(session, user_id, start, end)
        approved = await self._approved_count(session, user_id, start, end)
        submitted = await self._count(
            session,
            SubmissionAttempt.vacancy_id,
            SubmissionAttempt.user_id == user_id,
            SubmissionAttempt.state == SubmissionState.SUBMITTED,
            SubmissionAttempt.submitted_at,
            start,
            end,
        )
        skipped = await self._count(
            session,
            Vacancy.id,
            Vacancy.user_id == user_id,
            Vacancy.state.in_((VacancyState.REJECTED, VacancyState.SKIPPED)),
            Vacancy.decided_at,
            start,
            end,
        )
        errors = await self._failure_count(session, user_id, start, end)
        return StatusCounters(
            found=found,
            delivered=delivered,
            approved=approved,
            submitted=submitted,
            skipped=skipped,
            errors=errors,
        )

    async def _delivered_count(self, session, user_id, start, end) -> int:
        """Count vacancy IDs, so a resent notification cannot increase delivery metrics."""

        event_ids = union_all(
            select(Vacancy.id.label("vacancy_id")).where(
                Vacancy.user_id == user_id,
                *self._range_filters(Vacancy.delivered_at, start, end),
            ),
            select(Notification.vacancy_id.label("vacancy_id")).where(
                Notification.user_id == user_id,
                Notification.status == NotificationState.SENT,
                Notification.vacancy_id.is_not(None),
                *self._range_filters(Notification.sent_at, start, end),
            ),
        ).subquery()
        value = await session.scalar(
            select(func.count(func.distinct(event_ids.c.vacancy_id)))
        )
        return int(value or 0)

    async def _approved_count(self, session, user_id, start, end) -> int:
        """Keep approvals after a later submission failure through durable attempt data."""

        event_ids = union_all(
            select(Vacancy.id.label("vacancy_id")).where(
                Vacancy.user_id == user_id,
                Vacancy.state.in_((VacancyState.APPROVED, VacancyState.SUBMITTED)),
                *self._range_filters(Vacancy.decided_at, start, end),
            ),
            select(SubmissionAttempt.vacancy_id.label("vacancy_id")).where(
                SubmissionAttempt.user_id == user_id,
                *self._range_filters(SubmissionAttempt.approved_at, start, end),
            ),
        ).subquery()
        value = await session.scalar(
            select(func.count(func.distinct(event_ids.c.vacancy_id)))
        )
        return int(value or 0)

    async def _failure_count(self, session, user_id, start, end) -> int:
        """Count immutable operation identities, including a retried submission failure."""

        event_ids = union_all(
            select(
                func.concat(literal("vacancy:"), cast(Vacancy.id, String)).label("operation_id")
            ).where(
                Vacancy.user_id == user_id,
                *self._range_filters(Vacancy.terminal_failure_at, start, end),
            ),
            select(
                func.concat(literal("submission:"), cast(SubmissionAttempt.id, String)).label("operation_id")
            ).where(
                SubmissionAttempt.user_id == user_id,
                *self._range_filters(SubmissionAttempt.terminal_failure_at, start, end),
            ),
        ).subquery()
        value = await session.scalar(
            select(func.count(func.distinct(event_ids.c.operation_id)))
        )
        return int(value or 0)

    @staticmethod
    async def _count(session, identity, *conditions) -> int:
        timestamp = conditions[-3]
        start, end = conditions[-2:]
        filters = list(conditions[:-3]) + [timestamp.is_not(None), timestamp < end]
        if start is not None:
            filters.append(timestamp >= start)
        value = await session.scalar(select(func.count(func.distinct(identity))).where(*filters))
        return int(value or 0)

    @staticmethod
    def _range_filters(timestamp, start, end):
        filters = [timestamp.is_not(None), timestamp < end]
        if start is not None:
            filters.append(timestamp >= start)
        return filters

    async def _health_for(self, user_id) -> WorkerHealth:
        source = self._worker_health
        for method_name in ("for_user", "get_health", "health"):
            method = getattr(source, method_name, None)
            if callable(method):
                value = method(user_id)
                if inspect.isawaitable(value):
                    value = await value
                return _as_worker_health(value)
        if callable(source):
            value = source(user_id)
            if inspect.isawaitable(value):
                value = await value
            return _as_worker_health(value)
        return _as_worker_health(source)

    @staticmethod
    def _utc(value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("now_utc must be timezone-aware")
        return value.astimezone(timezone.utc)

    @staticmethod
    def _zone(value: str) -> ZoneInfo:
        try:
            return ZoneInfo(value)
        except (TypeError, ZoneInfoNotFoundError):
            return ZoneInfo("UTC")

    @staticmethod
    def _today_bounds(now_utc: datetime, zone: ZoneInfo):
        local_now = now_utc.astimezone(zone)
        local_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        return (
            local_start.astimezone(timezone.utc),
            (local_start + timedelta(days=1)).astimezone(timezone.utc),
        )

    @staticmethod
    def _last_search(profiles):
        values = [profile.last_run_at for profile in profiles if profile.last_run_at is not None]
        return max(values) if values else None

    @staticmethod
    def _next_search(profiles):
        values = [profile.next_run_at for profile in profiles if profile.next_run_at is not None]
        return min(values) if values else None
