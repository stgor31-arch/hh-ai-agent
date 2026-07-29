"""Standalone account authentication and Robokassa billing endpoints."""

import json
import secrets
import time
import uuid
from datetime import timedelta
from urllib.parse import parse_qsl

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from sqlalchemy import func, select

from app.enums import PaymentProvider
from app.models import (
    AccountCheckoutToken,
    AccountLoginToken,
    RobokassaOrder,
    Subscription,
)
from app.repositories.billing import LAUNCH_REFERENCE_RUB
from app.security import decrypt_bytes, encrypt_bytes, hash_token
from app.services.advisory_locks import hold_user_external_boundary
from app.services.robokassa import ITEM_NAME, InvalidRobokassaSignature


ACCOUNT_COOKIE = "__Host-account"
ACCOUNT_TOKEN_TTL = timedelta(minutes=10)
ACCOUNT_COOKIE_TTL = 30 * 60
COOKIE_PURPOSE = "standalone-account-cookie-v1"


def _headers(response):
    response.headers.update(
        {
            "Cache-Control": "no-store",
            "Pragma": "no-cache",
            "Referrer-Policy": "no-referrer",
            "X-Frame-Options": "DENY",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": (
                "default-src 'none'; style-src 'self'; img-src 'none'; "
                "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
            ),
        }
    )
    return response


def _cookie(user_id, session_id):
    payload = json.dumps(
        {
            "expires_at": int(time.time()) + ACCOUNT_COOKIE_TTL,
            "session_id": session_id,
        },
        separators=(",", ":"),
    ).encode()
    return "%s.%s" % (
        user_id,
        encrypt_bytes(user_id, payload, purpose=COOKIE_PURPOSE),
    )


def _user_from_cookie(value):
    try:
        user_text, encrypted = value.split(".", 1)
        user_id = uuid.UUID(user_text)
        payload = json.loads(
            decrypt_bytes(user_id, encrypted, purpose=COOKIE_PURPOSE)
        )
        if payload["expires_at"] < int(time.time()):
            raise ValueError
        if not isinstance(payload["session_id"], str):
            raise ValueError
        return user_id, payload["session_id"]
    except Exception as exc:
        raise HTTPException(401, "account session unavailable") from exc


class AccountBillingService:
    def __init__(
        self,
        session_factory,
        billing,
        robokassa,
        *,
        offer_url,
        refund_url,
        privacy_url,
    ):
        self.session_factory = session_factory
        self.billing = billing
        self.robokassa = robokassa
        self.legal_urls = (offer_url, refund_url, privacy_url)

    async def issue_account_token(self, user_id):
        user_id = uuid.UUID(str(user_id))
        raw = secrets.token_urlsafe(32)
        async with self.session_factory() as session:
            async with session.begin():
                now = await session.scalar(select(func.clock_timestamp()))
                session.add(
                    AccountLoginToken(
                        user_id=user_id,
                        token_hash=hash_token(raw),
                        expires_at=now + ACCOUNT_TOKEN_TTL,
                    )
                )
        return raw

    async def consume_account_token(self, raw):
        if not isinstance(raw, str) or not (20 <= len(raw) <= 512):
            raise HTTPException(410, "account link unavailable")
        async with self.session_factory() as session:
            async with session.begin():
                now = await session.scalar(select(func.clock_timestamp()))
                token = await session.scalar(
                    select(AccountLoginToken)
                    .where(AccountLoginToken.token_hash == hash_token(raw))
                    .with_for_update()
                )
                if (
                    token is None
                    or token.consumed_at is not None
                    or token.expires_at <= now
                ):
                    raise HTTPException(410, "account link unavailable")
                token.consumed_at = now
                return token.user_id

    async def create_robokassa_order(self, user_id):
        async with hold_user_external_boundary(
            self.session_factory, user_id
        ) as connection:
            quote = await self.billing.quote_renewal(
                user_id, PaymentProvider.ROBOKASSA, connection=connection
            )
            if quote.currency != "RUB" or quote.gross_amount != LAUNCH_REFERENCE_RUB * 100:
                raise HTTPException(409, "launch checkout unavailable")
            async with self.session_factory(bind=connection) as session:
                async with session.begin():
                    order = RobokassaOrder(
                        public_id=secrets.token_urlsafe(24),
                        user_id=quote.user_id,
                        quote_id=quote.id,
                        currency=quote.currency,
                        gross_amount=quote.gross_amount,
                    )
                    session.add(order)
                    await session.flush()
            receipt = {
                "sno": "npat",
                "items": [
                    {
                        "name": ITEM_NAME,
                        "quantity": 1,
                        "sum": 290.00,
                        "payment_method": self.robokassa.config.payment_method,
                        "payment_object": "service",
                        "tax": "none",
                    }
                ],
            }
            parameters = self.robokassa.build_checkout(
                inv_id=order.inv_id,
                order_id=order.public_id,
                description=ITEM_NAME,
                receipt=receipt,
            )
            return order, self.robokassa.checkout_link(parameters)

    async def issue_checkout_token(self, user_id, session_id):
        raw = secrets.token_urlsafe(32)
        async with self.session_factory() as session:
            async with session.begin():
                now = await session.scalar(select(func.clock_timestamp()))
                session.add(
                    AccountCheckoutToken(
                        user_id=user_id,
                        token_hash=hash_token(raw),
                        session_hash=hash_token(session_id),
                        expires_at=now + ACCOUNT_TOKEN_TTL,
                    )
                )
        return raw

    async def consume_checkout_token(self, user_id, session_id, raw):
        if not isinstance(raw, str) or not (20 <= len(raw) <= 512):
            raise HTTPException(403, "checkout rejected")
        async with self.session_factory() as session:
            async with session.begin():
                now = await session.scalar(select(func.clock_timestamp()))
                token = await session.scalar(
                    select(AccountCheckoutToken)
                    .where(AccountCheckoutToken.token_hash == hash_token(raw))
                    .with_for_update()
                )
                if (
                    token is None
                    or token.user_id != user_id
                    or token.session_hash != hash_token(session_id)
                    or token.consumed_at is not None
                    or token.expires_at <= now
                ):
                    raise HTTPException(403, "checkout rejected")
                token.consumed_at = now

    async def latest_order(self, user_id):
        async with self.session_factory() as session:
            return await session.scalar(
                select(RobokassaOrder)
                .where(RobokassaOrder.user_id == user_id)
                .order_by(RobokassaOrder.inv_id.desc())
            )

    async def apply_result(self, form):
        verified = self.robokassa.verify_result_notification(form)
        async with self.session_factory() as session:
            order = await session.scalar(
                select(RobokassaOrder).where(
                    RobokassaOrder.inv_id == verified.inv_id,
                    RobokassaOrder.public_id == verified.order_id,
                )
            )
        if order is None:
            raise InvalidRobokassaSignature("unknown result notification")
        async with hold_user_external_boundary(
            self.session_factory, order.user_id
        ) as connection:
            await self.billing.apply_robokassa_payment(
                user_id=order.user_id,
                inv_id=verified.inv_id,
                order_id=verified.order_id,
                gross_amount=int(verified.amount * 100),
                receipt_reference=verified.receipt_reference,
                test_mode=verified.test_mode,
                connection=connection,
            )
        return verified


def create_billing_router(service):
    router = APIRouter()

    @router.get("/account/exchange")
    async def exchange(token: str):
        user_id = await service.consume_account_token(token)
        session_id = secrets.token_urlsafe(32)
        response = RedirectResponse("/account", status_code=303)
        response.set_cookie(
            ACCOUNT_COOKIE,
            _cookie(user_id, session_id),
            max_age=ACCOUNT_COOKIE_TTL,
            secure=True,
            httponly=True,
            samesite="lax",
            path="/",
        )
        return _headers(response)

    @router.get("/account")
    async def account(request: Request):
        user_id, session_id = _user_from_cookie(
            request.cookies.get(ACCOUNT_COOKIE, "")
        )
        csrf_token = await service.issue_checkout_token(user_id, session_id)
        async with service.session_factory() as session:
            end = await session.scalar(
                select(func.max(Subscription.ends_at)).where(
                    Subscription.user_id == user_id
                )
            )
        offer, refund, privacy = service.legal_urls
        html = (
            "<!doctype html><title>Подписка</title><h1>Подписка</h1>"
            "<p>Активна до: %s</p>"
            "<form method=post action=/account/robokassa/checkout>"
            '<input type="hidden" name="csrf_token" value="%s">'
            "<button>Оплатить 290 ₽ через Робокассу</button></form>"
            "<p>Оплата Stars доступна в Telegram.</p>"
            '<a href="%s">Оферта</a> <a href="%s">Возврат</a> '
            '<a href="%s">Конфиденциальность</a>'
        ) % (end or "не активна", csrf_token, offer, refund, privacy)
        return _headers(HTMLResponse(html))

    @router.post("/account/robokassa/checkout")
    async def checkout(request: Request):
        user_id, session_id = _user_from_cookie(
            request.cookies.get(ACCOUNT_COOKIE, "")
        )
        body = await request.body()
        if len(body) > 2048:
            raise HTTPException(403, "checkout rejected")
        try:
            form = dict(
                parse_qsl(
                    body.decode("ascii"),
                    keep_blank_values=True,
                    strict_parsing=True,
                    max_num_fields=4,
                )
            )
        except (UnicodeDecodeError, ValueError):
            raise HTTPException(403, "checkout rejected")
        if set(form) != {"csrf_token"}:
            raise HTTPException(403, "checkout rejected")
        await service.consume_checkout_token(
            user_id, session_id, form["csrf_token"]
        )
        _, url = await service.create_robokassa_order(user_id)
        return _headers(RedirectResponse(url, status_code=303))

    @router.post("/billing/robokassa/result")
    async def result(request: Request):
        try:
            body = await request.body()
            if len(body) > 8192:
                raise ValueError
            form = dict(
                parse_qsl(
                    body.decode("ascii"),
                    keep_blank_values=True,
                    strict_parsing=True,
                    max_num_fields=32,
                )
            )
            verified = await service.apply_result(form)
        except (InvalidRobokassaSignature, ValueError):
            raise HTTPException(400, "invalid payment notification")
        return _headers(PlainTextResponse("OK%d" % verified.inv_id))

    @router.get("/billing/robokassa/success")
    async def success():
        return _headers(HTMLResponse("<h1>Платёж обрабатывается</h1>"))

    @router.get("/billing/robokassa/fail")
    async def failure():
        return _headers(HTMLResponse("<h1>Платёж не завершён</h1>"))

    return router
