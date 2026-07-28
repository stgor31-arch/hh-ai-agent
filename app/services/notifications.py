"""Durable vacancy-card delivery with typed Telegram HTML and retry state."""

import html
import json
import re
import uuid
from dataclasses import dataclass
from datetime import timedelta

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from cryptography.fernet import InvalidToken
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from app.enums import NotificationState, VacancyState
from app.models import AuditEvent, HHAccount, Notification, User, Vacancy
from app.repositories.vacancies import VACANCY_EXTRACTED_PURPOSE
from app.security import decrypt_bytes, encrypt_bytes
from app.services.advisory_locks import hold_user_external_boundary
from app.services.resumes import internal_user_id
from app.services.entitlements import CardLimitReached
from app.workers.ai_jobs import (
    TelegramHTMLLetter,
    VACANCY_EVALUATION_PURPOSE,
    VACANCY_LETTER_PURPOSE,
    render_letter_for_telegram_html,
)


NOTIFICATION_PAYLOAD_PURPOSE = "notification-payload-v1"
TELEGRAM_MESSAGE_LIMIT = 4096
MAX_NOTIFICATION_ATTEMPTS = 5
_SAFE_ENTITY = re.compile(r"&(amp|lt|gt|quot|#x27);")


class NotificationClaimLost(RuntimeError):
    """A reclaimed notification rejects stale worker persistence."""


class NotificationMaterialInvalid(ValueError):
    """Known permanent stored notification material failure."""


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
        claim = await self._claim_notification(
            user_id, vacancy_id, "vacancy_card"
        )
        if claim is None:
            return False
        claim_id, evidence_message_id = claim
        if evidence_message_id is not None:
            try:
                return await self._reconcile_delivery_evidence(
                    user_id, vacancy_id, evidence_message_id, claim_id
                )
            except NotificationClaimLost:
                return False
            except Exception:
                await self._mark_failure(
                    user_id,
                    vacancy_id,
                    "vacancy_card",
                    claim_id,
                    "delivery_reconcile_failed",
                    retryable=True,
                )
                return False

        reserved = False
        evidence_stored = False
        try:
            reserved = await self._entitlements.reserve_trial_card(
                user_id, vacancy_id
            )
            if reserved is False:
                await self._mark_failure(
                    user_id,
                    vacancy_id,
                    "vacancy_card",
                    claim_id,
                    "delivery_already_resolved",
                    retryable=False,
                )
                return False
        except CardLimitReached:
            await self._mark_failure(
                user_id,
                vacancy_id,
                "vacancy_card",
                claim_id,
                "card_limit_reached",
                retryable=False,
            )
            return False
        except Exception:
            await self._mark_failure(
                user_id,
                vacancy_id,
                "vacancy_card",
                claim_id,
                "entitlement_check_failed",
                retryable=True,
            )
            return False
        try:
            telegram_id, card = await self._load_card(user_id, vacancy_id)
        except NotificationMaterialInvalid:
            if reserved:
                await self._entitlements.release_failed_delivery(
                    user_id, vacancy_id
                )
            await self._mark_failure(
                user_id,
                vacancy_id,
                "vacancy_card",
                claim_id,
                "notification_material_invalid",
                retryable=False,
            )
            return False
        except Exception:
            if reserved:
                await self._entitlements.release_failed_delivery(
                    user_id, vacancy_id
                )
            await self._mark_failure(
                user_id,
                vacancy_id,
                "vacancy_card",
                claim_id,
                "notification_material_load_failed",
                retryable=True,
            )
            return False
        try:
            current = await self._entitlements.reserve_trial_card(
                user_id, vacancy_id
            )
            if current is False:
                await self._mark_failure(
                    user_id,
                    vacancy_id,
                    "vacancy_card",
                    claim_id,
                    "delivery_already_resolved",
                    retryable=False,
                )
                return False
        except CardLimitReached:
            if reserved:
                await self._entitlements.release_failed_delivery(
                    user_id, vacancy_id
                )
            await self._mark_failure(
                user_id,
                vacancy_id,
                "vacancy_card",
                claim_id,
                "card_limit_reached",
                retryable=False,
            )
            return False
        except Exception:
            if reserved:
                await self._entitlements.release_failed_delivery(
                    user_id, vacancy_id
                )
            await self._mark_failure(
                user_id,
                vacancy_id,
                "vacancy_card",
                claim_id,
                "entitlement_check_failed",
                retryable=True,
            )
            return False
        return await self._deliver_vacancy_across_external_boundary(
            user_id,
            vacancy_id,
            claim_id,
            telegram_id,
            card,
            reserved=reserved,
        )

    async def _deliver_vacancy_across_external_boundary(
        self,
        user_id,
        vacancy_id,
        claim_id,
        telegram_id,
        card,
        *,
        reserved,
    ):
        evidence_stored = False
        identity_keys = await self._external_identity_lock_keys(user_id)
        async with hold_user_external_boundary(
            self._session_factory,
            user_id,
            identity_keys=identity_keys,
        ) as boundary_connection:
            try:
                await self._begin_external_send(
                    user_id,
                    vacancy_id,
                    "vacancy_card",
                    claim_id,
                    connection=boundary_connection,
                )
            except CardLimitReached:
                if reserved:
                    await self._entitlements.release_failed_delivery(
                        user_id,
                        vacancy_id,
                        connection=boundary_connection,
                    )
                await self._mark_failure(
                    user_id,
                    vacancy_id,
                    "vacancy_card",
                    claim_id,
                    "identity_conflict",
                    retryable=False,
                    connection=boundary_connection,
                )
                return False
            except NotificationClaimLost:
                return False
            except Exception:
                await self._mark_uncertain(
                    user_id,
                    vacancy_id,
                    "vacancy_card",
                    claim_id,
                    connection=boundary_connection,
                )
                return False

            try:
                delivery = await self._telegram.send_vacancy_card(
                    telegram_id, card
                )
            except Exception:
                await self._mark_uncertain(
                    user_id,
                    vacancy_id,
                    "vacancy_card",
                    claim_id,
                    connection=boundary_connection,
                )
                return False
            try:
                message_id = self._positive_message_id(
                    delivery, telegram_id
                )
                await self._store_delivery_evidence(
                    user_id,
                    vacancy_id,
                    message_id,
                    claim_id=claim_id,
                    connection=boundary_connection,
                )
                evidence_stored = True
                await self._entitlements.record_card_delivery(
                    user_id,
                    vacancy_id,
                    message_id,
                    connection=boundary_connection,
                )
            except NotificationClaimLost:
                return False
            except Exception:
                if evidence_stored:
                    await self._mark_failure(
                        user_id,
                        vacancy_id,
                        "vacancy_card",
                        claim_id,
                        "delivery_reconcile_failed",
                        retryable=True,
                        connection=boundary_connection,
                    )
                else:
                    await self._mark_uncertain(
                        user_id,
                        vacancy_id,
                        "vacancy_card",
                        claim_id,
                        connection=boundary_connection,
                    )
                return False

            try:
                await self._mark_sent(
                    user_id,
                    vacancy_id,
                    message_id,
                    "vacancy_card",
                    claim_id,
                    connection=boundary_connection,
                )
            except NotificationClaimLost:
                return False
            return True

    async def _external_identity_lock_keys(self, user_id):
        async with self._session_factory() as session:
            snapshot = (
                await session.execute(
                    select(
                        User.telegram_id,
                        HHAccount.hh_identity_hash,
                    )
                    .outerjoin(HHAccount, HHAccount.user_id == User.id)
                    .where(User.id == user_id)
                )
            ).one_or_none()
        if snapshot is None:
            return ()
        values = {int(snapshot.telegram_id)}
        if snapshot.hh_identity_hash is not None:
            values.add(int(snapshot.hh_identity_hash[:16], 16))
        return tuple(
            sorted(
                value if value < 2**63 else value - 2**64
                for value in values
            )
        )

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
        if notification.kind in ("submission_error", "delivery_error"):
            return await self._deliver_text_notification(
                user_id, notification.vacancy_id, notification.kind
            )
        raise ValueError("unsupported notification kind")

    async def _deliver_text_notification(self, user_id, vacancy_id, kind):
        claim = await self._claim_notification(user_id, vacancy_id, kind)
        if claim is None:
            return False
        claim_id, telegram_message_id = claim
        if telegram_message_id is None:
            try:
                telegram_id, message = await self._load_text_notification(
                    user_id, vacancy_id, kind
                )
            except NotificationMaterialInvalid:
                await self._mark_failure(
                    user_id,
                    vacancy_id,
                    kind,
                    claim_id,
                    "notification_material_invalid",
                    retryable=False,
                )
                return False
            except Exception:
                await self._mark_failure(
                    user_id,
                    vacancy_id,
                    kind,
                    claim_id,
                    "notification_material_load_failed",
                    retryable=True,
                )
                return False
            try:
                await self._begin_external_send(
                    user_id, vacancy_id, kind, claim_id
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
                    kind=kind,
                    claim_id=claim_id,
                )
            except NotificationClaimLost:
                return False
            except Exception:
                await self._mark_uncertain(
                    user_id, vacancy_id, kind, claim_id
                )
                return False
        try:
            await self._mark_sent(
                user_id,
                vacancy_id,
                telegram_message_id,
                kind,
                claim_id,
            )
        except NotificationClaimLost:
            return False
        return True

    async def _reconcile_delivery_evidence(
        self, user_id, vacancy_id, message_id, claim_id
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
            user_id, vacancy_id, message_id, "vacancy_card", claim_id
        )
        return True

    async def _store_delivery_evidence(
        self,
        user_id,
        vacancy_id,
        message_id,
        *,
        kind="vacancy_card",
        claim_id,
        connection=None,
    ):
        session_options = {} if connection is None else {"bind": connection}
        async with self._session_factory(**session_options) as session:
            async with session.begin():
                notification = await session.scalar(
                    select(Notification)
                    .where(
                        Notification.user_id == user_id,
                        Notification.vacancy_id == vacancy_id,
                        Notification.kind == kind,
                        Notification.claim_id == claim_id,
                    )
                    .with_for_update()
                )
                if (
                    notification is None
                    or notification.status
                    != NotificationState.DELIVERY_UNCERTAIN
                ):
                    raise NotificationClaimLost(
                        "notification delivery claim was lost"
                    )
                if (
                    notification.telegram_message_id is not None
                    and notification.telegram_message_id != message_id
                ):
                    raise ValueError("different Telegram evidence already exists")
                notification.telegram_message_id = message_id
                notification.next_attempt_at = await session.scalar(
                    select(func.clock_timestamp())
                )

    async def _mark_sent(
        self,
        user_id,
        vacancy_id,
        message_id,
        kind,
        claim_id,
        *,
        connection=None,
    ):
        session_options = {} if connection is None else {"bind": connection}
        async with self._session_factory(**session_options) as session:
            async with session.begin():
                notification = await session.scalar(
                    select(Notification)
                    .where(
                        Notification.user_id == user_id,
                        Notification.vacancy_id == vacancy_id,
                        Notification.kind == kind,
                        Notification.claim_id == claim_id,
                    )
                    .with_for_update()
                )
                if notification is None:
                    raise NotificationClaimLost(
                        "notification disappeared after delivery"
                    )
                if notification.status not in (
                    NotificationState.SENDING,
                    NotificationState.DELIVERY_UNCERTAIN,
                ):
                    raise NotificationClaimLost(
                        "notification delivery claim was lost"
                    )
                if notification.telegram_message_id != message_id:
                    raise ValueError("Telegram delivery evidence was not persisted")
                now = await session.scalar(select(func.clock_timestamp()))
                notification.status = NotificationState.SENT
                notification.sent_at = now
                notification.last_error_code = None
                notification.next_attempt_at = None
                notification.claim_id = None

    async def _load_text_notification(self, user_id, vacancy_id, kind):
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
                        Notification.kind == kind,
                    )
                )
            ).first()
        if row is None:
            raise NotificationMaterialInvalid(
                "submission notification material is unavailable"
            )
        telegram_id, title, ciphertext = row
        try:
            payload = json.loads(
                decrypt_bytes(
                    user_id,
                    ciphertext,
                    purpose=NOTIFICATION_PAYLOAD_PURPOSE,
                )
            )
        except (InvalidToken, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise NotificationMaterialInvalid(
                "submission notification payload is invalid"
            ) from exc
        if (
            payload.get("kind") != kind
            or payload.get("vacancy_id") != str(vacancy_id)
            or not isinstance(payload.get("failure_code"), str)
        ):
            raise NotificationMaterialInvalid(
                "submission notification payload is invalid"
            )
        if kind == "submission_error":
            text = (
                "❌ Не удалось подтвердить отправку отклика: <b>%s</b>. "
                "Откройте /status и при необходимости переподключите HH.ru."
            )
        else:
            text = (
                "⚠️ Не удалось подготовить карточку вакансии: <b>%s</b>. "
                "Подробности доступны в /status."
            )
        return telegram_id, text % html.escape(title or "Вакансия", quote=True)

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
            raise NotificationMaterialInvalid("prepared vacancy is unavailable")
        telegram_id, vacancy = row
        try:
            letter_text = decrypt_bytes(
                user_id,
                vacancy.letter_text_encrypted,
                purpose=VACANCY_LETTER_PURPOSE,
            ).decode("utf-8")
            letter = render_letter_for_telegram_html(letter_text)
        except (InvalidToken, UnicodeDecodeError, TypeError, ValueError) as exc:
            raise NotificationMaterialInvalid(
                "stored vacancy card material is invalid"
            ) from exc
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
            raise NotificationMaterialInvalid(
                "vacancy card metadata exceeds Telegram limit"
            )
        try:
            letter = TelegramHTMLLetter(
                self._truncate_safe_html(letter.html, available)
            )
            return telegram_id, VacancyCard(prefix, letter, vacancy_id)
        except (TypeError, ValueError) as exc:
            raise NotificationMaterialInvalid(
                "stored vacancy card material is invalid"
            ) from exc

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

    async def _claim_notification(self, user_id, vacancy_id, kind):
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
                    raise LookupError("notification is unavailable")
                if notification.status in (
                    NotificationState.SENT,
                    NotificationState.DEAD,
                ):
                    return None
                if (
                    notification.status
                    == NotificationState.DELIVERY_UNCERTAIN
                    and notification.telegram_message_id is None
                ):
                    return None
                now = await session.scalar(select(func.clock_timestamp()))
                if (
                    notification.status == NotificationState.SENDING
                    and (
                        notification.next_attempt_at is None
                        or notification.next_attempt_at > now
                    )
                ):
                    return None
                claim_id = uuid.uuid4()
                notification.status = NotificationState.SENDING
                notification.claim_id = claim_id
                notification.attempt_count += 1
                notification.last_error_code = None
                notification.next_attempt_at = now + timedelta(seconds=60)
                return claim_id, notification.telegram_message_id

    async def _begin_external_send(
        self, user_id, vacancy_id, kind, claim_id, *, connection=None
    ):
        session_options = {} if connection is None else {"bind": connection}
        async with self._session_factory(**session_options) as session:
            async with session.begin():
                if kind == "vacancy_card":
                    user = await session.scalar(
                        select(User)
                        .where(User.id == user_id)
                        .with_for_update()
                    )
                    if (
                        user is None
                        or user.identity_conflicted_at is not None
                    ):
                        raise CardLimitReached(
                            "identity conflict requires manual review"
                        )
                notification = await session.scalar(
                    select(Notification)
                    .where(
                        Notification.user_id == user_id,
                        Notification.vacancy_id == vacancy_id,
                        Notification.kind == kind,
                        Notification.status == NotificationState.SENDING,
                        Notification.claim_id == claim_id,
                        Notification.next_attempt_at > func.clock_timestamp(),
                    )
                    .with_for_update()
                )
                if notification is None:
                    raise NotificationClaimLost("notification claim is stale")
                notification.status = NotificationState.DELIVERY_UNCERTAIN
                notification.last_error_code = "delivery_uncertain"
                notification.next_attempt_at = None
        return True

    async def _mark_uncertain(
        self,
        user_id,
        vacancy_id,
        kind,
        claim_id,
        *,
        connection=None,
    ):
        session_options = {} if connection is None else {"bind": connection}
        async with self._session_factory(**session_options) as session:
            async with session.begin():
                notification = await session.scalar(
                    select(Notification)
                    .where(
                        Notification.user_id == user_id,
                        Notification.vacancy_id == vacancy_id,
                        Notification.kind == kind,
                        Notification.status
                        == NotificationState.DELIVERY_UNCERTAIN,
                        Notification.claim_id == claim_id,
                    )
                    .with_for_update()
                )
                if notification is None:
                    return False
                notification.last_error_code = "delivery_uncertain"
                notification.claim_id = None
                notification.next_attempt_at = None
                return True

    async def _mark_failure(
        self,
        user_id,
        vacancy_id,
        kind,
        claim_id,
        error_code,
        *,
        retryable,
        connection=None,
    ):
        session_options = {} if connection is None else {"bind": connection}
        async with self._session_factory(**session_options) as session:
            async with session.begin():
                notification = await session.scalar(
                    select(Notification)
                    .where(
                        Notification.user_id == user_id,
                        Notification.vacancy_id == vacancy_id,
                        Notification.kind == kind,
                        Notification.claim_id == claim_id,
                    )
                    .with_for_update()
                )
                if (
                    notification is None
                    or notification.status
                    not in (
                        NotificationState.SENDING,
                        NotificationState.DELIVERY_UNCERTAIN,
                    )
                ):
                    return False
                now = await session.scalar(select(func.clock_timestamp()))
                terminal = (
                    not retryable
                    or notification.attempt_count >= MAX_NOTIFICATION_ATTEMPTS
                )
                notification.last_error_code = error_code
                notification.claim_id = None
                if not terminal:
                    notification.status = NotificationState.PENDING
                    notification.next_attempt_at = now + timedelta(seconds=30)
                    return True
                notification.status = NotificationState.DEAD
                notification.next_attempt_at = None
                session.add(
                    AuditEvent(
                        user_id=user_id,
                        actor_user_id=None,
                        event_type="notification_dead",
                        entity_type="notification",
                        entity_id=notification.id,
                        details={
                            "kind": kind,
                            "failure_code": error_code,
                        },
                    )
                )
                if kind != "delivery_error":
                    payload = encrypt_bytes(
                        user_id,
                        json.dumps(
                            {
                                "kind": "delivery_error",
                                "vacancy_id": str(vacancy_id),
                                "failure_code": error_code,
                            },
                            separators=(",", ":"),
                            sort_keys=True,
                        ).encode("utf-8"),
                        purpose=NOTIFICATION_PAYLOAD_PURPOSE,
                    )
                    await session.execute(
                        insert(Notification)
                        .values(
                            id=uuid.uuid4(),
                            user_id=user_id,
                            vacancy_id=vacancy_id,
                            kind="delivery_error",
                            deduplication_key="delivery-error:%s" % vacancy_id,
                            payload_encrypted=payload,
                            status=NotificationState.PENDING,
                        )
                        .on_conflict_do_nothing(
                            index_elements=(
                                Notification.deduplication_key,
                            )
                        )
                    )
                return True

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
