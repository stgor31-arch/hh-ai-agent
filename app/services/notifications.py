"""Durable vacancy-card delivery with typed Telegram HTML and retry state."""

import html
import json
import re
import uuid
from dataclasses import dataclass
from datetime import timedelta

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from app.enums import NotificationState, VacancyState
from app.models import Notification, User, Vacancy
from app.repositories.vacancies import VACANCY_EXTRACTED_PURPOSE
from app.security import decrypt_bytes, encrypt_bytes
from app.services.resumes import internal_user_id
from app.workers.ai_jobs import (
    TelegramHTMLLetter,
    VACANCY_EVALUATION_PURPOSE,
    VACANCY_LETTER_PURPOSE,
    render_letter_for_telegram_html,
)


NOTIFICATION_PAYLOAD_PURPOSE = "notification-payload-v1"
TELEGRAM_MESSAGE_LIMIT = 4096
_SAFE_ENTITY = re.compile(r"&(amp|lt|gt|quot|#x27);")


@dataclass(frozen=True)
class VacancyCard:
    """A vacancy card whose model-adjacent letter crossed the typed safe edge."""

    text_html: str
    letter: TelegramHTMLLetter
    vacancy_id: uuid.UUID

    def __post_init__(self):
        if not isinstance(self.letter, TelegramHTMLLetter):
            raise TypeError("letter must be TelegramHTMLLetter")
        if not isinstance(self.text_html, str) or not self.text_html:
            raise ValueError("text_html must be non-empty")
        if not isinstance(self.vacancy_id, uuid.UUID):
            raise TypeError("vacancy_id must be an internal UUID")
        unsafe = _SAFE_ENTITY.sub("", self.letter.html)
        if any(character in unsafe for character in "<>&"):
            raise ValueError("TelegramHTMLLetter contains unsafe HTML")
        if len(self.combined_html) > TELEGRAM_MESSAGE_LIMIT:
            raise ValueError("vacancy card exceeds Telegram's message limit")

    @property
    def combined_html(self):
        return self.text_html + "\n\n<b>Сопроводительное письмо</b>\n" + self.letter.html


class AiogramTelegramSender:
    """Production Telegram edge with only opaque vacancy identifiers in buttons."""

    def __init__(self, bot):
        self._bot = bot

    async def send_vacancy_card(self, telegram_id, card):
        if not isinstance(card, VacancyCard):
            raise TypeError("card must be VacancyCard")
        vacancy_id = str(card.vacancy_id)
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="✅ Отправить отклик",
                        callback_data="vacancy:approve:" + vacancy_id,
                    ),
                    InlineKeyboardButton(
                        text="❌ Пропустить",
                        callback_data="vacancy:reject:" + vacancy_id,
                    ),
                ]
            ]
        )
        return await self._bot.send_message(
            chat_id=telegram_id,
            text=card.combined_html,
            parse_mode="HTML",
            reply_markup=keyboard,
            disable_web_page_preview=True,
        )

    async def send_notification(self, telegram_id, text_html):
        if not isinstance(text_html, str) or not text_html:
            raise ValueError("notification text must be non-empty")
        return await self._bot.send_message(
            chat_id=telegram_id,
            text=text_html,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )


class NotificationService:
    """Persist retry ownership; call Telegram only outside database transactions."""

    def __init__(self, session_factory, entitlements, telegram_sender):
        self._session_factory = session_factory
        self._entitlements = entitlements
        self._telegram = telegram_sender

    async def queue_vacancy_card(self, user_id, vacancy_id):
        user_id = internal_user_id(user_id)
        vacancy_id = self._vacancy_id(vacancy_id)
        payload = encrypt_bytes(
            user_id,
            json.dumps(
                {"kind": "vacancy_card", "vacancy_id": str(vacancy_id)},
                separators=(",", ":"),
                sort_keys=True,
            ).encode("utf-8"),
            purpose=NOTIFICATION_PAYLOAD_PURPOSE,
        )
        async with self._session_factory() as session:
            async with session.begin():
                owner = await session.scalar(
                    select(Vacancy.id).where(
                        Vacancy.id == vacancy_id,
                        Vacancy.user_id == user_id,
                        Vacancy.state == VacancyState.PREPARED,
                        Vacancy.letter_text_encrypted.is_not(None),
                    )
                )
                if owner is None:
                    raise LookupError("prepared vacancy is unavailable")
                notification_id = await session.scalar(
                    insert(Notification)
                    .values(
                        id=uuid.uuid4(),
                        user_id=user_id,
                        vacancy_id=vacancy_id,
                        kind="vacancy_card",
                        deduplication_key="vacancy-card:%s" % vacancy_id,
                        payload_encrypted=payload,
                        status=NotificationState.PENDING,
                    )
                    .on_conflict_do_nothing(
                        index_elements=(Notification.deduplication_key,)
                    )
                    .returning(Notification.id)
                )
                if notification_id is None:
                    notification_id = await session.scalar(
                        select(Notification.id).where(
                            Notification.user_id == user_id,
                            Notification.vacancy_id == vacancy_id,
                            Notification.kind == "vacancy_card",
                        )
                    )
                return notification_id

    async def deliver_vacancy_card(self, user_id, vacancy_id):
        user_id = internal_user_id(user_id)
        vacancy_id = self._vacancy_id(vacancy_id)
        claimed = False
        async with self._session_factory() as session:
            async with session.begin():
                notification = await session.scalar(
                    select(Notification)
                    .where(
                        Notification.user_id == user_id,
                        Notification.vacancy_id == vacancy_id,
                        Notification.kind == "vacancy_card",
                    )
                    .with_for_update()
                )
                if notification is None:
                    raise LookupError("vacancy-card notification is unavailable")
                if notification.status == NotificationState.SENT:
                    return False
                now = await session.scalar(select(func.clock_timestamp()))
                if notification.status == NotificationState.DEAD:
                    return False
                if (
                    notification.status == NotificationState.SENDING
                    and (
                        notification.next_attempt_at is None
                        or notification.next_attempt_at > now
                    )
                ):
                    return False
                notification.status = NotificationState.SENDING
                notification.attempt_count += 1
                notification.last_error_code = None
                notification.next_attempt_at = now + timedelta(seconds=60)
                evidence_message_id = notification.telegram_message_id
                claimed = True
        if not claimed:
            return False
        if evidence_message_id is not None:
            return await self._reconcile_delivery_evidence(
                user_id, vacancy_id, evidence_message_id
            )

        reserved = False
        evidence_stored = False
        try:
            reserved = await self._entitlements.reserve_trial_card(
                user_id, vacancy_id
            )
            if reserved is False:
                return False
            telegram_id, card = await self._load_card(user_id, vacancy_id)
            delivery = await self._telegram.send_vacancy_card(telegram_id, card)
            message_id = self._positive_message_id(delivery, telegram_id)
            await self._store_delivery_evidence(
                user_id, vacancy_id, message_id
            )
            evidence_stored = True
            await self._entitlements.record_card_delivery(
                user_id, vacancy_id, message_id
            )
        except Exception:
            if reserved and not evidence_stored:
                await self._entitlements.release_failed_delivery(
                    user_id, vacancy_id
                )
            await self._mark_retry(user_id, vacancy_id, "vacancy_card")
            return False

        await self._mark_sent(
            user_id, vacancy_id, message_id, "vacancy_card"
        )
        return True

    async def deliver_notification(self, user_id, notification_id):
        """Route a durable notification by its owner-bound internal UUID."""

        user_id = internal_user_id(user_id)
        notification_id = self._vacancy_id(notification_id)
        async with self._session_factory() as session:
            notification = await session.scalar(
                select(Notification).where(
                    Notification.id == notification_id,
                    Notification.user_id == user_id,
                )
            )
        if notification is None or notification.vacancy_id is None:
            raise LookupError("notification is unavailable for this owner")
        if notification.kind == "vacancy_card":
            return await self.deliver_vacancy_card(
                user_id, notification.vacancy_id
            )
        if notification.kind == "submission_error":
            return await self._deliver_submission_error(
                user_id, notification.vacancy_id
            )
        raise ValueError("unsupported notification kind")

    async def _deliver_submission_error(self, user_id, vacancy_id):
        claimed = False
        async with self._session_factory() as session:
            async with session.begin():
                notification = await session.scalar(
                    select(Notification)
                    .where(
                        Notification.user_id == user_id,
                        Notification.vacancy_id == vacancy_id,
                        Notification.kind == "submission_error",
                    )
                    .with_for_update()
                )
                if notification is None:
                    raise LookupError("submission notification is unavailable")
                if notification.status in (
                    NotificationState.SENT,
                    NotificationState.DEAD,
                ):
                    return False
                now = await session.scalar(select(func.clock_timestamp()))
                if (
                    notification.status == NotificationState.SENDING
                    and (
                        notification.next_attempt_at is None
                        or notification.next_attempt_at > now
                    )
                ):
                    return False
                notification.status = NotificationState.SENDING
                notification.attempt_count += 1
                notification.last_error_code = None
                notification.next_attempt_at = now + timedelta(seconds=60)
                telegram_message_id = notification.telegram_message_id
                claimed = True
        if not claimed:
            return False
        if telegram_message_id is None:
            try:
                telegram_id, message = await self._load_submission_error(
                    user_id, vacancy_id
                )
                delivery = await self._telegram.send_notification(
                    telegram_id, message
                )
                telegram_message_id = self._positive_message_id(
                    delivery, telegram_id
                )
                await self._store_delivery_evidence(
                    user_id,
                    vacancy_id,
                    telegram_message_id,
                    kind="submission_error",
                )
            except Exception:
                await self._mark_retry(
                    user_id, vacancy_id, "submission_error"
                )
                return False
        await self._mark_sent(
            user_id,
            vacancy_id,
            telegram_message_id,
            "submission_error",
        )
        return True

    async def _reconcile_delivery_evidence(
        self, user_id, vacancy_id, message_id
    ):
        async with self._session_factory() as session:
            vacancy = await session.scalar(
                select(Vacancy).where(
                    Vacancy.id == vacancy_id,
                    Vacancy.user_id == user_id,
                )
            )
        if vacancy is None:
            raise LookupError("vacancy disappeared during delivery recovery")
        if vacancy.state == VacancyState.DELIVERED:
            if vacancy.telegram_message_id != message_id:
                raise ValueError("Telegram delivery evidence does not match")
        elif vacancy.state == VacancyState.PREPARED:
            await self._entitlements.reserve_trial_card(user_id, vacancy_id)
            await self._entitlements.record_card_delivery(
                user_id, vacancy_id, message_id
            )
        else:
            raise ValueError("vacancy cannot reconcile Telegram delivery")
        await self._mark_sent(
            user_id, vacancy_id, message_id, "vacancy_card"
        )
        return True

    async def _store_delivery_evidence(
        self,
        user_id,
        vacancy_id,
        message_id,
        *,
        kind="vacancy_card",
    ):
        async with self._session_factory() as session:
            async with session.begin():
                notification = await session.scalar(
                    select(Notification)
                    .where(
                        Notification.user_id == user_id,
                        Notification.vacancy_id == vacancy_id,
                        Notification.kind == kind,
                    )
                    .with_for_update()
                )
                if (
                    notification is None
                    or notification.status != NotificationState.SENDING
                ):
                    raise RuntimeError("notification delivery claim was lost")
                if (
                    notification.telegram_message_id is not None
                    and notification.telegram_message_id != message_id
                ):
                    raise ValueError("different Telegram evidence already exists")
                notification.telegram_message_id = message_id

    async def _mark_sent(
        self, user_id, vacancy_id, message_id, kind
    ):
        async with self._session_factory() as session:
            async with session.begin():
                notification = await session.scalar(
                    select(Notification)
                    .where(
                        Notification.user_id == user_id,
                        Notification.vacancy_id == vacancy_id,
                        Notification.kind == kind,
                    )
                    .with_for_update()
                )
                if notification is None:
                    raise RuntimeError("notification disappeared after delivery")
                if notification.status != NotificationState.SENDING:
                    raise RuntimeError("notification delivery claim was lost")
                if notification.telegram_message_id != message_id:
                    raise ValueError("Telegram delivery evidence was not persisted")
                now = await session.scalar(select(func.clock_timestamp()))
                notification.status = NotificationState.SENT
                notification.sent_at = now
                notification.last_error_code = None
                notification.next_attempt_at = None

    async def _load_submission_error(self, user_id, vacancy_id):
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(
                        User.telegram_id,
                        Vacancy.title,
                        Notification.payload_encrypted,
                    ).where(
                        User.id == user_id,
                        Vacancy.id == vacancy_id,
                        Vacancy.user_id == User.id,
                        Notification.user_id == User.id,
                        Notification.vacancy_id == vacancy_id,
                        Notification.vacancy_id == Vacancy.id,
                        Notification.kind == "submission_error",
                    )
                )
            ).first()
        if row is None:
            raise LookupError("submission notification material is unavailable")
        telegram_id, title, ciphertext = row
        payload = json.loads(
            decrypt_bytes(
                user_id,
                ciphertext,
                purpose=NOTIFICATION_PAYLOAD_PURPOSE,
            )
        )
        if (
            payload.get("kind") != "submission_error"
            or payload.get("vacancy_id") != str(vacancy_id)
            or not isinstance(payload.get("failure_code"), str)
        ):
            raise ValueError("submission notification payload is invalid")
        return (
            telegram_id,
            "❌ Не удалось подтвердить отправку отклика: <b>%s</b>. "
            "Откройте /status и при необходимости переподключите HH.ru."
            % html.escape(title or "Вакансия", quote=True),
        )

    async def _load_card(self, user_id, vacancy_id):
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(User.telegram_id, Vacancy).where(
                        User.id == user_id,
                        Vacancy.id == vacancy_id,
                        Vacancy.user_id == User.id,
                        Vacancy.state == VacancyState.PREPARED,
                        Vacancy.letter_text_encrypted.is_not(None),
                    )
                )
            ).first()
        if row is None:
            raise LookupError("prepared vacancy is unavailable")
        telegram_id, vacancy = row
        letter_text = decrypt_bytes(
            user_id,
            vacancy.letter_text_encrypted,
            purpose=VACANCY_LETTER_PURPOSE,
        ).decode("utf-8")
        letter = render_letter_for_telegram_html(letter_text)
        relevance = self._relevance_text(user_id, vacancy.evaluation_encrypted)
        extracted = self._extracted_card_values(
            user_id, vacancy.extracted_data_encrypted
        )
        lines = [
            "<b>%s</b>" % html.escape(vacancy.title or "Вакансия", quote=True),
            "Компания: %s"
            % html.escape(vacancy.employer_name or "—", quote=True),
            "Зарплата: %s"
            % html.escape(extracted["salary"], quote=True),
            "Локация: %s"
            % html.escape(extracted["location"], quote=True),
            "Формат работы: %s"
            % html.escape(extracted["work_format"], quote=True),
            "Ссылка: %s" % html.escape(vacancy.hh_url or "—", quote=True),
        ]
        if relevance:
            lines.append("Почему подходит: %s" % html.escape(relevance, quote=True))
        prefix = "\n".join(lines)
        available = (
            TELEGRAM_MESSAGE_LIMIT
            - len(prefix)
            - len("\n\n<b>Сопроводительное письмо</b>\n")
        )
        if available <= 0:
            raise ValueError("vacancy card metadata exceeds Telegram limit")
        letter = TelegramHTMLLetter(
            self._truncate_safe_html(letter.html, available)
        )
        return telegram_id, VacancyCard(prefix, letter, vacancy_id)

    @staticmethod
    def _relevance_text(user_id, ciphertext):
        if not ciphertext:
            return ""
        try:
            payload = json.loads(
                decrypt_bytes(
                    user_id,
                    ciphertext,
                    purpose=VACANCY_EVALUATION_PURPOSE,
                )
            )
            claims = payload.get("evidence_claims", [])
            if not isinstance(claims, list):
                return ""
            return "; ".join(
                claim for claim in claims if isinstance(claim, str)
            )[:800]
        except Exception:
            return ""

    @staticmethod
    def _extracted_card_values(user_id, ciphertext):
        fallback = {"salary": "—", "location": "—", "work_format": "—"}
        if not ciphertext:
            return fallback
        try:
            payload = json.loads(
                decrypt_bytes(
                    user_id,
                    ciphertext,
                    purpose=VACANCY_EXTRACTED_PURPOSE,
                )
            )
            salary = payload.get("salary")
            salary_display = salary.get("display") if isinstance(salary, dict) else None
            values = {
                "salary": salary_display or "—",
                "location": payload.get("location") or "—",
                "work_format": payload.get("work_format") or "—",
            }
            if any(
                not isinstance(value, str) or len(value) > 500
                for value in values.values()
            ):
                return fallback
            return values
        except Exception:
            return fallback

    async def _mark_retry(self, user_id, vacancy_id, kind):
        async with self._session_factory() as session:
            async with session.begin():
                notification = await session.scalar(
                    select(Notification)
                    .where(
                        Notification.user_id == user_id,
                        Notification.vacancy_id == vacancy_id,
                        Notification.kind == kind,
                    )
                    .with_for_update()
                )
                if notification is not None and notification.status == NotificationState.SENDING:
                    now = await session.scalar(select(func.clock_timestamp()))
                    notification.status = NotificationState.PENDING
                    notification.last_error_code = "telegram_delivery_failed"
                    notification.next_attempt_at = now + timedelta(seconds=30)

    @staticmethod
    def _positive_message_id(delivery, expected_telegram_id):
        if isinstance(delivery, int) and not isinstance(delivery, bool):
            message_id = delivery
        else:
            message_id = getattr(delivery, "message_id", None)
            chat = getattr(delivery, "chat", None)
            if chat is not None and getattr(chat, "id", None) != expected_telegram_id:
                raise ValueError("Telegram acknowledged a different owner chat")
        if (
            isinstance(message_id, bool)
            or not isinstance(message_id, int)
            or message_id <= 0
        ):
            raise ValueError("Telegram did not return positive delivery evidence")
        return message_id

    @staticmethod
    def _truncate_safe_html(value, maximum):
        if len(value) <= maximum:
            return value
        result = []
        length = 0
        position = 0
        entity = re.compile(r"&(amp|lt|gt|quot|#x27);")
        while position < len(value):
            match = entity.match(value, position)
            token = match.group(0) if match else value[position]
            if length + len(token) + 1 > maximum:
                break
            result.append(token)
            length += len(token)
            position += len(token)
        return "".join(result) + "…"

    @staticmethod
    def _vacancy_id(value):
        try:
            return value if isinstance(value, uuid.UUID) else uuid.UUID(value)
        except (AttributeError, TypeError, ValueError) as exc:
            raise ValueError("vacancy_id must be an internal UUID") from exc
