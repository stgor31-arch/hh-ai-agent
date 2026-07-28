import os
import uuid
from datetime import datetime, timezone

import pytest
import pytest_asyncio
from aiogram import Bot, Dispatcher, Router
from aiogram.client.session.base import BaseSession
from aiogram.methods import (
    AnswerPreCheckoutQuery,
    RefundStarPayment,
    SendMessage,
)
from aiogram.types import (
    Chat,
    Message,
    PreCheckoutQuery,
    RefundedPayment,
    SuccessfulPayment,
    Update,
    User as TelegramUser,
)
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.bot.billing_handlers import StarsBillingController, register_billing_handlers
from app.bot.middleware import TenantContextMiddleware
from app.enums import PaymentProvider, PaymentState, SubscriptionState, UserState
from app.models import Base, Payment, Subscription, User
from app.repositories.billing import BillingRepository
from app.repositories.users import UsersRepository


def _test_database_url():
    value = os.environ.get("TEST_DATABASE_URL")
    if not value:
        pytest.fail("TEST_DATABASE_URL is required for routed billing tests")
    return value


@pytest_asyncio.fixture
async def billing_database():
    schema = "task10_routes_%s" % uuid.uuid4().hex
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


class RecordingSession(BaseSession):
    def __init__(self, *, refund_results=()):
        super().__init__()
        self.methods = []
        self.refund_results = list(refund_results)

    async def close(self):
        return None

    async def make_request(self, bot, method, timeout=None):
        self.methods.append(method)
        if isinstance(method, RefundStarPayment):
            return (
                self.refund_results.pop(0)
                if self.refund_results
                else True
            )
        if isinstance(method, AnswerPreCheckoutQuery):
            return True
        if isinstance(method, SendMessage):
            return Message(
                message_id=10_000 + len(self.methods),
                date=datetime.now(timezone.utc),
                chat=Chat(id=int(method.chat_id), type="private"),
                text=method.text,
            )
        raise AssertionError("unexpected Telegram method %s" % type(method).__name__)

    async def stream_content(
        self,
        url,
        headers=None,
        timeout=30,
        chunk_size=65536,
        raise_for_status=True,
    ):
        if False:
            yield b""


def _message(telegram_id, *, successful=None, refunded=None, text_value=None):
    return Message(
        message_id=1,
        date=datetime.now(timezone.utc),
        chat=Chat(id=telegram_id, type="private"),
        from_user=TelegramUser(
            id=telegram_id,
            is_bot=False,
            first_name="Billing",
        ),
        text=text_value,
        successful_payment=successful,
        refunded_payment=refunded,
    )


def _successful(quote, charge_id):
    return SuccessfulPayment(
        currency=quote.currency,
        total_amount=quote.gross_amount,
        invoice_payload=quote.invoice_payload,
        telegram_payment_charge_id=charge_id,
        provider_payment_charge_id="",
    )


async def _feed(dispatcher, bot, update_id, message):
    return await dispatcher.feed_update(
        bot,
        Update(update_id=update_id, message=message),
    )


def _dispatcher(factory, billing):
    router = Router()
    router.message.outer_middleware(
        TenantContextMiddleware(UsersRepository(factory))
    )
    router.pre_checkout_query.outer_middleware(
        TenantContextMiddleware(UsersRepository(factory))
    )
    register_billing_handlers(router, StarsBillingController(billing))
    dispatcher = Dispatcher()
    dispatcher.include_router(router)
    return dispatcher


def _pre_checkout(telegram_id, quote, query_id):
    return PreCheckoutQuery(
        id=query_id,
        from_user=TelegramUser(
            id=telegram_id,
            is_bot=False,
            first_name="Billing",
        ),
        currency=quote.currency,
        total_amount=quote.gross_amount,
        invoice_payload=quote.invoice_payload,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked_state", [UserState.SUSPENDED, UserState.DELETED])
async def test_routed_late_success_is_compensated_for_blocked_owner(
    billing_database, blocked_state
):
    user = User(
        id=uuid.uuid4(),
        telegram_id=8_100_001 if blocked_state == UserState.SUSPENDED else 8_100_002,
        state=UserState.READY,
    )
    async with billing_database() as session:
        async with session.begin():
            session.add(user)
    billing = BillingRepository(
        billing_database,
        subscription_price_stars=41,
        regular_price_stars=83,
    )
    quote = await billing.quote_renewal(
        user.id,
        PaymentProvider.STARS,
        expected_bot_id=900_001,
    )
    async with billing_database() as session:
        async with session.begin():
            row = await session.get(User, user.id)
            row.state = blocked_state

    telegram = RecordingSession()
    bot = Bot(token="900001:test-token", session=telegram)
    await _feed(
        _dispatcher(billing_database, billing),
        bot,
        1,
        _message(
            user.telegram_id,
            successful=_successful(quote, "blocked-late-charge"),
        ),
    )

    async with billing_database() as session:
        payment = await session.scalar(select(Payment))
        assert payment.status == PaymentState.REFUNDED
        assert payment.subscription_id is None
        assert await session.scalar(select(func.count(Subscription.id))) == 0
    assert sum(
        isinstance(method, RefundStarPayment) for method in telegram.methods
    ) == 1

    telegram.methods.clear()
    await _feed(
        _dispatcher(billing_database, billing),
        bot,
        2,
        _message(user.telegram_id, text_value="/paysupport"),
    )
    messages = [
        method.text
        for method in telegram.methods
        if isinstance(method, SendMessage)
    ]
    assert messages == ["Доступ к сервису ограничен."]
    await bot.session.close()


@pytest.mark.asyncio
async def test_routed_refund_update_reconciles_for_deleted_owner(
    billing_database,
):
    user = User(
        id=uuid.uuid4(),
        telegram_id=8_100_003,
        state=UserState.READY,
    )
    async with billing_database() as session:
        async with session.begin():
            session.add(user)
    billing = BillingRepository(
        billing_database,
        subscription_price_stars=41,
        regular_price_stars=83,
    )
    quote = await billing.quote_renewal(
        user.id,
        PaymentProvider.STARS,
        expected_bot_id=900_001,
    )
    successful = _successful(quote, "deleted-refund-update")
    controller = StarsBillingController(billing)

    class ActivationMessage:
        from_user = type("FromUser", (), {"id": user.telegram_id})()
        successful_payment = successful

    class ActivationBot:
        id = 900_001

    active = await controller.handle_successful_payment(
        ActivationMessage(), user.id, ActivationBot()
    )
    subscription = getattr(active, "subscription", active)
    await billing.begin_refund(
        user.id, PaymentProvider.STARS, "deleted-refund-update"
    )
    async with billing_database() as session:
        async with session.begin():
            row = await session.get(User, user.id)
            row.state = UserState.DELETED

    telegram = RecordingSession()
    bot = Bot(token="900001:test-token", session=telegram)
    refunded = RefundedPayment(
        currency="XTR",
        total_amount=quote.gross_amount,
        invoice_payload=quote.invoice_payload,
        telegram_payment_charge_id="deleted-refund-update",
        provider_payment_charge_id=None,
    )
    await _feed(
        _dispatcher(billing_database, billing),
        bot,
        3,
        _message(user.telegram_id, refunded=refunded),
    )

    async with billing_database() as session:
        payment = await session.scalar(select(Payment))
        period = await session.get(Subscription, subscription.id)
        assert payment.status == PaymentState.REFUNDED
        assert period.state == SubscriptionState.REFUNDED
    await bot.session.close()


@pytest.mark.asyncio
async def test_routed_success_replay_reports_refund_pending_not_active(
    billing_database,
):
    user = User(
        id=uuid.uuid4(),
        telegram_id=8_100_004,
        state=UserState.READY,
    )
    async with billing_database() as session:
        async with session.begin():
            session.add(user)
    billing = BillingRepository(
        billing_database,
        subscription_price_stars=41,
        regular_price_stars=83,
    )
    quote = await billing.quote_renewal(
        user.id,
        PaymentProvider.STARS,
        expected_bot_id=900_001,
    )
    successful = _successful(quote, "routed-refund-pending")
    controller = StarsBillingController(billing)

    class ActivationMessage:
        from_user = type("FromUser", (), {"id": user.telegram_id})()
        successful_payment = successful

    class ActivationBot:
        id = 900_001

    await controller.handle_successful_payment(
        ActivationMessage(), user.id, ActivationBot()
    )
    await billing.begin_refund(
        user.id,
        PaymentProvider.STARS,
        "routed-refund-pending",
    )

    telegram = RecordingSession()
    bot = Bot(token="900001:test-token", session=telegram)
    await _feed(
        _dispatcher(billing_database, billing),
        bot,
        4,
        _message(user.telegram_id, successful=successful),
    )

    messages = [
        method.text
        for method in telegram.methods
        if isinstance(method, SendMessage)
    ]
    assert len(messages) == 1
    assert "возврат ожидает подтверждения" in messages[0]
    assert "Подписка активна" not in messages[0]
    await bot.session.close()


@pytest.mark.asyncio
async def test_routed_double_precheckout_and_extra_charge_crash_replay(
    billing_database,
):
    user = User(
        id=uuid.uuid4(),
        telegram_id=8_100_005,
        state=UserState.READY,
    )
    async with billing_database() as session:
        async with session.begin():
            session.add(user)
    billing = BillingRepository(
        billing_database,
        subscription_price_stars=41,
        regular_price_stars=83,
    )
    quote = await billing.quote_renewal(
        user.id,
        PaymentProvider.STARS,
        expected_bot_id=900_001,
    )
    telegram = RecordingSession(refund_results=(False, True))
    bot = Bot(token="900001:test-token", session=telegram)
    dispatcher = _dispatcher(billing_database, billing)

    await dispatcher.feed_update(
        bot,
        Update(
            update_id=10,
            pre_checkout_query=_pre_checkout(
                user.telegram_id,
                quote,
                "routed-precheckout-first",
            ),
        ),
    )
    await dispatcher.feed_update(
        bot,
        Update(
            update_id=11,
            pre_checkout_query=_pre_checkout(
                user.telegram_id,
                quote,
                "routed-precheckout-second",
            ),
        ),
    )
    answers = [
        method
        for method in telegram.methods
        if isinstance(method, AnswerPreCheckoutQuery)
    ]
    assert [answer.ok for answer in answers] == [True, False]

    first = _successful(quote, "routed-double-first")
    extra = _successful(quote, "routed-double-extra")
    await _feed(
        dispatcher,
        bot,
        12,
        _message(user.telegram_id, successful=first),
    )
    await _feed(
        dispatcher,
        bot,
        13,
        _message(user.telegram_id, successful=extra),
    )
    post_failure_messages = [
        method.text
        for method in telegram.methods
        if isinstance(method, SendMessage)
    ]
    assert "возврат ожидает подтверждения" in post_failure_messages[-1]
    assert "не удалось подтвердить" not in post_failure_messages[-1]
    async with billing_database() as session:
        pending = await session.scalar(
            select(Payment).where(
                Payment.provider_charge_id == "routed-double-extra"
            )
        )
        assert pending.status == PaymentState.REFUND_PENDING
        assert pending.subscription_id is None

    await _feed(
        dispatcher,
        bot,
        14,
        _message(user.telegram_id, successful=extra),
    )

    async with billing_database() as session:
        payments = list(await session.scalars(select(Payment)))
        assert len(payments) == 2
        assert sum(row.subscription_id is not None for row in payments) == 1
        extra_row = next(
            row
            for row in payments
            if row.provider_charge_id == "routed-double-extra"
        )
        assert extra_row.status == PaymentState.REFUNDED
        assert await session.scalar(select(func.count(Subscription.id))) == 1
    assert sum(
        isinstance(method, RefundStarPayment) for method in telegram.methods
    ) == 2
    await bot.session.close()
