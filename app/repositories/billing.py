"""PostgreSQL-authoritative subscription quotes, payments, and refunds."""

import hashlib
import secrets
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import func, select

from app.enums import (
    EntitlementKind,
    PaymentProvider,
    PaymentState,
    SubscriptionState,
    UserState,
)
from app.models import (
    AuditEvent,
    BillingQuote,
    Payment,
    PaymentEventRecord,
    Subscription,
    User,
    RobokassaOrder,
)
from app.security import hash_token
from app.services.resumes import internal_user_id
from app.services.advisory_locks import hold_user_external_boundary


SUBSCRIPTION_PERIOD = timedelta(days=30)
QUOTE_LIFETIME = timedelta(minutes=10)
LAUNCH_REFERENCE_RUB = 290
REGULAR_REFERENCE_RUB = 700
_PROMOTION_LIMIT = 100
_PROMOTION_LOCK_KEY = 5_073_471_310_016_722_903
_PAYMENT_LOCK_DOMAIN = b"hh-ai-agent:payment-event:v1:"
_PRECHECKOUT_LOCK_DOMAIN = b"hh-ai-agent:precheckout-event:v1:"


class BillingError(ValueError):
    """Base class for fail-closed billing errors safe to handle at boundaries."""


class PaymentValidationError(BillingError):
    """Provider evidence does not match an outstanding server quote."""


class PromotionUnavailable(BillingError):
    """A tentative launch quote lost the final successful-payment race."""


class ChargedWithoutEntitlement(BillingError):
    """A verified charge must be refunded because access cannot be granted."""


class PaymentAlreadyRefunded(BillingError):
    """A replayed successful-payment update belongs to a refunded period."""


class CompensatingRefundPending(BillingError):
    """A verified charge is durable but its provider refund is still pending."""


@dataclass(frozen=True)
class PaymentOutcome:
    status: PaymentState
    subscription: Optional[Subscription]
    compensated: bool = False


@dataclass(frozen=True)
class RenewalQuote:
    id: uuid.UUID
    user_id: uuid.UUID
    provider: PaymentProvider
    currency: str
    gross_amount: int
    starts_at: datetime
    ends_at: datetime
    promotional_price: bool
    subscription_price_stars: int
    regular_price_stars: int
    invoice_payload: str
    expires_at: datetime


@dataclass(frozen=True)
class PaymentEvent:
    """Verified provider fields presented to the atomic payment boundary."""

    user_id: uuid.UUID
    provider: PaymentProvider
    charge_id: str
    invoice_payload: str
    currency: str
    gross_amount: int
    provider_payment_charge_id: Optional[str] = None
    telegram_user_id: Optional[int] = None
    bot_id: Optional[int] = None


@dataclass(frozen=True)
class RefundTarget:
    user_id: uuid.UUID
    telegram_user_id: int
    provider: PaymentProvider
    charge_id: str
    status: PaymentState


def _provider(value) -> PaymentProvider:
    try:
        return value if isinstance(value, PaymentProvider) else PaymentProvider(value)
    except (TypeError, ValueError) as exc:
        raise PaymentValidationError("unsupported payment provider") from exc


def _required_text(value, name, maximum=255) -> str:
    if not isinstance(value, str) or not value or len(value) > maximum:
        raise PaymentValidationError("%s is invalid" % name)
    return value


def _positive_amount(value) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise PaymentValidationError("gross amount is invalid")
    return value


def _signed_bigint(value: int) -> int:
    return value if value < 2**63 else value - 2**64


def _payment_lock_key(provider: PaymentProvider, charge_id: str) -> int:
    digest = hashlib.sha256(
        _PAYMENT_LOCK_DOMAIN
        + provider.value.encode("ascii")
        + b":"
        + charge_id.encode("utf-8")
    ).digest()
    return _signed_bigint(int.from_bytes(digest[:8], "big"))


def _precheckout_lock_key(query_id: str) -> int:
    digest = hashlib.sha256(
        _PRECHECKOUT_LOCK_DOMAIN + query_id.encode("utf-8")
    ).digest()
    return _signed_bigint(int.from_bytes(digest[:8], "big"))


class BillingRepository:
    """Create immutable quotes and paid periods under PostgreSQL locks."""

    def __init__(
        self,
        session_factory,
        *,
        subscription_price_stars,
        regular_price_stars,
    ):
        if (
            isinstance(subscription_price_stars, bool)
            or not isinstance(subscription_price_stars, int)
            or subscription_price_stars <= 0
        ):
            raise ValueError("subscription_price_stars must be a positive integer")
        if (
            isinstance(regular_price_stars, bool)
            or not isinstance(regular_price_stars, int)
            or regular_price_stars < subscription_price_stars
        ):
            raise ValueError(
                "regular_price_stars must be an integer not below launch price"
            )
        self._session_factory = session_factory
        self._subscription_price_stars = subscription_price_stars
        self._regular_price_stars = regular_price_stars

    @asynccontextmanager
    async def hold_refund_boundary(self, user_id):
        """Serialize provider refund plus DB revocation with user side effects."""

        user_id = internal_user_id(user_id)
        async with hold_user_external_boundary(
            self._session_factory, user_id
        ) as connection:
            yield connection

    async def quote_renewal(
        self,
        user_id,
        provider,
        *,
        expected_bot_id=None,
        connection=None,
    ) -> RenewalQuote:
        user_id = internal_user_id(user_id)
        provider = _provider(provider)
        if expected_bot_id is not None and (
            isinstance(expected_bot_id, bool)
            or not isinstance(expected_bot_id, int)
            or expected_bot_id <= 0
        ):
            raise ValueError("expected_bot_id must be a positive Telegram bot ID")
        if provider != PaymentProvider.TELEGRAM_STARS and expected_bot_id is not None:
            raise ValueError("expected_bot_id is only valid for Telegram Stars")

        raw_payload = secrets.token_urlsafe(32)
        session_options = {} if connection is None else {"bind": connection}
        async with self._session_factory(**session_options) as session:
            async with session.begin():
                user = await session.scalar(
                    select(User).where(User.id == user_id).with_for_update()
                )
                self._require_billable_user(user)
                now = await session.scalar(select(func.clock_timestamp()))
                latest_end = await self._latest_paid_end(session, user_id)
                starts_at = max(
                    value for value in (now, latest_end) if value is not None
                )
                promotional = await self._promotional_quote(
                    session, user, latest_end, now
                )
                currency, amount = self._price(provider, promotional)
                quote = BillingQuote(
                    id=uuid.uuid4(),
                    user_id=user_id,
                    provider=provider,
                    currency=currency,
                    gross_amount=amount,
                    quoted_starts_at=starts_at,
                    quoted_ends_at=starts_at + SUBSCRIPTION_PERIOD,
                    promotional_price=promotional,
                    regular_reference_rub=REGULAR_REFERENCE_RUB,
                    launch_reference_rub=LAUNCH_REFERENCE_RUB,
                    subscription_price_stars=self._subscription_price_stars,
                    regular_price_stars=self._regular_price_stars,
                    invoice_payload_hash=hash_token(raw_payload),
                    expected_telegram_id=(
                        user.telegram_id
                        if provider == PaymentProvider.TELEGRAM_STARS
                        else None
                    ),
                    expected_bot_id=expected_bot_id,
                    expires_at=now + QUOTE_LIFETIME,
                )
                session.add(quote)
                await session.flush()
                return RenewalQuote(
                    id=quote.id,
                    user_id=user_id,
                    provider=provider,
                    currency=currency,
                    gross_amount=amount,
                    starts_at=quote.quoted_starts_at,
                    ends_at=quote.quoted_ends_at,
                    promotional_price=promotional,
                    subscription_price_stars=quote.subscription_price_stars,
                    regular_price_stars=quote.regular_price_stars,
                    invoice_payload=raw_payload,
                    expires_at=quote.expires_at,
                )

    async def apply_robokassa_payment(
        self,
        *,
        user_id,
        inv_id,
        order_id,
        gross_amount,
        receipt_reference="",
        test_mode,
        connection,
    ) -> PaymentOutcome:
        """Activate a verified tenant-owned Robokassa order on the pinned connection."""

        user_id = internal_user_id(user_id)
        if not isinstance(inv_id, int) or isinstance(inv_id, bool) or inv_id <= 0:
            raise PaymentValidationError("Robokassa invoice is invalid")
        order_id = _required_text(order_id, "Robokassa order", maximum=64)
        async with self._session_factory(bind=connection) as session:
            async with session.begin():
                await session.execute(
                    select(func.pg_advisory_xact_lock(_PROMOTION_LOCK_KEY))
                )
                order = await session.scalar(
                    select(RobokassaOrder)
                    .where(RobokassaOrder.inv_id == inv_id)
                    .with_for_update()
                )
                if (
                    order is None
                    or order.user_id != user_id
                    or order.public_id != order_id
                    or order.currency != "RUB"
                    or order.gross_amount != gross_amount
                ):
                    raise PaymentValidationError("Robokassa order mismatch")
                existing = await session.scalar(
                    select(Payment)
                    .where(
                        Payment.provider == PaymentProvider.ROBOKASSA,
                        Payment.order_id == order_id,
                    )
                    .with_for_update()
                )
                if existing is not None:
                    if (
                        existing.user_id != user_id
                        or existing.gross_amount != gross_amount
                        or existing.currency != "RUB"
                        or existing.provider_charge_id != str(inv_id)
                        or existing.status
                        not in (PaymentState.PAID, PaymentState.REFUND_PENDING)
                    ):
                        raise PaymentValidationError("Robokassa replay mismatch")
                    subscription = None
                    if existing.subscription_id is not None:
                        subscription = await session.get(
                            Subscription, existing.subscription_id
                        )
                        if subscription is None:
                            raise PaymentValidationError(
                                "Robokassa subscription is unavailable"
                            )
                    return PaymentOutcome(existing.status, subscription)
                quote = await session.scalar(
                    select(BillingQuote)
                    .where(BillingQuote.id == order.quote_id)
                    .with_for_update()
                )
                user = await session.scalar(
                    select(User).where(User.id == user_id).with_for_update()
                )
                now = await session.scalar(select(func.clock_timestamp()))
                self._validate_quote(
                    quote,
                    user_id=user_id,
                    provider=PaymentProvider.ROBOKASSA,
                    currency="RUB",
                    gross_amount=gross_amount,
                    telegram_user_id=None,
                    bot_id=None,
                    now=now,
                    allow_expired=True,
                )
                latest_end = await self._latest_paid_end(session, user_id)
                compensation_reason = "test_mode" if test_mode else None
                if compensation_reason is None:
                    try:
                        self._require_billable_user(user)
                        if quote.promotional_price:
                            await self._finalize_promotion(
                                session, user, latest_end, now
                            )
                    except (PaymentValidationError, PromotionUnavailable) as exc:
                        compensation_reason = type(exc).__name__
                subscription = None
                starts_at = None
                ends_at = None
                status = PaymentState.REFUND_PENDING
                if compensation_reason is None:
                    starts_at = max(v for v in (now, latest_end) if v is not None)
                    ends_at = starts_at + SUBSCRIPTION_PERIOD
                    subscription = Subscription(
                        user_id=user_id,
                        kind=EntitlementKind.PAID,
                        state=SubscriptionState.ACTIVE,
                        starts_at=starts_at,
                        ends_at=ends_at,
                        promotional_price=quote.promotional_price,
                    )
                    session.add(subscription)
                    await session.flush()
                    status = PaymentState.PAID
                payment = Payment(
                    id=uuid.uuid4(),
                    user_id=user_id,
                    subscription_id=(
                        subscription.id if subscription is not None else None
                    ),
                    quote_id=quote.id,
                    provider=PaymentProvider.ROBOKASSA,
                    provider_charge_id=str(inv_id),
                    order_id=order_id,
                    currency="RUB",
                    gross_amount=gross_amount,
                    provider_payload={
                        "quote_id": str(quote.id),
                        "compensation_reason": compensation_reason,
                        "test_mode": bool(test_mode),
                    },
                    entitlement_starts_at=starts_at,
                    entitlement_ends_at=ends_at,
                    receipt_reference=(receipt_reference or None),
                    status=status,
                    paid_at=now,
                )
                session.add(payment)
                quote.consumed_at = now
                order.paid_at = now
                order.receipt_reference = receipt_reference or None
                session.add_all(
                    (
                        PaymentEventRecord(
                            payment_id=payment.id,
                            user_id=user_id,
                            provider=PaymentProvider.ROBOKASSA,
                            event_type="successful_payment",
                            provider_charge_id=str(inv_id),
                            occurred_at=now,
                            details={
                                "currency": "RUB",
                                "gross_amount": gross_amount,
                                "quote_id": str(quote.id),
                                "compensation_required": (
                                    compensation_reason is not None
                                ),
                            },
                        ),
                        AuditEvent(
                            user_id=user_id,
                            event_type=(
                                "payment_succeeded"
                                if subscription is not None
                                else "payment_compensation_required"
                            ),
                            entity_type="payment",
                            entity_id=payment.id,
                            details={
                                "provider": PaymentProvider.ROBOKASSA.value,
                                "currency": "RUB",
                                "gross_amount": gross_amount,
                                "subscription_id": (
                                    str(subscription.id)
                                    if subscription is not None
                                    else None
                                ),
                                "compensation_reason": compensation_reason,
                            },
                        ),
                    )
                )
                await session.flush()
                return PaymentOutcome(status, subscription)

    async def validate_pre_checkout(
        self,
        user_id,
        *,
        invoice_payload,
        currency,
        gross_amount,
        telegram_user_id,
        bot_id,
        pre_checkout_query_id,
    ) -> RenewalQuote:
        user_id = internal_user_id(user_id)
        query_id = _required_text(
            pre_checkout_query_id,
            "pre-checkout query ID",
        )
        async with self._session_factory() as session:
            async with session.begin():
                for key in sorted(
                    {
                        _PROMOTION_LOCK_KEY,
                        _precheckout_lock_key(query_id),
                    }
                ):
                    await session.execute(
                        select(func.pg_advisory_xact_lock(key))
                    )
                user = await session.scalar(
                    select(User).where(User.id == user_id).with_for_update()
                )
                self._require_billable_user(user)
                now = await session.scalar(select(func.clock_timestamp()))
                quote = await session.scalar(
                    select(BillingQuote)
                    .where(
                        BillingQuote.invoice_payload_hash
                        == hash_token(
                            _required_text(invoice_payload, "invoice payload")
                        )
                    )
                    .with_for_update()
                )
                replay = bool(
                    quote is not None
                    and quote.pre_checkout_query_id == query_id
                )
                self._validate_quote(
                    quote,
                    user_id=user_id,
                    provider=PaymentProvider.TELEGRAM_STARS,
                    currency=currency,
                    gross_amount=gross_amount,
                    telegram_user_id=telegram_user_id,
                    bot_id=bot_id,
                    now=now,
                    allow_expired=replay,
                    allow_consumed=replay,
                )
                if replay:
                    return self._public_quote(quote, invoice_payload)
                if quote.pre_checkout_query_id is not None:
                    raise PaymentValidationError(
                        "invoice quote is reserved by another pre-checkout"
                    )
                if quote.promotional_price:
                    latest_end = await self._latest_paid_end(session, user_id)
                    if user.launch_slot is None:
                        allocated = await session.scalar(
                            select(func.count(User.id)).where(
                                User.launch_slot.is_not(None)
                            )
                        )
                        reserved = await session.scalar(
                            select(
                                func.count(
                                    func.distinct(BillingQuote.user_id)
                                )
                            )
                            .join(User, User.id == BillingQuote.user_id)
                            .where(
                                User.launch_slot.is_(None),
                                BillingQuote.promotional_price.is_(True),
                                BillingQuote.consumed_at.is_(None),
                                BillingQuote.promotion_reservation_expires_at
                                > now,
                            )
                        )
                        if allocated + reserved >= _PROMOTION_LIMIT:
                            raise PromotionUnavailable(
                                "the launch quote is no longer available"
                            )
                    elif (
                        not user.launch_eligible
                        or latest_end is None
                        or latest_end <= now
                    ):
                        raise PromotionUnavailable(
                            "the launch renewal quote is no longer available"
                        )
                    reservation_end = quote.expires_at
                    if latest_end is not None:
                        reservation_end = min(reservation_end, latest_end)
                    if reservation_end <= now:
                        raise PromotionUnavailable(
                            "the launch quote is no longer available"
                        )
                    quote.promotion_reserved_at = now
                    quote.promotion_reservation_expires_at = reservation_end
                quote.pre_checkout_query_id = query_id
                quote.pre_checkout_accepted_at = now
                return self._public_quote(quote, invoice_payload)

    async def apply_payment(
        self, payment_event, *, connection=None
    ) -> PaymentOutcome:
        event = self._validated_event(payment_event)
        if event.provider != PaymentProvider.TELEGRAM_STARS:
            raise PaymentValidationError(
                "Robokassa activation requires the Task 11 signed verifier"
            )
        keys = sorted(
            {
                _PROMOTION_LOCK_KEY,
                _payment_lock_key(event.provider, event.charge_id),
            }
        )
        session_options = {} if connection is None else {"bind": connection}
        async with self._session_factory(**session_options) as session:
            async with session.begin():
                for key in keys:
                    await session.execute(select(func.pg_advisory_xact_lock(key)))

                existing = await session.scalar(
                    select(Payment)
                    .where(
                        Payment.provider == event.provider,
                        Payment.provider_charge_id == event.charge_id,
                    )
                    .with_for_update()
                )
                if existing is not None:
                    self._validate_duplicate(existing, event)
                    subscription = None
                    if existing.subscription_id is not None:
                        subscription = await session.get(
                            Subscription, existing.subscription_id
                        )
                        if subscription is None:
                            raise PaymentValidationError(
                                "payment subscription is unavailable"
                            )
                    return PaymentOutcome(
                        status=existing.status,
                        subscription=subscription,
                        compensated=existing.subscription_id is None,
                    )

                user = await session.scalar(
                    select(User).where(User.id == event.user_id).with_for_update()
                )
                if user is None:
                    raise PaymentValidationError(
                        "internal payment owner is unavailable"
                    )
                now = await session.scalar(select(func.clock_timestamp()))
                quote = await session.scalar(
                    select(BillingQuote)
                    .where(
                        BillingQuote.invoice_payload_hash
                        == hash_token(event.invoice_payload)
                    )
                    .with_for_update()
                )
                self._validate_quote(
                    quote,
                    user_id=event.user_id,
                    provider=event.provider,
                    currency=event.currency,
                    gross_amount=event.gross_amount,
                    telegram_user_id=event.telegram_user_id,
                    bot_id=event.bot_id,
                    now=now,
                    allow_expired=True,
                    allow_consumed=True,
                )
                if quote.consumed_at is not None:
                    payment = await self._add_compensated_payment(
                        session,
                        event,
                        quote,
                        now,
                        reason="quote_already_charged",
                    )
                    return PaymentOutcome(
                        status=payment.status,
                        subscription=None,
                        compensated=True,
                    )
                if quote.expires_at <= now:
                    payment = await self._add_compensated_payment(
                        session,
                        event,
                        quote,
                        now,
                        reason="quote_expired",
                    )
                    return PaymentOutcome(
                        status=payment.status,
                        subscription=None,
                        compensated=True,
                    )
                try:
                    self._require_billable_user(user)
                except PaymentValidationError:
                    payment = await self._add_compensated_payment(
                        session,
                        event,
                        quote,
                        now,
                        reason="owner_ineligible",
                    )
                    return PaymentOutcome(
                        status=payment.status,
                        subscription=None,
                        compensated=True,
                    )

                latest_end = await self._latest_paid_end(session, event.user_id)
                if quote.promotional_price:
                    try:
                        await self._finalize_promotion(
                            session, user, latest_end, now
                        )
                    except PromotionUnavailable:
                        payment = await self._add_compensated_payment(
                            session,
                            event,
                            quote,
                            now,
                            reason="promotion_unavailable",
                        )
                        return PaymentOutcome(
                            status=payment.status,
                            subscription=None,
                            compensated=True,
                        )
                elif (
                    user.launch_slot is not None
                    and (latest_end is None or latest_end <= now)
                ):
                    user.launch_eligible = False

                starts_at = max(
                    value for value in (now, latest_end) if value is not None
                )
                subscription = Subscription(
                    id=uuid.uuid4(),
                    user_id=event.user_id,
                    kind=EntitlementKind.PAID,
                    state=SubscriptionState.ACTIVE,
                    starts_at=starts_at,
                    ends_at=starts_at + SUBSCRIPTION_PERIOD,
                    promotional_price=quote.promotional_price,
                )
                payment = Payment(
                    id=uuid.uuid4(),
                    user_id=event.user_id,
                    subscription_id=subscription.id,
                    quote_id=quote.id,
                    provider=event.provider,
                    provider_charge_id=event.charge_id,
                    provider_payment_charge_id=(
                        event.provider_payment_charge_id or None
                    ),
                    currency=event.currency,
                    gross_amount=event.gross_amount,
                    invoice_payload_hash=quote.invoice_payload_hash,
                    provider_payload={
                        "quote_id": str(quote.id),
                        "expected_bot_id": quote.expected_bot_id,
                        "expected_telegram_id": quote.expected_telegram_id,
                    },
                    entitlement_starts_at=starts_at,
                    entitlement_ends_at=starts_at + SUBSCRIPTION_PERIOD,
                    status=PaymentState.PAID,
                    paid_at=now,
                )
                session.add(subscription)
                await session.flush()
                session.add(payment)
                await session.flush()
                quote.consumed_at = now
                session.add(
                    PaymentEventRecord(
                        payment_id=payment.id,
                        user_id=event.user_id,
                        provider=event.provider,
                        event_type="successful_payment",
                        provider_charge_id=event.charge_id,
                        occurred_at=now,
                        details={
                            "currency": event.currency,
                            "gross_amount": event.gross_amount,
                            "quote_id": str(quote.id),
                        },
                    )
                )
                session.add(
                    AuditEvent(
                        user_id=event.user_id,
                        event_type="payment_succeeded",
                        entity_type="payment",
                        entity_id=payment.id,
                        details={
                            "provider": event.provider.value,
                            "currency": event.currency,
                            "gross_amount": event.gross_amount,
                            "subscription_id": str(subscription.id),
                        },
                    )
                )
                return PaymentOutcome(
                    status=PaymentState.PAID,
                    subscription=subscription,
                )

    @staticmethod
    async def _add_compensated_payment(
        session,
        event,
        quote,
        now,
        *,
        reason,
    ) -> Payment:
        payment = Payment(
            id=uuid.uuid4(),
            user_id=event.user_id,
            quote_id=quote.id,
            provider=event.provider,
            provider_charge_id=event.charge_id,
            provider_payment_charge_id=(
                event.provider_payment_charge_id or None
            ),
            currency=event.currency,
            gross_amount=event.gross_amount,
            invoice_payload_hash=quote.invoice_payload_hash,
            provider_payload={
                "quote_id": str(quote.id),
                "expected_bot_id": quote.expected_bot_id,
                "expected_telegram_id": quote.expected_telegram_id,
            },
            status=PaymentState.REFUND_PENDING,
            paid_at=now,
        )
        session.add(payment)
        await session.flush()
        quote.consumed_at = quote.consumed_at or now
        session.add_all(
            (
                PaymentEventRecord(
                    payment_id=payment.id,
                    user_id=event.user_id,
                    provider=event.provider,
                    event_type="successful_payment",
                    provider_charge_id=event.charge_id,
                    occurred_at=now,
                    details={
                        "currency": event.currency,
                        "gross_amount": event.gross_amount,
                        "quote_id": str(quote.id),
                        "compensated": True,
                        "reason": reason,
                    },
                ),
                PaymentEventRecord(
                    payment_id=payment.id,
                    user_id=event.user_id,
                    provider=event.provider,
                    event_type="refund_requested",
                    provider_charge_id=event.charge_id,
                    occurred_at=now,
                    details={
                        "compensated": True,
                        "reason": reason,
                    },
                ),
                AuditEvent(
                    user_id=event.user_id,
                    event_type="payment_compensating_refund_requested",
                    entity_type="payment",
                    entity_id=payment.id,
                    details={
                        "provider": event.provider.value,
                        "currency": event.currency,
                        "gross_amount": event.gross_amount,
                        "reason": reason,
                    },
                ),
            )
        )
        return payment

    async def begin_compensated_stars_refund(
        self, payment_event
    ) -> Payment:
        """Persist a verified charged-without-access refund intent."""

        event = self._validated_event(payment_event)
        if event.provider != PaymentProvider.TELEGRAM_STARS:
            raise PaymentValidationError(
                "compensated payment is only available for Telegram Stars"
            )
        keys = sorted(
            {
                _PROMOTION_LOCK_KEY,
                _payment_lock_key(event.provider, event.charge_id),
            }
        )
        async with self._session_factory() as session:
            async with session.begin():
                for key in keys:
                    await session.execute(select(func.pg_advisory_xact_lock(key)))
                existing = await session.scalar(
                    select(Payment)
                    .where(
                        Payment.provider == event.provider,
                        Payment.provider_charge_id == event.charge_id,
                    )
                    .with_for_update()
                )
                if existing is not None:
                    self._validate_duplicate(existing, event)
                    if existing.status not in (
                        PaymentState.REFUND_PENDING,
                        PaymentState.REFUNDED,
                    ):
                        raise PaymentValidationError(
                            "compensated charge has incompatible state"
                        )
                    return existing

                user = await session.scalar(
                    select(User)
                    .where(User.id == event.user_id)
                    .with_for_update()
                )
                if user is None:
                    raise PaymentValidationError(
                        "internal payment owner is unavailable"
                    )
                now = await session.scalar(select(func.clock_timestamp()))
                quote = await session.scalar(
                    select(BillingQuote)
                    .where(
                        BillingQuote.invoice_payload_hash
                        == hash_token(event.invoice_payload)
                    )
                    .with_for_update()
                )
                self._validate_quote(
                    quote,
                    user_id=event.user_id,
                    provider=event.provider,
                    currency=event.currency,
                    gross_amount=event.gross_amount,
                    telegram_user_id=event.telegram_user_id,
                    bot_id=event.bot_id,
                    now=now,
                    allow_expired=True,
                    allow_consumed=True,
                )
                payment = Payment(
                    id=uuid.uuid4(),
                    user_id=event.user_id,
                    quote_id=quote.id,
                    provider=event.provider,
                    provider_charge_id=event.charge_id,
                    provider_payment_charge_id=(
                        event.provider_payment_charge_id or None
                    ),
                    currency=event.currency,
                    gross_amount=event.gross_amount,
                    invoice_payload_hash=quote.invoice_payload_hash,
                    provider_payload={
                        "quote_id": str(quote.id),
                        "expected_bot_id": quote.expected_bot_id,
                        "expected_telegram_id": quote.expected_telegram_id,
                    },
                    status=PaymentState.REFUND_PENDING,
                    paid_at=now,
                )
                session.add(payment)
                await session.flush()
                quote.consumed_at = quote.consumed_at or now
                session.add_all(
                    (
                        PaymentEventRecord(
                            payment_id=payment.id,
                            user_id=event.user_id,
                            provider=event.provider,
                            event_type="successful_payment",
                            provider_charge_id=event.charge_id,
                            occurred_at=now,
                            details={
                                "currency": event.currency,
                                "gross_amount": event.gross_amount,
                                "quote_id": str(quote.id),
                                "compensated": True,
                            },
                        ),
                        PaymentEventRecord(
                            payment_id=payment.id,
                            user_id=event.user_id,
                            provider=event.provider,
                            event_type="refund_requested",
                            provider_charge_id=event.charge_id,
                            occurred_at=now,
                            details={"compensated": True},
                        ),
                        AuditEvent(
                            user_id=event.user_id,
                            event_type="payment_compensating_refund_requested",
                            entity_type="payment",
                            entity_id=payment.id,
                            details={
                                "provider": event.provider.value,
                                "currency": event.currency,
                                "gross_amount": event.gross_amount,
                            },
                        ),
                    )
                )
                return payment

    async def confirm_compensated_stars_refund(
        self, payment_event, *, connection=None
    ) -> Payment:
        """Confirm the provider refund for a charge that granted no period."""

        event = self._validated_event(payment_event)
        if event.provider != PaymentProvider.TELEGRAM_STARS:
            raise PaymentValidationError(
                "compensated payment is only available for Telegram Stars"
            )
        session_options = {} if connection is None else {"bind": connection}
        async with self._session_factory(**session_options) as session:
            async with session.begin():
                await session.execute(
                    select(
                        func.pg_advisory_xact_lock(
                            _payment_lock_key(event.provider, event.charge_id)
                        )
                    )
                )
                payment = await session.scalar(
                    select(Payment)
                    .where(
                        Payment.user_id == event.user_id,
                        Payment.provider == event.provider,
                        Payment.provider_charge_id == event.charge_id,
                    )
                    .with_for_update()
                )
                if payment is None:
                    raise PaymentValidationError(
                        "compensated charge refund intent is unavailable"
                    )
                self._validate_duplicate(payment, event)
                if payment.subscription_id is not None:
                    raise PaymentValidationError(
                        "compensated charge unexpectedly granted entitlement"
                    )
                if payment.status == PaymentState.REFUNDED:
                    return payment
                if payment.status != PaymentState.REFUND_PENDING:
                    raise PaymentValidationError(
                        "compensated charge is not pending refund"
                    )
                now = await session.scalar(select(func.clock_timestamp()))
                payment.status = PaymentState.REFUNDED
                payment.refunded_at = now
                session.add_all(
                    (
                        PaymentEventRecord(
                            payment_id=payment.id,
                            user_id=event.user_id,
                            provider=event.provider,
                            event_type="refunded",
                            provider_charge_id=event.charge_id,
                            occurred_at=now,
                            details={"compensated": True},
                        ),
                        AuditEvent(
                            user_id=event.user_id,
                            event_type="payment_compensated_refund",
                            entity_type="payment",
                            entity_id=payment.id,
                            details={"provider": event.provider.value},
                        ),
                    )
                )
                return payment

    async def begin_refund(
        self, user_id, provider, charge_id, *, connection=None
    ) -> RefundTarget:
        """Persist a retryable intent before crossing the provider boundary."""

        user_id = internal_user_id(user_id)
        provider = _provider(provider)
        charge_id = _required_text(charge_id, "charge ID")
        session_options = {} if connection is None else {"bind": connection}
        async with self._session_factory(**session_options) as session:
            async with session.begin():
                await session.execute(
                    select(
                        func.pg_advisory_xact_lock(
                            _payment_lock_key(provider, charge_id)
                        )
                    )
                )
                user = await session.scalar(
                    select(User).where(User.id == user_id).with_for_update()
                )
                if user is None:
                    raise PaymentValidationError(
                        "payment owner is unavailable"
                    )
                payment = await session.scalar(
                    select(Payment)
                    .where(
                        Payment.user_id == user_id,
                        Payment.provider == provider,
                        Payment.provider_charge_id == charge_id,
                    )
                    .with_for_update()
                )
                if payment is None:
                    raise PaymentValidationError(
                        "paid charge is unavailable for this owner and provider"
                    )
                if payment.status == PaymentState.REFUNDED:
                    return RefundTarget(
                        user_id=user_id,
                        telegram_user_id=user.telegram_id,
                        provider=provider,
                        charge_id=charge_id,
                        status=payment.status,
                    )
                if payment.status == PaymentState.PAID:
                    now = await session.scalar(select(func.clock_timestamp()))
                    payment.status = PaymentState.REFUND_PENDING
                    session.add(
                        PaymentEventRecord(
                            payment_id=payment.id,
                            user_id=user_id,
                            provider=provider,
                            event_type="refund_requested",
                            provider_charge_id=charge_id,
                            occurred_at=now,
                            details=None,
                        )
                    )
                    session.add(
                        AuditEvent(
                            user_id=user_id,
                            event_type="payment_refund_requested",
                            entity_type="payment",
                            entity_id=payment.id,
                            details={"provider": provider.value},
                        )
                    )
                elif payment.status != PaymentState.REFUND_PENDING:
                    raise PaymentValidationError(
                        "only paid charges can enter refund processing"
                    )
                return RefundTarget(
                    user_id=user_id,
                    telegram_user_id=user.telegram_id,
                    provider=provider,
                    charge_id=charge_id,
                    status=payment.status,
                )

    async def validate_refunded_stars_payment(
        self, payment_event, *, connection=None
    ) -> Payment:
        """Validate Telegram refund update evidence without mutating entitlement."""

        event = self._validated_event(payment_event)
        if event.provider != PaymentProvider.TELEGRAM_STARS:
            raise PaymentValidationError(
                "refunded payment evidence must come from Telegram Stars"
            )
        session_options = {} if connection is None else {"bind": connection}
        async with self._session_factory(**session_options) as session:
            async with session.begin():
                payment = await session.scalar(
                    select(Payment).where(
                        Payment.user_id == event.user_id,
                        Payment.provider == event.provider,
                        Payment.provider_charge_id == event.charge_id,
                    )
                )
                if payment is None:
                    raise PaymentValidationError(
                        "refunded payment charge is unavailable"
                    )
                self._validate_duplicate(payment, event)
                if payment.status not in (
                    PaymentState.PAID,
                    PaymentState.REFUND_PENDING,
                    PaymentState.REFUNDED,
                ):
                    raise PaymentValidationError(
                        "payment is not eligible for refund reconciliation"
                    )
                return payment

    async def apply_refund(
        self, provider, charge_id, *, connection=None
    ) -> Subscription:
        provider = _provider(provider)
        charge_id = _required_text(charge_id, "charge ID")
        session_options = {} if connection is None else {"bind": connection}
        async with self._session_factory(**session_options) as session:
            async with session.begin():
                await session.execute(
                    select(
                        func.pg_advisory_xact_lock(
                            _payment_lock_key(provider, charge_id)
                        )
                    )
                )
                payment_user_id = await session.scalar(
                    select(Payment.user_id).where(
                        Payment.provider == provider,
                        Payment.provider_charge_id == charge_id,
                    )
                )
                if payment_user_id is None:
                    raise PaymentValidationError(
                        "paid charge is unavailable for this provider"
                    )
                user = await session.scalar(
                    select(User)
                    .where(User.id == payment_user_id)
                    .with_for_update()
                )
                payment = await session.scalar(
                    select(Payment)
                    .where(
                        Payment.provider == provider,
                        Payment.provider_charge_id == charge_id,
                    )
                    .with_for_update()
                )
                if payment is None:
                    raise PaymentValidationError(
                        "paid charge is unavailable for this provider"
                    )
                subscription = await session.scalar(
                    select(Subscription)
                    .where(
                        Subscription.id == payment.subscription_id,
                        Subscription.user_id == payment.user_id,
                    )
                    .with_for_update()
                )
                if subscription is None:
                    raise PaymentValidationError(
                        "payment subscription is unavailable"
                    )
                if payment.status == PaymentState.REFUNDED:
                    return subscription
                if payment.status not in (
                    PaymentState.PAID,
                    PaymentState.REFUND_PENDING,
                ):
                    raise PaymentValidationError("only paid charges can be refunded")

                now = await session.scalar(select(func.clock_timestamp()))
                payment.status = PaymentState.REFUNDED
                payment.refunded_at = now
                subscription.state = SubscriptionState.REFUNDED
                subscription.cancelled_at = now
                if subscription.promotional_price and user is not None:
                    retained_period = await session.scalar(
                        select(Subscription.id)
                        .where(
                            Subscription.user_id == payment.user_id,
                            Subscription.id != subscription.id,
                            Subscription.kind == EntitlementKind.PAID,
                            Subscription.state == SubscriptionState.ACTIVE,
                            Subscription.promotional_price.is_(True),
                            Subscription.ends_at > now,
                        )
                        .limit(1)
                    )
                    if retained_period is None:
                        user.launch_eligible = False
                session.add(
                    PaymentEventRecord(
                        payment_id=payment.id,
                        user_id=payment.user_id,
                        provider=provider,
                        event_type="refunded",
                        provider_charge_id=charge_id,
                        occurred_at=now,
                        details={"subscription_id": str(subscription.id)},
                    )
                )
                session.add(
                    AuditEvent(
                        user_id=payment.user_id,
                        event_type="payment_refunded",
                        entity_type="payment",
                        entity_id=payment.id,
                        details={
                            "provider": provider.value,
                            "subscription_id": str(subscription.id),
                        },
                    )
                )
                return subscription

    async def refund_target(self, user_id, provider, charge_id) -> RefundTarget:
        user_id = internal_user_id(user_id)
        provider = _provider(provider)
        charge_id = _required_text(charge_id, "charge ID")
        async with self._session_factory() as session:
            payment = await session.scalar(
                select(Payment).where(
                    Payment.user_id == user_id,
                    Payment.provider == provider,
                    Payment.provider_charge_id == charge_id,
                    Payment.status == PaymentState.PAID,
                )
            )
            if payment is None:
                raise PaymentValidationError(
                    "paid charge is unavailable for this owner and provider"
                )
            telegram_id = await session.scalar(
                select(User.telegram_id).where(User.id == user_id)
            )
            if telegram_id is None:
                raise PaymentValidationError("payment owner is unavailable")
            return RefundTarget(
                user_id=user_id,
                telegram_user_id=telegram_id,
                provider=provider,
                charge_id=charge_id,
                status=payment.status,
            )

    async def _promotional_quote(self, session, user, latest_end, now):
        if user.launch_slot is not None:
            retained = bool(
                user.launch_eligible
                and latest_end is not None
                and latest_end > now
            )
            if not retained:
                user.launch_eligible = False
            return retained
        allocated = await session.scalar(
            select(func.count(User.id)).where(User.launch_slot.is_not(None))
        )
        return allocated < _PROMOTION_LIMIT

    async def _finalize_promotion(self, session, user, latest_end, now):
        if user.launch_slot is not None:
            if (
                not user.launch_eligible
                or latest_end is None
                or latest_end <= now
            ):
                user.launch_eligible = False
                raise PromotionUnavailable(
                    "launch renewal must succeed before the current period expires"
                )
            return
        used = set(
            (
                await session.execute(
                    select(User.launch_slot).where(User.launch_slot.is_not(None))
                )
            ).scalars()
        )
        available = next(
            (slot for slot in range(1, _PROMOTION_LIMIT + 1) if slot not in used),
            None,
        )
        if available is None:
            raise PromotionUnavailable("the first 100 launch slots are allocated")
        user.launch_slot = available
        user.launch_eligible = True

    @staticmethod
    async def _latest_paid_end(session, user_id):
        return await session.scalar(
            select(func.max(Subscription.ends_at)).where(
                Subscription.user_id == user_id,
                Subscription.kind == EntitlementKind.PAID,
                Subscription.state == SubscriptionState.ACTIVE,
            )
        )

    @staticmethod
    def _require_billable_user(user):
        if user is None:
            raise PaymentValidationError("internal payment owner is unavailable")
        if user.state in (UserState.SUSPENDED, UserState.DELETED):
            raise PaymentValidationError("payment owner is not active")
        if user.identity_conflicted_at is not None:
            raise PaymentValidationError(
                "identity conflict requires manual review before payment"
            )

    def _price(self, provider, promotional):
        if provider == PaymentProvider.TELEGRAM_STARS:
            return (
                "XTR",
                self._subscription_price_stars
                if promotional
                else self._regular_price_stars,
            )
        return (
            "RUB",
            (LAUNCH_REFERENCE_RUB if promotional else REGULAR_REFERENCE_RUB)
            * 100,
        )

    @staticmethod
    def _validate_quote(
        quote,
        *,
        user_id,
        provider,
        currency,
        gross_amount,
        telegram_user_id,
        bot_id,
        now,
        allow_expired=False,
        allow_consumed=False,
    ):
        if quote is None:
            raise PaymentValidationError("invoice payload is not recognized")
        if quote.user_id != user_id or quote.provider != provider:
            raise PaymentValidationError("invoice owner or provider mismatch")
        if not allow_consumed and quote.consumed_at is not None:
            raise PaymentValidationError("invoice payload was already consumed")
        if not allow_expired and quote.expires_at <= now:
            raise PaymentValidationError("invoice quote expired")
        if quote.currency != currency or quote.gross_amount != _positive_amount(
            gross_amount
        ):
            raise PaymentValidationError("invoice currency or amount mismatch")
        if provider == PaymentProvider.TELEGRAM_STARS:
            if (
                quote.expected_telegram_id is None
                or telegram_user_id != quote.expected_telegram_id
            ):
                raise PaymentValidationError("Telegram payment user mismatch")
            if quote.expected_bot_id is None or bot_id != quote.expected_bot_id:
                raise PaymentValidationError("Telegram payment bot mismatch")

    @staticmethod
    def _public_quote(quote, raw_payload):
        return RenewalQuote(
            id=quote.id,
            user_id=quote.user_id,
            provider=quote.provider,
            currency=quote.currency,
            gross_amount=quote.gross_amount,
            starts_at=quote.quoted_starts_at,
            ends_at=quote.quoted_ends_at,
            promotional_price=quote.promotional_price,
            subscription_price_stars=quote.subscription_price_stars,
            regular_price_stars=quote.regular_price_stars,
            invoice_payload=raw_payload,
            expires_at=quote.expires_at,
        )

    @staticmethod
    def _validated_event(payment_event):
        if not isinstance(payment_event, PaymentEvent):
            raise PaymentValidationError("payment event type is invalid")
        user_id = internal_user_id(payment_event.user_id)
        provider = _provider(payment_event.provider)
        charge_id = _required_text(payment_event.charge_id, "charge ID")
        invoice_payload = _required_text(
            payment_event.invoice_payload, "invoice payload", maximum=512
        )
        currency = _required_text(payment_event.currency, "currency", maximum=8)
        gross_amount = _positive_amount(payment_event.gross_amount)
        if provider == PaymentProvider.TELEGRAM_STARS:
            if (
                isinstance(payment_event.telegram_user_id, bool)
                or not isinstance(payment_event.telegram_user_id, int)
                or payment_event.telegram_user_id <= 0
                or isinstance(payment_event.bot_id, bool)
                or not isinstance(payment_event.bot_id, int)
                or payment_event.bot_id <= 0
            ):
                raise PaymentValidationError(
                    "Telegram bot and payment user IDs are required"
                )
        provider_charge = payment_event.provider_payment_charge_id
        if provider_charge == "":
            provider_charge = None
        elif provider_charge is not None:
            provider_charge = _required_text(
                provider_charge, "provider payment charge ID"
            )
        return PaymentEvent(
            user_id=user_id,
            provider=provider,
            charge_id=charge_id,
            invoice_payload=invoice_payload,
            currency=currency,
            gross_amount=gross_amount,
            provider_payment_charge_id=provider_charge,
            telegram_user_id=payment_event.telegram_user_id,
            bot_id=payment_event.bot_id,
        )

    @staticmethod
    def _validate_duplicate(payment, event):
        if (
            payment.user_id != event.user_id
            or payment.currency != event.currency
            or payment.gross_amount != event.gross_amount
            or payment.invoice_payload_hash != hash_token(event.invoice_payload)
            or payment.provider_payment_charge_id
            != event.provider_payment_charge_id
            or payment.status
            not in (
                PaymentState.PAID,
                PaymentState.REFUND_PENDING,
                PaymentState.REFUNDED,
            )
        ):
            raise PaymentValidationError(
                "duplicate charge ID conflicts with the stored payment"
            )


BillingService = BillingRepository
Provider = PaymentProvider
