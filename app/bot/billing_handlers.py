"""Native Telegram Stars invoices and verified payment boundaries."""

import asyncio
from html import escape

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import LabeledPrice, Message, PreCheckoutQuery

from app.enums import PaymentProvider, PaymentState
from app.repositories.billing import (
    BillingError,
    BillingRepository,
    ChargedWithoutEntitlement,
    PaymentEvent,
    PromotionUnavailable,
)


def render_payment_support() -> str:
    return (
        "/paysupport — помощь с оплатой через Telegram Stars и возвратом.\n"
        "Пришлите дату платежа и описание проблемы. Не отправляйте секретные "
        "данные или идентификаторы платежа в общий чат."
    )


class StarsBillingController:
    """Keep invoice, pre-checkout, success, and refund boundaries explicit."""

    def __init__(
        self,
        billing: BillingRepository,
        *,
        pre_checkout_timeout_seconds=8.0,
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

    async def send_invoice(self, message, user_id, bot):
        telegram_id = getattr(getattr(message, "from_user", None), "id", None)
        if telegram_id is None:
            raise ValueError("Telegram invoice recipient is unavailable")
        quote = await self._billing.quote_renewal(
            user_id,
            PaymentProvider.TELEGRAM_STARS,
            expected_bot_id=bot.id,
        )
        reference_price = (
            "Запуск: ~~700 ₽~~ 290 ₽ (справочно)."
            if quote.promotional_price
            else "Обычная цена: 700 ₽ (справочно)."
        )
        description = (
            "Подписка на 30 дней. %s "
            "К оплате: %s XTR. Период: %s — %s UTC."
            % (
                reference_price,
                quote.gross_amount,
                quote.starts_at.strftime("%d.%m.%Y"),
                quote.ends_at.strftime("%d.%m.%Y"),
            )
        )
        await bot.send_invoice(
            chat_id=telegram_id,
            title="Подписка на 30 дней",
            description=description,
            payload=quote.invoice_payload,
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
        try:
            return await self._billing.apply_payment(event)
        except (PromotionUnavailable, ChargedWithoutEntitlement):
            async with self._billing.hold_refund_boundary(user_id):
                intent = await self._billing.begin_compensated_stars_refund(
                    event
                )
                if intent.status != PaymentState.REFUNDED:
                    refunded = await bot.refund_star_payment(
                        user_id=telegram_id,
                        telegram_payment_charge_id=event.charge_id,
                    )
                    if refunded is not True:
                        raise BillingError(
                            "Telegram did not confirm the compensating Stars refund"
                        )
                    await self._billing.confirm_compensated_stars_refund(event)
            raise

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
        async with self._billing.hold_refund_boundary(user_id):
            payment = await self._billing.validate_refunded_stars_payment(
                event
            )
            if payment.subscription_id is None:
                return await self._billing.confirm_compensated_stars_refund(
                    event
                )
            return await self._billing.apply_refund(
                PaymentProvider.TELEGRAM_STARS, event.charge_id
            )

    async def refund_stars_payment(self, user_id, charge_id, bot):
        async with self._billing.hold_refund_boundary(user_id):
            target = await self._billing.begin_refund(
                user_id, PaymentProvider.TELEGRAM_STARS, charge_id
            )
            if target.status != PaymentState.REFUNDED:
                refunded = await bot.refund_star_payment(
                    user_id=target.telegram_user_id,
                    telegram_payment_charge_id=target.charge_id,
                )
                if refunded is not True:
                    raise BillingError(
                        "Telegram did not confirm the Stars refund"
                    )
            return await self._billing.apply_refund(
                PaymentProvider.TELEGRAM_STARS, target.charge_id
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
            subscription_row = await controller.handle_successful_payment(
                message, user_id, bot
            )
        except BillingError:
            await message.answer(
                "Платёж не удалось подтвердить. Используйте /paysupport."
            )
            return
        await message.answer(
            "Оплата подтверждена. Подписка активна до %s UTC."
            % escape(
                subscription_row.ends_at.strftime("%d.%m.%Y %H:%M"),
                quote=True,
            )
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
