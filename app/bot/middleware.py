"""Tenant context gate for Telegram updates."""

from typing import Any

from aiogram import BaseMiddleware

from app.enums import UserState


class TenantContextMiddleware(BaseMiddleware):
    """Load the authorized tenant and deny all other tenant commands."""

    def __init__(self, users_repository):
        self._users_repository = users_repository

    async def __call__(self, handler, event: Any, data: dict):
        telegram_id = getattr(getattr(event, "from_user", None), "id", None)
        if (
            isinstance(telegram_id, bool)
            or not isinstance(telegram_id, int)
            or telegram_id <= 0
        ):
            telegram_id = None
        text = getattr(event, "text", "") or ""
        command = text.split(maxsplit=1)
        is_start = bool(command) and command[0].split("@", 1)[0] == "/start"
        user = None
        if telegram_id is not None:
            user = await self._users_repository.get_by_telegram_id(telegram_id)

        if user is None and is_start:
            return await handler(event, data)
        if user is None:
            await self._deny(event, "Доступ возможен только по приглашению.")
            return None
        financial_evidence = bool(
            getattr(event, "successful_payment", None) is not None
            or getattr(event, "refunded_payment", None) is not None
        )
        if financial_evidence:
            data["tenant_user"] = user
            data["user_id"] = user.id
            return await handler(event, data)
        if user.state in (UserState.SUSPENDED, UserState.DELETED):
            deletion_command = (
                bool(command)
                and command[0].split("@", 1)[0]
                in ("/delete_me", "/confirm_delete")
            )
            pending_deletion = (
                user.state == UserState.SUSPENDED
                and deletion_command
                and await self._users_repository.has_pending_deletion(user.id)
            )
            if pending_deletion:
                data["tenant_user"] = user
                data["user_id"] = user.id
                return await handler(event, data)
            await self._deny(event, "Доступ к сервису ограничен.")
            return None

        data["tenant_user"] = user
        data["user_id"] = user.id
        return await handler(event, data)

    async def _deny(self, event: Any, text: str) -> None:
        answer = getattr(event, "answer", None)
        if answer is not None:
            if getattr(event, "invoice_payload", None) is not None:
                await answer(ok=False, error_message=text)
            else:
                await answer(text)
