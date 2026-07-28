import asyncio
import os
import uuid
from datetime import timedelta

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.enums import (
    EntitlementKind,
    PaymentProvider,
    PaymentState,
    SubscriptionState,
    UserState,
)
from app.models import (
    Base,
    BillingQuote,
    Payment,
    PaymentEventRecord,
    Subscription,
    User,
)
from app.repositories.billing import (
    BillingRepository,
    PaymentEvent,
    PaymentValidationError,
    PromotionUnavailable,
)


LAUNCH_STARS = 41
REGULAR_STARS = 83
BOT_ID = 700_001


def _test_database_url():
    value = os.environ.get("TEST_DATABASE_URL")
    if not value:
        pytest.skip("TEST_DATABASE_URL is required for billing domain tests")
    return value


@pytest_asyncio.fixture
async def billing_database():
    schema = "task10_billing_%s" % uuid.uuid4().hex
    bootstrap = create_async_engine(_test_database_url())
    async with bootstrap.begin() as connection:
        await connection.execute(text('CREATE SCHEMA "%s"' % schema))
    engine = create_async_engine(
        _test_database_url(),
        connect_args={"server_settings": {"search_path": schema}},
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield factory
    finally:
        await engine.dispose()
        async with bootstrap.begin() as connection:
            await connection.execute(text('DROP SCHEMA "%s" CASCADE' % schema))
        await bootstrap.dispose()


@pytest_asyncio.fixture
async def billing(billing_database):
    return BillingRepository(
        billing_database,
        subscription_price_stars=LAUNCH_STARS,
        regular_price_stars=REGULAR_STARS,
    )


async def _seed_user(factory, *, launch_slot=None, launch_eligible=False):
    user = User(
        id=uuid.uuid4(),
        telegram_id=800_000 + int(uuid.uuid4().hex[:6], 16),
        state=UserState.READY,
        launch_slot=launch_slot,
        launch_eligible=launch_eligible,
    )
    async with factory() as session:
        async with session.begin():
            session.add(user)
    return user


async def _seed_subscription(
    factory,
    user_id,
    *,
    starts_at,
    ends_at,
    promotional_price=False,
):
    subscription = Subscription(
        id=uuid.uuid4(),
        user_id=user_id,
        kind=EntitlementKind.PAID,
        state=SubscriptionState.ACTIVE,
        starts_at=starts_at,
        ends_at=ends_at,
        promotional_price=promotional_price,
    )
    async with factory() as session:
        async with session.begin():
            session.add(subscription)
    return subscription


def _event(user, quote, charge_id, *, provider_payment_charge_id=None):
    return PaymentEvent(
        user_id=user.id,
        provider=quote.provider,
        charge_id=charge_id,
        provider_payment_charge_id=provider_payment_charge_id,
        invoice_payload=quote.invoice_payload,
        currency=quote.currency,
        gross_amount=quote.gross_amount,
        telegram_user_id=user.telegram_id,
        bot_id=BOT_ID,
    )


@pytest.mark.asyncio
async def test_payment_quote_extends_the_latest_current_period(
    billing_database, billing
):
    user = await _seed_user(billing_database)
    async with billing_database() as session:
        database_now = await session.scalar(select(func.clock_timestamp()))
    existing_end = database_now + timedelta(days=5)
    await _seed_subscription(
        billing_database,
        user.id,
        starts_at=database_now - timedelta(days=25),
        ends_at=existing_end,
    )

    quote = await billing.quote_renewal(
        user.id, PaymentProvider.STARS, expected_bot_id=BOT_ID
    )

    assert quote.starts_at == existing_end
    assert quote.ends_at == existing_end + timedelta(days=30)


@pytest.mark.asyncio
async def test_lapsed_quote_starts_from_postgresql_time(billing_database, billing):
    user = await _seed_user(billing_database)
    async with billing_database() as session:
        before = await session.scalar(select(func.clock_timestamp()))

    quote = await billing.quote_renewal(
        user.id, PaymentProvider.STARS, expected_bot_id=BOT_ID
    )

    async with billing_database() as session:
        after = await session.scalar(select(func.clock_timestamp()))
    assert before <= quote.starts_at <= after
    assert quote.ends_at == quote.starts_at + timedelta(days=30)


@pytest.mark.asyncio
async def test_duplicate_successful_payment_is_concurrently_idempotent(
    billing_database, billing
):
    user = await _seed_user(billing_database)
    quote = await billing.quote_renewal(
        user.id, PaymentProvider.STARS, expected_bot_id=BOT_ID
    )
    event = _event(user, quote, "stars-charge-duplicate", provider_payment_charge_id="")

    first, second = await asyncio.gather(
        billing.apply_payment(event),
        billing.apply_payment(event),
    )

    assert first.status == PaymentState.PAID
    assert first.subscription.id == second.subscription.id
    async with billing_database() as session:
        assert (
            await session.scalar(
                select(func.count(Payment.id)).where(
                    Payment.provider_charge_id == event.charge_id
                )
            )
            == 1
        )
        assert await session.scalar(select(func.count(Subscription.id))) == 1
        payment = await session.scalar(select(Payment))
        assert payment.entitlement_ends_at - payment.entitlement_starts_at == timedelta(
            days=30
        )


@pytest.mark.asyncio
async def test_robokassa_event_cannot_activate_before_task11_verifier(
    billing_database, billing
):
    user = await _seed_user(billing_database)
    stars = await billing.quote_renewal(
        user.id, PaymentProvider.STARS, expected_bot_id=BOT_ID
    )
    robokassa = await billing.quote_renewal(user.id, PaymentProvider.ROBOKASSA)
    stars_subscription = await billing.apply_payment(
        _event(user, stars, "stars-cross-provider")
    )

    with pytest.raises(PaymentValidationError, match="Task 11"):
        await billing.apply_payment(
            PaymentEvent(
                user_id=user.id,
                provider=PaymentProvider.ROBOKASSA,
                charge_id="robokassa-cross-provider",
                invoice_payload=robokassa.invoice_payload,
                currency=robokassa.currency,
                gross_amount=robokassa.gross_amount,
            )
        )

    async with billing_database() as session:
        assert await session.scalar(select(func.count(Subscription.id))) == 1
    assert (
        stars_subscription.subscription.ends_at
        - stars_subscription.subscription.starts_at
        == timedelta(days=30)
    )


@pytest.mark.asyncio
async def test_first_100_successful_users_are_allocated_under_concurrency(
    billing_database, billing
):
    for slot in range(1, 100):
        await _seed_user(
            billing_database, launch_slot=slot, launch_eligible=True
        )
    candidates = [
        await _seed_user(billing_database),
        await _seed_user(billing_database),
    ]
    quotes = [
        await billing.quote_renewal(
            user.id, PaymentProvider.STARS, expected_bot_id=BOT_ID
        )
        for user in candidates
    ]
    assert [quote.gross_amount for quote in quotes] == [LAUNCH_STARS, LAUNCH_STARS]

    results = await asyncio.gather(
        *(
            billing.apply_payment(
                _event(user, quote, "promotion-boundary-%s" % index)
            )
            for index, (user, quote) in enumerate(zip(candidates, quotes))
        ),
        return_exceptions=True,
    )

    assert sum(
        result.status == PaymentState.PAID for result in results
    ) == 1
    assert sum(
        result.status == PaymentState.REFUND_PENDING for result in results
    ) == 1
    async with billing_database() as session:
        assert (
            await session.scalar(
                select(func.count(User.id)).where(User.launch_slot.is_not(None))
            )
            == 100
        )
        assert await session.scalar(select(func.count(Payment.id))) == 2


@pytest.mark.asyncio
async def test_launch_renewal_is_retained_only_when_payment_succeeds_before_expiry(
    billing_database, billing
):
    retained = await _seed_user(
        billing_database, launch_slot=1, launch_eligible=True
    )
    lapsed = await _seed_user(
        billing_database, launch_slot=2, launch_eligible=True
    )
    async with billing_database() as session:
        database_now = await session.scalar(select(func.clock_timestamp()))
    await _seed_subscription(
        billing_database,
        retained.id,
        starts_at=database_now - timedelta(days=20),
        ends_at=database_now + timedelta(days=10),
        promotional_price=True,
    )
    await _seed_subscription(
        billing_database,
        lapsed.id,
        starts_at=database_now - timedelta(days=31),
        ends_at=database_now - timedelta(days=1),
        promotional_price=True,
    )

    retained_quote = await billing.quote_renewal(
        retained.id, PaymentProvider.STARS, expected_bot_id=BOT_ID
    )
    lapsed_quote = await billing.quote_renewal(
        lapsed.id, PaymentProvider.STARS, expected_bot_id=BOT_ID
    )

    assert retained_quote.promotional_price is True
    assert retained_quote.gross_amount == LAUNCH_STARS
    assert lapsed_quote.promotional_price is False
    assert lapsed_quote.gross_amount == REGULAR_STARS
    async with billing_database() as session:
        lapsed_row = await session.get(User, lapsed.id)
        assert lapsed_row.launch_eligible is False


@pytest.mark.asyncio
async def test_refund_revokes_only_the_payment_period_and_is_idempotent(
    billing_database, billing
):
    user = await _seed_user(billing_database)
    first_quote = await billing.quote_renewal(
        user.id, PaymentProvider.STARS, expected_bot_id=BOT_ID
    )
    first = await billing.apply_payment(_event(user, first_quote, "refund-first"))
    second_quote = await billing.quote_renewal(
        user.id, PaymentProvider.STARS, expected_bot_id=BOT_ID
    )
    second = await billing.apply_payment(_event(user, second_quote, "refund-second"))

    refunded = await billing.apply_refund(
        PaymentProvider.STARS, "refund-first"
    )
    duplicate = await billing.apply_refund(
        PaymentProvider.STARS, "refund-first"
    )

    assert refunded.id == first.subscription.id == duplicate.id
    async with billing_database() as session:
        first_row = await session.get(Subscription, first.subscription.id)
        second_row = await session.get(Subscription, second.subscription.id)
        payments = list(
            (
                await session.execute(
                    select(Payment).order_by(Payment.created_at)
                )
            ).scalars()
        )
        assert first_row.state == SubscriptionState.REFUNDED
        assert second_row.state == SubscriptionState.ACTIVE
        assert payments[0].status == PaymentState.REFUNDED
        assert payments[1].status == PaymentState.PAID
        assert (
            await session.scalar(
                select(func.count(PaymentEventRecord.id)).where(
                    PaymentEventRecord.event_type == "refunded"
                )
            )
            == 1
        )


@pytest.mark.asyncio
async def test_refund_rejects_cross_provider_charge_lookup(
    billing_database, billing
):
    user = await _seed_user(billing_database)
    quote = await billing.quote_renewal(
        user.id, PaymentProvider.STARS, expected_bot_id=BOT_ID
    )
    await billing.apply_payment(_event(user, quote, "provider-specific-refund"))

    with pytest.raises(PaymentValidationError):
        await billing.apply_refund(
            PaymentProvider.ROBOKASSA, "provider-specific-refund"
        )


@pytest.mark.asyncio
async def test_quote_persists_immutable_inputs_and_only_a_payload_digest(
    billing_database, billing
):
    user = await _seed_user(billing_database)
    quote = await billing.quote_renewal(
        user.id, PaymentProvider.STARS, expected_bot_id=BOT_ID
    )

    async with billing_database() as session:
        stored = await session.get(BillingQuote, quote.id)
        assert stored.invoice_payload_hash != quote.invoice_payload
        assert len(stored.invoice_payload_hash) == 64
        assert stored.provider == PaymentProvider.STARS
        assert stored.currency == "XTR"
        assert stored.gross_amount == LAUNCH_STARS
        assert stored.regular_reference_rub == 700
        assert stored.launch_reference_rub == 290
        assert stored.regular_price_stars == REGULAR_STARS
        assert stored.subscription_price_stars == LAUNCH_STARS
        assert stored.consumed_at is None
        assert "invoice_payload" not in BillingQuote.__table__.columns
