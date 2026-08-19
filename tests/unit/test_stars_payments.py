import asyncio
import os
import uuid
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import RefundStarPayment
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.bot.billing_handlers import (
    StarsBillingController,
    render_payment_support,
    render_stars_offer,
)
from app.bot.middleware import TenantContextMiddleware
from app.enums import PaymentProvider, PaymentState, SubscriptionState, UserState
from app.models import Base, BillingQuote, Payment, Subscription, User
from app.repositories.billing import (
    BillingRepository,
    CompensatingRefundPending,
)
from app.services.advisory_locks import hold_identity_quarantine_boundary


LAUNCH_STARS = 100
REGULAR_STARS = 200
BOT_ID = 900_001


def test_promotional_stars_offer_shows_crossed_regular_and_current_price():
    html_text, invoice_text = render_stars_offer(
        launch_stars=100,
        regular_stars=200,
        promotional=True,
    )

    assert html_text == "<s>200 ⭐</s> <b>100 ⭐ сейчас</b>"
    assert invoice_text == "Обычная цена 200 ⭐. Сейчас 100 ⭐."


def test_regular_stars_offer_does_not_claim_promotion():
    html_text, invoice_text = render_stars_offer(
        launch_stars=100,
        regular_stars=200,
        promotional=False,
    )

    assert html_text == "<b>200 ⭐</b>"
    assert invoice_text == "Цена 200 ⭐."


def _test_database_url():
    value = os.environ.get("TEST_DATABASE_URL")
    if not value:
        pytest.skip("TEST_DATABASE_URL is required for Stars payment tests")
    return value


@pytest_asyncio.fixture
async def stars_database():
    schema = "task10_stars_%s" % uuid.uuid4().hex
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
async def user(stars_database):
    row = User(
        id=uuid.uuid4(),
        telegram_id=1_000_000 + int(uuid.uuid4().hex[:6], 16),
        state=UserState.READY,
        launch_eligible=False,
    )
    async with stars_database() as session:
        async with session.begin():
            session.add(row)
    return row


@pytest_asyncio.fixture
async def billing(stars_database):
    return BillingRepository(
        stars_database,
        subscription_price_stars=LAUNCH_STARS,
        regular_price_stars=REGULAR_STARS,
    )


class FakeBot:
    def __init__(self, *, bot_id=BOT_ID, refund_result=True):
        self.id = bot_id
        self.refund_result = refund_result
        self.invoices = []
        self.refunds = []

    async def send_invoice(self, **kwargs):
        self.invoices.append(kwargs)
        return SimpleNamespace(message_id=1)

    async def refund_star_payment(self, **kwargs):
        self.refunds.append(kwargs)
        return self.refund_result


class FakeMessage:
    def __init__(
        self,
        telegram_id,
        successful_payment=None,
        refunded_payment=None,
    ):
        self.from_user = SimpleNamespace(id=telegram_id)
        self.chat = SimpleNamespace(id=telegram_id)
        self.successful_payment = successful_payment
        self.refunded_payment = refunded_payment
        self.answers = []

    async def answer(self, text, **kwargs):
        self.answers.append((text, kwargs))


class FakePreCheckout:
    def __init__(self, telegram_id, quote, **overrides):
        self.id = overrides.get("query_id", "precheckout-%s" % uuid.uuid4())
        self.from_user = SimpleNamespace(id=telegram_id)
        self.currency = overrides.get("currency", quote.currency)
        self.total_amount = overrides.get("total_amount", quote.gross_amount)
        self.invoice_payload = overrides.get("invoice_payload", quote.invoice_payload)
        self.answers = []

    async def answer(self, **kwargs):
        self.answers.append(kwargs)


def _successful_payment(quote, charge_id="stars-success", **overrides):
    return SimpleNamespace(
        currency=overrides.get("currency", quote.currency),
        total_amount=overrides.get("total_amount", quote.gross_amount),
        invoice_payload=overrides.get("invoice_payload", quote.invoice_payload),
        telegram_payment_charge_id=overrides.get(
            "telegram_payment_charge_id", charge_id
        ),
        provider_payment_charge_id=overrides.get(
            "provider_payment_charge_id", ""
        ),
    )


@pytest.mark.asyncio
async def test_native_invoice_uses_xtr_configured_amount_and_no_provider_token(
    user, billing
):
    bot = FakeBot()
    message = FakeMessage(user.telegram_id)
    controller = StarsBillingController(billing)

    quote = await controller.send_invoice(message, user.id, bot)

    assert quote.gross_amount == LAUNCH_STARS
    assert len(bot.invoices) == 1
    invoice = bot.invoices[0]
    assert invoice["chat_id"] == user.telegram_id
    assert invoice["currency"] == "XTR"
    assert invoice["prices"][0].amount == LAUNCH_STARS
    assert invoice["payload"] == quote.invoice_payload
    assert "provider_token" not in invoice
    assert invoice["start_parameter"]
    assert "~~" not in invoice["description"]
    assert "Обычная цена 200 ⭐. Сейчас 100 ⭐." in invoice["description"]
    assert message.answers[0] == (
        "Подписка на 30 дней: <s>200 ⭐</s> <b>100 ⭐ сейчас</b>",
        {"parse_mode": "HTML"},
    )
    assert "Период:" not in invoice["description"]
    assert "30 дней с момента активации" in invoice["description"]
    assert "%s XTR" % LAUNCH_STARS in invoice["description"]


@pytest.mark.asyncio
async def test_regular_stars_invoice_does_not_claim_launch_price(
    stars_database, user, billing
):
    async with stars_database() as session:
        async with session.begin():
            session.add_all(
                [
                    User(
                        telegram_id=34_000_000 + slot,
                        state=UserState.READY,
                        launch_slot=slot,
                        launch_eligible=False,
                    )
                    for slot in range(1, 101)
                ]
            )
    bot = FakeBot()

    quote = await StarsBillingController(billing).send_invoice(
        FakeMessage(user.telegram_id), user.id, bot
    )

    assert quote.promotional_price is False
    assert quote.gross_amount == REGULAR_STARS
    assert "Сейчас 100 ⭐" not in bot.invoices[0]["description"]
    assert "Цена 200 ⭐." in bot.invoices[0]["description"]


@pytest.mark.asyncio
async def test_pre_checkout_validation_never_activates_access(
    stars_database, user, billing
):
    bot = FakeBot()
    controller = StarsBillingController(billing)
    quote = await controller.send_invoice(FakeMessage(user.telegram_id), user.id, bot)
    query = FakePreCheckout(user.telegram_id, quote)

    accepted = await controller.handle_pre_checkout(query, user.id, bot)

    assert accepted is True
    assert query.answers == [{"ok": True, "request_timeout": 1}]
    async with stars_database() as session:
        assert await session.scalar(select(func.count(Subscription.id))) == 0
        assert await session.scalar(select(func.count(Payment.id))) == 0


@pytest.mark.asyncio
async def test_pre_checkout_id_is_persisted_and_only_same_replay_is_accepted(
    stars_database, user, billing
):
    bot = FakeBot()
    controller = StarsBillingController(billing)
    quote = await controller.send_invoice(
        FakeMessage(user.telegram_id), user.id, bot
    )
    original = FakePreCheckout(
        user.telegram_id, quote, query_id="telegram-precheckout-1"
    )
    replay = FakePreCheckout(
        user.telegram_id, quote, query_id="telegram-precheckout-1"
    )
    second = FakePreCheckout(
        user.telegram_id, quote, query_id="telegram-precheckout-2"
    )

    assert await controller.handle_pre_checkout(
        original, user.id, bot
    ) is True
    assert await controller.handle_pre_checkout(replay, user.id, bot) is True
    assert await controller.handle_pre_checkout(second, user.id, bot) is False

    async with stars_database() as session:
        row = await session.get(BillingQuote, quote.id)
        assert row.pre_checkout_query_id == "telegram-precheckout-1"
        assert row.pre_checkout_accepted_at is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,value",
    (
        ("currency", "RUB"),
        ("total_amount", LAUNCH_STARS + 1),
        ("invoice_payload", "forged-payload"),
    ),
)
async def test_pre_checkout_rejects_any_quote_mismatch(
    user, billing, field, value
):
    bot = FakeBot()
    controller = StarsBillingController(billing)
    quote = await controller.send_invoice(FakeMessage(user.telegram_id), user.id, bot)
    query = FakePreCheckout(user.telegram_id, quote, **{field: value})

    accepted = await controller.handle_pre_checkout(query, user.id, bot)

    assert accepted is False
    assert query.answers[0]["ok"] is False


@pytest.mark.asyncio
async def test_pre_checkout_rejects_stale_launch_quote_after_slot_boundary(
    stars_database, user, billing
):
    bot = FakeBot()
    controller = StarsBillingController(billing)
    quote = await controller.send_invoice(FakeMessage(user.telegram_id), user.id, bot)
    async with stars_database() as session:
        async with session.begin():
            session.add_all(
                [
                    User(
                        telegram_id=30_000_000 + slot,
                        state=UserState.READY,
                        launch_slot=slot,
                        launch_eligible=True,
                    )
                    for slot in range(1, 101)
                ]
            )
    query = FakePreCheckout(user.telegram_id, quote)

    accepted = await controller.handle_pre_checkout(query, user.id, bot)

    assert accepted is False
    assert query.answers[0]["ok"] is False


@pytest.mark.asyncio
async def test_concurrent_pre_checkout_reserves_only_the_final_launch_slot(
    stars_database, billing
):
    async with stars_database() as session:
        async with session.begin():
            session.add_all(
                [
                    User(
                        telegram_id=31_000_000 + slot,
                        state=UserState.READY,
                        launch_slot=slot,
                        launch_eligible=True,
                    )
                    for slot in range(1, 100)
                ]
            )
    candidates = []
    async with stars_database() as session:
        async with session.begin():
            for index in range(2):
                candidate = User(
                    id=uuid.uuid4(),
                    telegram_id=32_000_000 + index,
                    state=UserState.READY,
                )
                session.add(candidate)
                candidates.append(candidate)
    controllers = [StarsBillingController(billing) for _ in candidates]
    bots = [FakeBot() for _ in candidates]
    quotes = await asyncio.gather(
        *(
            controller.send_invoice(
                FakeMessage(candidate.telegram_id), candidate.id, bot
            )
            for controller, candidate, bot in zip(
                controllers, candidates, bots
            )
        )
    )
    queries = [
        FakePreCheckout(candidate.telegram_id, quote)
        for candidate, quote in zip(candidates, quotes)
    ]

    accepted = await asyncio.gather(
        *(
            controller.handle_pre_checkout(
                query, candidate.id, bot
            )
            for controller, query, candidate, bot in zip(
                controllers, queries, candidates, bots
            )
        )
    )

    assert sorted(accepted) == [False, True]


@pytest.mark.asyncio
async def test_pre_checkout_db_work_is_bounded_before_telegram_answer():
    class SlowBilling:
        async def validate_pre_checkout(self, *args, **kwargs):
            await asyncio.sleep(0.05)

    quote = SimpleNamespace(
        currency="XTR", gross_amount=1, invoice_payload="payload"
    )
    query = FakePreCheckout(123, quote)
    controller = StarsBillingController(
        SlowBilling(), pre_checkout_timeout_seconds=0.01
    )

    accepted = await controller.handle_pre_checkout(
        query, uuid.uuid4(), FakeBot()
    )

    assert accepted is False
    assert query.answers[0]["ok"] is False
    assert query.answers[0]["request_timeout"] == 1


@pytest.mark.asyncio
async def test_successful_payment_is_the_only_stars_activation_boundary(
    stars_database, user, billing
):
    bot = FakeBot()
    controller = StarsBillingController(billing)
    quote = await controller.send_invoice(FakeMessage(user.telegram_id), user.id, bot)
    message = FakeMessage(
        user.telegram_id,
        successful_payment=_successful_payment(quote),
    )

    outcome = await controller.handle_successful_payment(
        message, user.id, bot
    )

    assert outcome.status == PaymentState.PAID
    assert outcome.subscription.state == SubscriptionState.ACTIVE
    async with stars_database() as session:
        assert await session.scalar(select(func.count(Subscription.id))) == 1
        payment = await session.scalar(select(Payment))
        assert payment.provider == PaymentProvider.STARS
        assert payment.provider_charge_id == "stars-success"
        assert payment.currency == "XTR"
        assert payment.gross_amount == LAUNCH_STARS


@pytest.mark.asyncio
async def test_two_distinct_charges_for_one_quote_record_and_refund_extra(
    stars_database, user, billing
):
    invoice_bot = FakeBot()
    controller = StarsBillingController(billing)
    quote = await controller.send_invoice(
        FakeMessage(user.telegram_id), user.id, invoice_bot
    )
    assert await controller.handle_pre_checkout(
        FakePreCheckout(
            user.telegram_id,
            quote,
            query_id="double-charge-precheckout",
        ),
        user.id,
        invoice_bot,
    ) is True
    first = _successful_payment(quote, charge_id="double-charge-first")
    second = _successful_payment(quote, charge_id="double-charge-extra")

    active = await controller.handle_successful_payment(
        FakeMessage(user.telegram_id, successful_payment=first),
        user.id,
        invoice_bot,
    )
    assert active.status == PaymentState.PAID

    failed_refund_bot = FakeBot(refund_result=False)
    with pytest.raises(ValueError):
        await controller.handle_successful_payment(
            FakeMessage(user.telegram_id, successful_payment=second),
            user.id,
            failed_refund_bot,
        )

    async with stars_database() as session:
        payments = list(
            await session.scalars(
                select(Payment).order_by(Payment.provider_charge_id)
            )
        )
        assert len(payments) == 2
        extra = next(
            row
            for row in payments
            if row.provider_charge_id == "double-charge-extra"
        )
        assert extra.subscription_id is None
        assert extra.status == PaymentState.REFUND_PENDING
        assert await session.scalar(select(func.count(Subscription.id))) == 1

    retry_bot = FakeBot()
    refunded = await controller.handle_successful_payment(
        FakeMessage(user.telegram_id, successful_payment=second),
        user.id,
        retry_bot,
    )

    assert refunded.status == PaymentState.REFUNDED
    assert retry_bot.refunds == [
        {
            "user_id": user.telegram_id,
            "telegram_payment_charge_id": "double-charge-extra",
        }
    ]
    async with stars_database() as session:
        assert (
            await session.scalar(
                select(func.count(Payment.id)).where(
                    Payment.quote_id == quote.id
                )
            )
            == 2
        )
        assert await session.scalar(select(func.count(Subscription.id))) == 1


@pytest.mark.asyncio
async def test_successful_payment_replay_during_refund_pending_is_not_active(
    user, billing
):
    bot = FakeBot()
    controller = StarsBillingController(billing)
    quote = await controller.send_invoice(
        FakeMessage(user.telegram_id), user.id, bot
    )
    successful = _successful_payment(
        quote, charge_id="pending-success-replay"
    )
    active = await controller.handle_successful_payment(
        FakeMessage(user.telegram_id, successful_payment=successful),
        user.id,
        bot,
    )
    assert active.status == PaymentState.PAID
    await billing.begin_refund(
        user.id, PaymentProvider.STARS, "pending-success-replay"
    )

    pending = await controller.handle_successful_payment(
        FakeMessage(user.telegram_id, successful_payment=successful),
        user.id,
        bot,
    )

    assert pending.status == PaymentState.REFUND_PENDING
    assert pending.subscription is not None


@pytest.mark.asyncio
async def test_launch_expiry_after_pre_checkout_is_refunded_and_audited(
    stars_database, billing
):
    user = User(
        id=uuid.uuid4(),
        telegram_id=33_000_001,
        state=UserState.READY,
        launch_slot=1,
        launch_eligible=True,
    )
    async with stars_database() as session:
        async with session.begin():
            now = await session.scalar(select(func.clock_timestamp()))
            session.add(user)
            await session.flush()
            current = Subscription(
                user_id=user.id,
                kind="paid",
                state="active",
                starts_at=now - timedelta(days=29),
                ends_at=now + timedelta(minutes=5),
                promotional_price=True,
            )
            session.add(current)
    bot = FakeBot()
    controller = StarsBillingController(billing)
    quote = await controller.send_invoice(
        FakeMessage(user.telegram_id), user.id, bot
    )
    query = FakePreCheckout(user.telegram_id, quote)
    assert await controller.handle_pre_checkout(query, user.id, bot) is True
    async with stars_database() as session:
        async with session.begin():
            row = await session.get(Subscription, current.id)
            database_now = await session.scalar(select(func.clock_timestamp()))
            row.ends_at = database_now - timedelta(seconds=1)
            row.starts_at = row.ends_at - timedelta(days=30)
    message = FakeMessage(
        user.telegram_id,
        successful_payment=_successful_payment(
            quote, charge_id="lapsed-after-precheckout"
        ),
    )

    outcome = await controller.handle_successful_payment(
        message, user.id, bot
    )

    assert outcome.status == PaymentState.REFUNDED
    assert bot.refunds == [
        {
            "user_id": user.telegram_id,
            "telegram_payment_charge_id": "lapsed-after-precheckout",
        }
    ]
    async with stars_database() as session:
        payment = await session.scalar(
            select(Payment).where(
                Payment.provider_charge_id == "lapsed-after-precheckout"
            )
        )
        assert payment is not None
        assert payment.status.value == "refunded"
        assert payment.subscription_id is None
        assert (
            await session.scalar(
                select(func.count(Subscription.id)).where(
                    Subscription.user_id == user.id
                )
            )
            == 1
        )


@pytest.mark.asyncio
async def test_expired_quote_after_valid_pre_checkout_is_compensated(
    stars_database, user, billing
):
    bot = FakeBot()
    controller = StarsBillingController(billing)
    quote = await controller.send_invoice(
        FakeMessage(user.telegram_id), user.id, bot
    )
    query = FakePreCheckout(user.telegram_id, quote)
    assert await controller.handle_pre_checkout(query, user.id, bot) is True
    async with stars_database() as session:
        async with session.begin():
            row = await session.get(BillingQuote, quote.id)
            database_now = await session.scalar(select(func.clock_timestamp()))
            row.expires_at = database_now - timedelta(seconds=1)

    outcome = await controller.handle_successful_payment(
        FakeMessage(
            user.telegram_id,
            successful_payment=_successful_payment(
                quote, charge_id="expired-after-precheckout"
            ),
        ),
        user.id,
        bot,
    )

    assert outcome.status == PaymentState.REFUNDED
    assert bot.refunds == [
        {
            "user_id": user.telegram_id,
            "telegram_payment_charge_id": "expired-after-precheckout",
        }
    ]
    async with stars_database() as session:
        payment = await session.scalar(
            select(Payment).where(
                Payment.provider_charge_id == "expired-after-precheckout"
            )
        )
        assert payment.status.value == "refunded"
        assert payment.subscription_id is None


@pytest.mark.asyncio
async def test_post_pre_checkout_identity_quarantine_compensation_is_retryable(
    stars_database, user, billing
):
    controller = StarsBillingController(billing)
    invoice_bot = FakeBot()
    quote = await controller.send_invoice(
        FakeMessage(user.telegram_id), user.id, invoice_bot
    )
    query = FakePreCheckout(user.telegram_id, quote)
    assert (
        await controller.handle_pre_checkout(query, user.id, invoice_bot)
        is True
    )
    async with stars_database() as session:
        async with session.begin():
            row = await session.get(User, user.id)
            row.identity_conflicted_at = await session.scalar(
                select(func.clock_timestamp())
            )
    successful = _successful_payment(
        quote, charge_id="quarantined-after-precheckout"
    )
    failed_bot = FakeBot(refund_result=False)

    with pytest.raises(ValueError):
        await controller.handle_successful_payment(
            FakeMessage(user.telegram_id, successful_payment=successful),
            user.id,
            failed_bot,
        )

    async with stars_database() as session:
        payment = await session.scalar(
            select(Payment).where(
                Payment.provider_charge_id
                == "quarantined-after-precheckout"
            )
        )
        assert payment.status.value == "refund_pending"
        assert payment.subscription_id is None

    retry_bot = FakeBot()
    outcome = await controller.handle_successful_payment(
        FakeMessage(user.telegram_id, successful_payment=successful),
        user.id,
        retry_bot,
    )

    assert outcome.status == PaymentState.REFUNDED
    assert len(failed_bot.refunds) == 1
    assert len(retry_bot.refunds) == 1
    async with stars_database() as session:
        payment = await session.scalar(
            select(Payment).where(
                Payment.provider_charge_id
                == "quarantined-after-precheckout"
            )
        )
        assert payment.status.value == "refunded"
        assert payment.subscription_id is None
        assert await session.scalar(select(func.count(Subscription.id))) == 0


@pytest.mark.asyncio
async def test_compensating_refund_network_error_stays_durably_pending(
    stars_database, user, billing
):
    quote = await StarsBillingController(billing).send_invoice(
        FakeMessage(user.telegram_id), user.id, FakeBot()
    )
    async with stars_database() as session:
        async with session.begin():
            row = await session.get(User, user.id)
            row.identity_conflicted_at = await session.scalar(
                select(func.clock_timestamp())
            )

    class NetworkErrorBot(FakeBot):
        async def refund_star_payment(self, **kwargs):
            self.refunds.append(kwargs)
            raise TelegramNetworkError(
                RefundStarPayment(**kwargs),
                "synthetic uncertain network failure",
            )

    with pytest.raises(CompensatingRefundPending):
        await StarsBillingController(billing).handle_successful_payment(
            FakeMessage(
                user.telegram_id,
                successful_payment=_successful_payment(
                    quote, charge_id="network-error-compensation"
                ),
            ),
            user.id,
            NetworkErrorBot(),
        )

    async with stars_database() as session:
        payment = await session.scalar(
            select(Payment).where(
                Payment.provider_charge_id == "network-error-compensation"
            )
        )
        assert payment.status == PaymentState.REFUND_PENDING
        assert payment.subscription_id is None


@pytest.mark.asyncio
async def test_already_refunded_error_reconciles_crash_after_provider_success(
    stars_database, user
):
    class CrashOnceBilling(BillingRepository):
        crash = True

        async def confirm_compensated_stars_refund(
            self, event, *, connection=None
        ):
            if self.crash:
                self.crash = False
                raise RuntimeError("synthetic crash after provider success")
            return await super().confirm_compensated_stars_refund(
                event, connection=connection
            )

    billing = CrashOnceBilling(
        stars_database,
        subscription_price_stars=LAUNCH_STARS,
        regular_price_stars=REGULAR_STARS,
    )
    quote = await StarsBillingController(billing).send_invoice(
        FakeMessage(user.telegram_id), user.id, FakeBot()
    )
    async with stars_database() as session:
        async with session.begin():
            row = await session.get(User, user.id)
            row.identity_conflicted_at = await session.scalar(
                select(func.clock_timestamp())
            )
    successful = _successful_payment(
        quote, charge_id="already-refunded-reconcile"
    )

    with pytest.raises(RuntimeError, match="synthetic crash"):
        await StarsBillingController(billing).handle_successful_payment(
            FakeMessage(user.telegram_id, successful_payment=successful),
            user.id,
            FakeBot(),
        )

    class AlreadyRefundedBot(FakeBot):
        async def refund_star_payment(self, **kwargs):
            self.refunds.append(kwargs)
            raise TelegramBadRequest(
                RefundStarPayment(**kwargs),
                "Bad Request: CHARGE_ALREADY_REFUNDED",
            )

    outcome = await StarsBillingController(
        billing
    ).handle_successful_payment(
        FakeMessage(user.telegram_id, successful_payment=successful),
        user.id,
        AlreadyRefundedBot(),
    )

    assert outcome.status == PaymentState.REFUNDED
    async with stars_database() as session:
        payment = await session.scalar(
            select(Payment).where(
                Payment.provider_charge_id == "already-refunded-reconcile"
            )
        )
        assert payment.status == PaymentState.REFUNDED


@pytest.mark.asyncio
async def test_manual_refund_already_refunded_error_reconciles_pending_period(
    stars_database, user, billing
):
    controller = StarsBillingController(billing)
    quote = await controller.send_invoice(
        FakeMessage(user.telegram_id), user.id, FakeBot()
    )
    outcome = await controller.handle_successful_payment(
        FakeMessage(
            user.telegram_id,
            successful_payment=_successful_payment(
                quote, charge_id="manual-already-refunded"
            ),
        ),
        user.id,
        FakeBot(),
    )
    await billing.begin_refund(
        user.id,
        PaymentProvider.STARS,
        "manual-already-refunded",
    )

    class AlreadyRefundedBot(FakeBot):
        async def refund_star_payment(self, **kwargs):
            raise TelegramBadRequest(
                RefundStarPayment(**kwargs),
                "Bad Request: CHARGE_ALREADY_REFUNDED",
            )

    reconciled = await controller.refund_stars_payment(
        user.id,
        "manual-already-refunded",
        AlreadyRefundedBot(),
    )

    assert reconciled.id == outcome.subscription.id
    async with stars_database() as session:
        payment = await session.scalar(
            select(Payment).where(
                Payment.provider_charge_id == "manual-already-refunded"
            )
        )
        assert payment.status == PaymentState.REFUNDED


@pytest.mark.asyncio
async def test_concurrent_compensation_calls_stars_refund_once(
    stars_database, user, billing
):
    bot = FakeBot()
    controller = StarsBillingController(billing)
    quote = await controller.send_invoice(
        FakeMessage(user.telegram_id), user.id, bot
    )
    query = FakePreCheckout(user.telegram_id, quote)
    assert await controller.handle_pre_checkout(query, user.id, bot) is True
    async with stars_database() as session:
        async with session.begin():
            row = await session.get(User, user.id)
            row.identity_conflicted_at = await session.scalar(
                select(func.clock_timestamp())
            )
    successful = _successful_payment(
        quote, charge_id="concurrent-compensation"
    )

    results = await asyncio.gather(
        *(
            controller.handle_successful_payment(
                FakeMessage(
                    user.telegram_id, successful_payment=successful
                ),
                user.id,
                bot,
            )
            for _ in range(2)
        ),
        return_exceptions=True,
    )

    assert all(result.status == PaymentState.REFUNDED for result in results)
    assert bot.refunds == [
        {
            "user_id": user.telegram_id,
            "telegram_payment_charge_id": "concurrent-compensation",
        }
    ]


@pytest.mark.asyncio
async def test_identity_quarantine_linearizes_before_payment_activation(
    stars_database, user, billing
):
    bot = FakeBot()
    controller = StarsBillingController(billing)
    quote = await controller.send_invoice(
        FakeMessage(user.telegram_id), user.id, bot
    )
    acquired = asyncio.Event()
    write_conflict = asyncio.Event()

    async def quarantine():
        async with hold_identity_quarantine_boundary(
            stars_database,
            (),
            (user.id,),
        ):
            acquired.set()
            await write_conflict.wait()
            async with stars_database() as session:
                async with session.begin():
                    row = await session.get(User, user.id)
                    row.identity_conflicted_at = await session.scalar(
                        select(func.clock_timestamp())
                    )

    quarantine_task = asyncio.create_task(quarantine())
    await asyncio.wait_for(acquired.wait(), timeout=2)
    activation = asyncio.create_task(
        controller.handle_successful_payment(
            FakeMessage(
                user.telegram_id,
                successful_payment=_successful_payment(
                    quote, charge_id="quarantine-before-activation"
                ),
            ),
            user.id,
            bot,
        )
    )
    await asyncio.sleep(0.1)
    async with stars_database() as session:
        subscription_count_before_release = await session.scalar(
            select(func.count(Subscription.id))
        )
    write_conflict.set()
    await asyncio.wait_for(quarantine_task, timeout=2)
    outcome = await asyncio.wait_for(activation, timeout=2)

    assert subscription_count_before_release == 0
    assert outcome.status == PaymentState.REFUNDED
    async with stars_database() as session:
        assert await session.scalar(select(func.count(Subscription.id))) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mutation",
    ("wrong_user", "wrong_bot", "wrong_amount", "wrong_currency", "wrong_payload"),
)
async def test_forged_or_mismatched_success_update_never_grants_access(
    stars_database, user, billing, mutation
):
    bot = FakeBot()
    controller = StarsBillingController(billing)
    quote = await controller.send_invoice(FakeMessage(user.telegram_id), user.id, bot)
    telegram_id = user.telegram_id
    success = _successful_payment(quote, charge_id="forged-%s" % mutation)
    if mutation == "wrong_user":
        telegram_id += 1
    elif mutation == "wrong_bot":
        bot = FakeBot(bot_id=BOT_ID + 1)
    elif mutation == "wrong_amount":
        success.total_amount += 1
    elif mutation == "wrong_currency":
        success.currency = "RUB"
    elif mutation == "wrong_payload":
        success.invoice_payload = "forged"
    message = FakeMessage(telegram_id, successful_payment=success)

    with pytest.raises(ValueError):
        await controller.handle_successful_payment(message, user.id, bot)

    async with stars_database() as session:
        assert await session.scalar(select(func.count(Subscription.id))) == 0
        assert await session.scalar(select(func.count(Payment.id))) == 0


@pytest.mark.asyncio
async def test_stars_refund_calls_original_provider_then_revokes_affected_period(
    stars_database, user, billing
):
    bot = FakeBot()
    controller = StarsBillingController(billing)
    quote = await controller.send_invoice(FakeMessage(user.telegram_id), user.id, bot)
    outcome = await controller.handle_successful_payment(
        FakeMessage(
            user.telegram_id,
            successful_payment=_successful_payment(
                quote, charge_id="stars-refund-target"
            ),
        ),
        user.id,
        bot,
    )

    refunded = await controller.refund_stars_payment(
        user.id, "stars-refund-target", bot
    )

    assert refunded.id == outcome.subscription.id
    assert bot.refunds == [
        {
            "user_id": user.telegram_id,
            "telegram_payment_charge_id": "stars-refund-target",
        }
    ]
    async with stars_database() as session:
        row = await session.get(Subscription, outcome.subscription.id)
        owner = await session.get(User, user.id)
        assert row.state == SubscriptionState.REFUNDED
        assert owner.launch_eligible is False


@pytest.mark.asyncio
async def test_duplicate_refund_does_not_call_provider_twice(
    stars_database, user, billing
):
    bot = FakeBot()
    controller = StarsBillingController(billing)
    quote = await controller.send_invoice(
        FakeMessage(user.telegram_id), user.id, bot
    )
    outcome = await controller.handle_successful_payment(
        FakeMessage(
            user.telegram_id,
            successful_payment=_successful_payment(
                quote, charge_id="duplicate-refund"
            ),
        ),
        user.id,
        bot,
    )

    first = await controller.refund_stars_payment(
        user.id, "duplicate-refund", bot
    )
    second = await controller.refund_stars_payment(
        user.id, "duplicate-refund", bot
    )

    assert first.id == outcome.subscription.id
    assert second.id == outcome.subscription.id
    assert bot.refunds == [
        {
            "user_id": user.telegram_id,
            "telegram_payment_charge_id": "duplicate-refund",
        }
    ]


@pytest.mark.asyncio
async def test_successful_payment_replay_after_refund_never_claims_active_access(
    user, billing
):
    bot = FakeBot()
    controller = StarsBillingController(billing)
    quote = await controller.send_invoice(
        FakeMessage(user.telegram_id), user.id, bot
    )
    successful = _successful_payment(
        quote, charge_id="refunded-success-replay"
    )
    await controller.handle_successful_payment(
        FakeMessage(user.telegram_id, successful_payment=successful),
        user.id,
        bot,
    )
    await controller.refund_stars_payment(
        user.id, "refunded-success-replay", bot
    )

    outcome = await controller.handle_successful_payment(
        FakeMessage(user.telegram_id, successful_payment=successful),
        user.id,
        bot,
    )

    assert outcome.status == PaymentState.REFUNDED
    assert len(bot.refunds) == 1


@pytest.mark.asyncio
async def test_failed_provider_refund_keeps_durable_pending_intent(
    stars_database, user, billing
):
    setup_bot = FakeBot()
    controller = StarsBillingController(billing)
    quote = await controller.send_invoice(
        FakeMessage(user.telegram_id), user.id, setup_bot
    )
    await controller.handle_successful_payment(
        FakeMessage(
            user.telegram_id,
            successful_payment=_successful_payment(
                quote, charge_id="refund-pending"
            ),
        ),
        user.id,
        setup_bot,
    )

    with pytest.raises(ValueError):
        await controller.refund_stars_payment(
            user.id, "refund-pending", FakeBot(refund_result=False)
        )

    async with stars_database() as session:
        payment = await session.scalar(
            select(Payment).where(
                Payment.provider_charge_id == "refund-pending"
            )
        )
        subscription = await session.get(
            Subscription, payment.subscription_id
        )
        assert payment.status.value == "refund_pending"
        assert subscription.state == SubscriptionState.ACTIVE


@pytest.mark.asyncio
async def test_refunded_payment_update_reconciles_durable_pending_refund(
    stars_database, user, billing
):
    bot = FakeBot()
    controller = StarsBillingController(billing)
    quote = await controller.send_invoice(
        FakeMessage(user.telegram_id), user.id, bot
    )
    successful = _successful_payment(
        quote, charge_id="refund-update-reconcile"
    )
    outcome = await controller.handle_successful_payment(
        FakeMessage(user.telegram_id, successful_payment=successful),
        user.id,
        bot,
    )
    await billing.begin_refund(
        user.id,
        PaymentProvider.STARS,
        "refund-update-reconcile",
    )

    reconciled = await controller.handle_refunded_payment(
        FakeMessage(
            user.telegram_id,
            refunded_payment=successful,
        ),
        user.id,
        bot,
    )

    assert reconciled.id == outcome.subscription.id
    async with stars_database() as session:
        payment = await session.scalar(
            select(Payment).where(
                Payment.provider_charge_id == "refund-update-reconcile"
            )
        )
        assert payment.status.value == "refunded"


def test_payment_support_is_provider_specific_and_contains_no_external_checkout():
    text = render_payment_support()

    assert "/paysupport" in text
    assert "Telegram Stars" in text
    assert "Robokassa" not in text
    assert "карта" not in text.lower()


@pytest.mark.asyncio
async def test_uninvited_pre_checkout_is_rejected_with_payment_answer_shape():
    class MissingUsers:
        async def get_by_telegram_id(self, telegram_id):
            return None

    class Query:
        from_user = SimpleNamespace(id=404)
        invoice_payload = "unknown"

        def __init__(self):
            self.answers = []

        async def answer(self, **kwargs):
            self.answers.append(kwargs)

    query = Query()
    called = False

    async def handler(event, data):
        nonlocal called
        called = True

    result = await TenantContextMiddleware(MissingUsers())(
        handler, query, {}
    )

    assert result is None
    assert called is False
    assert query.answers == [
        {
            "ok": False,
            "error_message": "Доступ возможен только по приглашению.",
        }
    ]


@pytest.mark.asyncio
async def test_stars_refund_holds_user_external_boundary_through_provider_and_db():
    state = {"held": False}
    user_id = uuid.uuid4()

    class BoundaryBilling:
        @asynccontextmanager
        async def hold_refund_boundary(self, supplied_user_id):
            assert supplied_user_id == user_id
            state["held"] = True
            try:
                yield "pinned-connection"
            finally:
                state["held"] = False

        async def begin_refund(
            self,
            supplied_user_id,
            provider,
            charge_id,
            *,
            connection=None,
        ):
            assert state["held"] is True
            assert connection == "pinned-connection"
            return SimpleNamespace(
                telegram_user_id=777,
                charge_id=charge_id,
                status=PaymentState.REFUND_PENDING,
            )

        async def apply_refund(
            self, provider, charge_id, *, connection=None
        ):
            assert state["held"] is True
            assert connection == "pinned-connection"
            return "refunded"

    class BoundaryBot:
        async def refund_star_payment(self, **kwargs):
            assert state["held"] is True
            return True

    result = await StarsBillingController(BoundaryBilling()).refund_stars_payment(
        user_id, "boundary-charge", BoundaryBot()
    )

    assert result == "refunded"
    assert state["held"] is False
