"""Native Telegram Stars invoices and verified payment boundaries."""

import asyncio
from html import escape

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import LabeledPrice, Message, PreCheckoutQuery

from app.enums import PaymentProvider, PaymentState
from app.repositories.billing import (
    BillingError,
    BillingRepository,
    CompensatingRefundPending,
    PaymentEvent,
    PaymentOutcome,
)


def _is_already_refunded_error(error: TelegramAPIError) -> bool:
    if not isinstance(error, TelegramBadRequest):
        return False
    message = getattr(error, "message", "")
    return message.rsplit(":", 1)[-1].strip().upper() == (
        "CHARGE_ALREADY_REFUNDED"
    )


def render_payment_support() -> str:
    return (
        "/paysupport — помощь с оплатой через Telegram Stars и возвратом.\n"
        "Пришлите дату платежа и описание проблемы. Не отправляйте секретные "
        "данные или идентификаторы платежа в общий чат."
    )


def render_stars_offer(*, launch_stars, regular_stars, promotional):
    """Render HTML promo copy separately from Telegram's plain invoice text."""

    if promotional:
        return (
            "<s>%s ⭐</s> <b>%s ⭐ сейчас</b>"
            % (regular_stars, launch_stars),
            "Обычная цена %s ⭐. Сейчас %s ⭐."
            % (regular_stars, launch_stars),
        )
    return "<b>%s ⭐</b>" % regular_stars, "Цена %s ⭐." % regular_stars


class StarsBillingController:
    """Keep invoice, pre-checkout, success, and refund boundaries explicit."""

    def __init__(
        self,
        billing: BillingRepository,
        *,
        pre_checkout_timeout_seconds=8.0,
        account_service=None,
        public_base_url=None,
    ):
        if (
            isinstance(pre_checkout_timeout_seconds, bool)
            or not isinstance(pre_checkout_timeout_seconds, (int, float))
            or pre_checkout_timeout_seconds <= 0
            or pre_checkout_timeout_seconds >= 9
        ):
            raise ValueError(
                "pre_checkout_timeout_seconds must be positive and below 9"
            )
        self._billing = billing
        self._pre_checkout_timeout_seconds = pre_checkout_timeout_seconds
        self._account_service = account_service
        self._public_base_url = public_base_url

    async def send_invoice(self, message, user_id, bot):
        telegram_id = getattr(getattr(message, "from_user", None), "id", None)
        if telegram_id is None:
            raise ValueError("Telegram invoice recipient is unavailable")
        quote = await self._billing.quote_renewal(
            user_id,
            PaymentProvider.TELEGRAM_STARS,
            expected_bot_id=bot.id,
        )
        offer_html, invoice_offer = render_stars_offer(
            launch_stars=quote.subscription_price_stars,
            regular_stars=quote.regular_price_stars,
            promotional=quote.promotional_price,
        )
        offer_message = "Подписка на 30 дней: %s" % offer_html
        if self._account_service is not None:
            token = await self._account_service.issue_account_token(user_id)
            robokassa_url = "%s/account/exchange?token=%s" % (
                self._public_base_url.rstrip("/"),
                token,
            )
            offer_message += (
                "\n\nТакже можно оплатить 290 ₽ через Робокассу:\n%s"
                % escape(robokassa_url, quote=True)
            )
        await message.answer(offer_message, parse_mode="HTML")
        description = (
            "Подписка на 30 дней с момента активации или окончания "
            "текущего оплаченного периода. %s К оплате: %s XTR."
            % (
                invoice_offer,
                quote.gross_amount,
            )
        )
        await bot.send_invoice(
            chat_id=telegram_id,
            title="Подписка на 30 дней",
            description=description,
            payload=quote.invoice_payload,
            start_parameter="subscription-renewal",
            currency="XTR",
            prices=[
                LabeledPrice(
                    label="Подписка на 30 дней",
                    amount=quote.gross_amount,
                )
            ],
        )
        return quote

    async def handle_pre_checkout(self, query, user_id, bot) -> bool:
        telegram_id = getattr(getattr(query, "from_user", None), "id", None)
        try:
            await asyncio.wait_for(
                self._billing.validate_pre_checkout(
                    user_id,
                    invoice_payload=query.invoice_payload,
                    currency=query.currency,
                    gross_amount=query.total_amount,
                    telegram_user_id=telegram_id,
                    bot_id=bot.id,
                    pre_checkout_query_id=query.id,
                ),
                timeout=self._pre_checkout_timeout_seconds,
            )
        except Exception:
            await query.answer(
                ok=False,
                error_message=(
                    "Счёт устарел или не совпадает с предложением. "
                    "Создайте новый счёт."
                ),
                request_timeout=1,
            )
            return False
        await query.answer(ok=True, request_timeout=1)
        return True

    async def handle_successful_payment(self, message, user_id, bot):
        successful = getattr(message, "successful_payment", None)
        telegram_id = getattr(getattr(message, "from_user", None), "id", None)
        if successful is None or telegram_id is None:
            raise ValueError("verified Telegram successful_payment is required")
        event = PaymentEvent(
            user_id=user_id,
            provider=PaymentProvider.TELEGRAM_STARS,
            charge_id=successful.telegram_payment_charge_id,
            provider_payment_charge_id=successful.provider_payment_charge_id,
            invoice_payload=successful.invoice_payload,
            currency=successful.currency,
            gross_amount=successful.total_amount,
            telegram_user_id=telegram_id,
            bot_id=bot.id,
        )
        async with self._billing.hold_refund_boundary(
            user_id
        ) as connection:
            outcome = await self._billing.apply_payment(
                event, connection=connection
            )
            if (
                outcome.compensated
                and outcome.status == PaymentState.REFUND_PENDING
            ):
                try:
                    refunded = await bot.refund_star_payment(
                        user_id=telegram_id,
                        telegram_payment_charge_id=event.charge_id,
                    )
                except TelegramAPIError as error:
                    if not _is_already_refunded_error(error):
                        raise CompensatingRefundPending(
                            "Telegram Stars compensating refund remains pending"
                        ) from error
                    refunded = True
                if refunded is not True:
                    raise CompensatingRefundPending(
                        "Telegram did not confirm the compensating Stars refund"
                    )
                payment = (
                    await self._billing.confirm_compensated_stars_refund(
                        event, connection=connection
                    )
                )
                return PaymentOutcome(
                    status=payment.status,
                    subscription=None,
                    compensated=True,
                )
            return outcome

    async def handle_refunded_payment(self, message, user_id, bot):
        refunded = getattr(message, "refunded_payment", None)
        telegram_id = getattr(getattr(message, "from_user", None), "id", None)
        if refunded is None or telegram_id is None:
            raise ValueError("verified Telegram refunded_payment is required")
        event = PaymentEvent(
            user_id=user_id,
            provider=PaymentProvider.TELEGRAM_STARS,
            charge_id=refunded.telegram_payment_charge_id,
            provider_payment_charge_id=refunded.provider_payment_charge_id,
            invoice_payload=refunded.invoice_payload,
            currency=refunded.currency,
            gross_amount=refunded.total_amount,
            telegram_user_id=telegram_id,
            bot_id=bot.id,
        )
        async with self._billing.hold_refund_boundary(
            user_id
        ) as connection:
            payment = await self._billing.validate_refunded_stars_payment(
                event, connection=connection
            )
            if payment.subscription_id is None:
                return await self._billing.confirm_compensated_stars_refund(
                    event, connection=connection
                )
            return await self._billing.apply_refund(
                PaymentProvider.TELEGRAM_STARS,
                event.charge_id,
                connection=connection,
            )

    async def refund_stars_payment(self, user_id, charge_id, bot):
        async with self._billing.hold_refund_boundary(
            user_id
        ) as connection:
            target = await self._billing.begin_refund(
                user_id,
                PaymentProvider.TELEGRAM_STARS,
                charge_id,
                connection=connection,
            )
            if target.status != PaymentState.REFUNDED:
                try:
                    refunded = await bot.refund_star_payment(
                        user_id=target.telegram_user_id,
                        telegram_payment_charge_id=target.charge_id,
                    )
                except TelegramAPIError as error:
                    if not _is_already_refunded_error(error):
                        raise CompensatingRefundPending(
                            "Telegram Stars refund remains pending"
                        ) from error
                    refunded = True
                if refunded is not True:
                    raise CompensatingRefundPending(
                        "Telegram did not confirm the Stars refund"
                    )
            return await self._billing.apply_refund(
                PaymentProvider.TELEGRAM_STARS,
                target.charge_id,
                connection=connection,
            )


def register_billing_handlers(
    router: Router, controller: StarsBillingController
) -> None:
    @router.message(Command("subscription"))
    async def subscription(message: Message, user_id, bot) -> None:
        await controller.send_invoice(message, user_id, bot)

    @router.pre_checkout_query()
    async def pre_checkout(
        query: PreCheckoutQuery, user_id, bot
    ) -> None:
        await controller.handle_pre_checkout(query, user_id, bot)

    @router.message(F.successful_payment)
    async def successful_payment(message: Message, user_id, bot) -> None:
        try:
            outcome = await controller.handle_successful_payment(
                message, user_id, bot
            )
        except CompensatingRefundPending:
            await message.answer(
                "Платёж получен, возврат ожидает подтверждения. "
                "Используйте /paysupport."
            )
            return
        except BillingError:
            await message.answer(
                "Платёж не удалось подтвердить. Используйте /paysupport."
            )
            return
        if (
            outcome.status == PaymentState.PAID
            and outcome.subscription is not None
        ):
            await message.answer(
                "Оплата подтверждена. Подписка активна до %s UTC."
                % escape(
                    outcome.subscription.ends_at.strftime(
                        "%d.%m.%Y %H:%M"
                    ),
                    quote=True,
                )
            )
        elif outcome.status == PaymentState.REFUND_PENDING:
            await message.answer(
                "Платёж получен, возврат ожидает подтверждения. "
                "Используйте /paysupport."
            )
        else:
            await message.answer(
                "Платёж возвращён и не активирует подписку. "
                "Используйте /paysupport при вопросах."
            )

    @router.message(F.refunded_payment)
    async def refunded_payment(message: Message, user_id, bot) -> None:
        try:
            await controller.handle_refunded_payment(message, user_id, bot)
        except BillingError:
            await message.answer(
                "Возврат ожидает сверки. Используйте /paysupport."
            )

    @router.message(Command("paysupport"))
    async def payment_support(message: Message) -> None:
        await message.answer(render_payment_support())
