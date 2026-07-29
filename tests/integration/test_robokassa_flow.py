import os
import asyncio
import uuid

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.enums import PaymentProvider, PaymentState, UserState
from app.models import Base, Payment, Subscription, User
from app.repositories.billing import BillingRepository
from app.services.robokassa import RobokassaClient, RobokassaConfig
from app.web.billing_routes import AccountBillingService, create_billing_router
from fastapi import FastAPI


pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def secure_cookie_settings(monkeypatch):
    values = {
        "DATABASE_URL": "postgresql+asyncpg://u:p@db/app",
        "REDIS_URL": "redis://redis:6379/0",
        "TG_BOT_TOKEN": "1:secret",
        "PUBLIC_BASE_URL": "https://service.test",
        "SESSION_ENCRYPTION_KEYS": (
            "v1:YWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWE"
        ),
        "SESSION_ENCRYPTION_ACTIVE_VERSION": "v1",
        "HH_IDENTITY_HMAC_KEYS": (
            "v1:aWlpaWlpaWlpaWlpaWlpaWlpaWlpaWlpaWlpaWlpaWk"
        ),
        "HH_IDENTITY_HMAC_ACTIVE_VERSION": "v1",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    from app.config import get_settings

    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest_asyncio.fixture
async def billing_database():
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.fail("TEST_DATABASE_URL is required for Robokassa flow tests")
    engine = create_async_engine(url, pool_size=2, max_overflow=0)
    schema = "task11_%s" % uuid.uuid4().hex
    async with engine.begin() as connection:
        await connection.execute(text('CREATE SCHEMA "%s"' % schema))
        await connection.execute(text('SET search_path TO "%s"' % schema))
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    # Every pooled connection must use the isolated schema.
    from sqlalchemy import event

    @event.listens_for(engine.sync_engine, "checkout")
    def set_path(dbapi_connection, *_):
        dbapi_connection.await_(
            dbapi_connection.driver_connection.execute(
                'SET search_path TO "%s"' % schema
            )
        )
    try:
        yield factory
    finally:
        async with engine.begin() as connection:
            await connection.execute(text("SET search_path TO public"))
            await connection.execute(text('DROP SCHEMA "%s" CASCADE' % schema))
        await engine.dispose()


async def _setup(billing_database, *, test_mode=False):
    user = User(telegram_id=9001, state=UserState.READY, launch_eligible=True)
    async with billing_database() as session:
        async with session.begin():
            session.add(user)
    billing = BillingRepository(
        billing_database, subscription_price_stars=41, regular_price_stars=83
    )
    robokassa = RobokassaClient(
        RobokassaConfig(
            merchant_login="hh-service",
            password1="prod-one",
            password2="prod-two",
            test_password1="test-one",
            test_password2="test-two",
            test_mode=test_mode,
            payment_method="full_payment",
        )
    )
    service = AccountBillingService(
        billing_database,
        billing,
        robokassa,
        offer_url="https://legal.test/offer",
        refund_url="https://legal.test/refund",
        privacy_url="https://legal.test/privacy",
    )
    app = FastAPI()
    app.include_router(create_billing_router(service))
    return user, service, app


async def test_success_redirect_does_not_activate_subscription(billing_database):
    _, _, app = await _setup(billing_database)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://service.test"
    ) as client:
        response = await client.get(
            "/billing/robokassa/success?InvId=42&OutSum=290.00"
        )
    assert response.status_code == 200
    async with billing_database() as session:
        assert await session.scalar(select(func.count(Subscription.id))) == 0


async def test_single_use_account_token_and_duplicate_result_are_idempotent(
    billing_database,
):
    user, service, app = await _setup(billing_database)
    token = await service.issue_account_token(user.id)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://service.test"
    ) as client:
        exchanged = await client.get("/account/exchange", params={"token": token})
        assert exchanged.status_code == 303
        assert "__Host-account=" in exchanged.headers["set-cookie"]
        replay = await client.get("/account/exchange", params={"token": token})
        assert replay.status_code == 410
        account = await client.get("/account")
        assert account.status_code == 200
        csrf = account.text.split('name="csrf_token" value="', 1)[1].split('"', 1)[0]
        checkout = await client.post(
            "/account/robokassa/checkout", data={"csrf_token": csrf}
        )
        assert checkout.status_code == 303
        order = await service.latest_order(user.id)
        form = service.robokassa.sign_result_fixture(
            out_sum="290.00", inv_id=order.inv_id, order_id=order.public_id
        )
        first, second = await asyncio.gather(
            client.post("/billing/robokassa/result", data=form),
            client.post("/billing/robokassa/result", data=form),
        )
        assert first.text == second.text == "OK%d" % order.inv_id

    async with billing_database() as session:
        assert await session.scalar(select(func.count(Subscription.id))) == 1
        payment = await session.scalar(
            select(Payment).where(Payment.provider == PaymentProvider.ROBOKASSA)
        )
        assert payment.status == PaymentState.PAID
        assert payment.order_id == order.public_id


async def test_checkout_requires_single_use_session_bound_csrf(billing_database):
    user, service, app = await _setup(billing_database)
    token1 = await service.issue_account_token(user.id)
    token2 = await service.issue_account_token(user.id)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://service.test"
    ) as first, AsyncClient(
        transport=ASGITransport(app=app), base_url="https://service.test"
    ) as second:
        await first.get("/account/exchange", params={"token": token1})
        await second.get("/account/exchange", params={"token": token2})
        page = await first.get("/account")
        csrf = page.text.split('name="csrf_token" value="', 1)[1].split('"', 1)[0]
        assert (
            await first.post("/account/robokassa/checkout", data={})
        ).status_code == 403
        assert (
            await second.post(
                "/account/robokassa/checkout", data={"csrf_token": csrf}
            )
        ).status_code == 403
        assert (
            await first.post(
                "/account/robokassa/checkout", data={"csrf_token": csrf}
            )
        ).status_code == 303
        assert (
            await first.post(
                "/account/robokassa/checkout", data={"csrf_token": csrf}
            )
        ).status_code == 403


async def test_verified_charge_after_owner_suspension_is_durable_refund_pending(
    billing_database,
):
    user, service, app = await _setup(billing_database)
    token = await service.issue_account_token(user.id)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://service.test"
    ) as client:
        await client.get("/account/exchange", params={"token": token})
        page = await client.get("/account")
        csrf = page.text.split('name="csrf_token" value="', 1)[1].split('"', 1)[0]
        await client.post(
            "/account/robokassa/checkout", data={"csrf_token": csrf}
        )
        order = await service.latest_order(user.id)
        async with billing_database() as session:
            async with session.begin():
                owner = await session.get(User, user.id)
                owner.state = UserState.SUSPENDED
        form = service.robokassa.sign_result_fixture(
            out_sum="290.000000", inv_id=order.inv_id, order_id=order.public_id
        )
        first = await client.post("/billing/robokassa/result", data=form)
        replay = await client.post("/billing/robokassa/result", data=form)
        assert first.text == replay.text == "OK%d" % order.inv_id
    async with billing_database() as session:
        payment = await session.scalar(
            select(Payment).where(Payment.provider == PaymentProvider.ROBOKASSA)
        )
        assert payment.status == PaymentState.REFUND_PENDING
        assert payment.subscription_id is None
        assert await session.scalar(select(func.count(Subscription.id))) == 0


async def test_test_mode_callback_never_grants_production_entitlement(
    billing_database,
):
    user, service, app = await _setup(billing_database, test_mode=True)
    token = await service.issue_account_token(user.id)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://service.test"
    ) as client:
        await client.get("/account/exchange", params={"token": token})
        page = await client.get("/account")
        csrf = page.text.split('name="csrf_token" value="', 1)[1].split('"', 1)[0]
        await client.post(
            "/account/robokassa/checkout", data={"csrf_token": csrf}
        )
        order = await service.latest_order(user.id)
        form = service.robokassa.sign_result_fixture(
            out_sum="290.00", inv_id=order.inv_id, order_id=order.public_id
        )
        assert (
            await client.post("/billing/robokassa/result", data=form)
        ).text == "OK%d" % order.inv_id
    async with billing_database() as session:
        payment = await session.scalar(
            select(Payment).where(Payment.provider == PaymentProvider.ROBOKASSA)
        )
        assert payment.status == PaymentState.REFUND_PENDING
        assert payment.subscription_id is None
