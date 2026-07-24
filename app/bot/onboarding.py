"""Resumable invitation and consent handlers for the Telegram bot."""

from dataclasses import dataclass
from typing import Optional

from aiogram import F, Router
from aiogram.filters import CommandStart
from aiogram.types import CallbackQuery, Message

from app.bot.keyboards import consent_keyboard, main_menu
from app.enums import UserState
from app.repositories.users import ConsentUnavailable, InvitationUnavailable
from app.services.hh_sessions import LoginTokenUnavailable


OFFER_VERSION = "2026-07-23"
PRIVACY_VERSION = "2026-07-23"
CONSENT_VERSION = "2026-07-23"


@dataclass(frozen=True)
class OnboardingReply:
    text: str
    state: Optional[UserState]


class OnboardingService:
    """Map stored user state to the first incomplete onboarding step."""

    def __init__(self, users_repository, hh_sessions=None):
        self._users_repository = users_repository
        self._hh_sessions = hh_sessions

    async def start(
        self, telegram_id: int, invitation_token: Optional[str] = None
    ) -> OnboardingReply:
        user = await self._users_repository.get_by_telegram_id(telegram_id)
        if user is None:
            if not invitation_token:
                return OnboardingReply(
                    "Этот бот работает только по приглашению. Откройте ссылку-приглашение.",
                    None,
                )
            try:
                user = await self._users_repository.redeem_invitation(
                    invitation_token, telegram_id
                )
            except InvitationUnavailable:
                return OnboardingReply(
                    "Приглашение недействительно, истекло или уже использовано.", None
                )
        return await self._resume_reply(user)

    async def accept_consent(self, user_id) -> OnboardingReply:
        try:
            user = await self._users_repository.accept_consent(
                user_id,
                OFFER_VERSION,
                PRIVACY_VERSION,
                CONSENT_VERSION,
            )
        except ConsentUnavailable:
            return OnboardingReply("Согласие сейчас недоступно.", None)
        return await self._resume_reply(user)

    async def _resume_reply(self, user) -> OnboardingReply:
        messages = {
            UserState.TERMS_PENDING: (
                "Примите условия оферты, политику конфиденциальности и согласие "
                "на обработку данных. Отклики отправляются только после вашего "
                "подтверждения."
            ),
            UserState.HH_PENDING: "Подключите HH.ru через защищённую ссылку.",
            UserState.RESUME_PENDING: "Выберите резюме и подтвердите сведения о себе.",
            UserState.PROFILE_PENDING: "Создайте и подтвердите хотя бы один профиль поиска.",
            UserState.READY: "Сервис готов. Используйте меню, чтобы посмотреть статус.",
        }
        text = messages.get(user.state, "Онбординг временно недоступен.")
        if user.state == UserState.HH_PENDING and self._hh_sessions is not None:
            try:
                login_link = await self._hh_sessions.issue_login_link(user.id)
                text = "%s\n\n%s" % (text, login_link)
            except LoginTokenUnavailable:
                text = "Защищённая ссылка HH.ru сейчас недоступна. Попробуйте позже."
        return OnboardingReply(text, user.state)


def register_onboarding_handlers(router: Router, service: OnboardingService) -> None:
    """Attach `/start` and consent handlers without touching legacy bot routes."""

    @router.message(CommandStart())
    async def start(message: Message) -> None:
        parts = (message.text or "").split(maxsplit=1)
        token = parts[1] if len(parts) == 2 else None
        reply = await service.start(message.from_user.id, token)
        markup = consent_keyboard() if reply.state == UserState.TERMS_PENDING else None
        if reply.state == UserState.READY:
            markup = main_menu()
        await message.answer(reply.text, reply_markup=markup)

    @router.callback_query(F.data == "onboarding:accept_consent")
    async def accept_consent(callback: CallbackQuery, user_id) -> None:
        reply = await service.accept_consent(user_id)
        await callback.answer()
        if callback.message is not None:
            await callback.message.answer(reply.text)
