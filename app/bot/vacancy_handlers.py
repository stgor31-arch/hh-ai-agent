"""Owner-bound opaque Telegram callbacks for delivered vacancy cards."""

import uuid

from aiogram import F, Router
from aiogram.types import CallbackQuery

from app.services.submissions import EntitlementRequired, VacancyNotOwned


_ACTIONS = {"approve", "reject"}


def vacancy_callback_data(action, vacancy_id):
    if action not in _ACTIONS:
        raise ValueError("vacancy callback action is invalid")
    try:
        vacancy_id = (
            vacancy_id
            if isinstance(vacancy_id, uuid.UUID)
            else uuid.UUID(vacancy_id)
        )
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError("vacancy callback requires an opaque UUID") from exc
    return "vacancy:%s:%s" % (action, vacancy_id)


def parse_vacancy_callback(payload):
    if not isinstance(payload, str):
        raise ValueError("vacancy callback must be text")
    parts = payload.split(":")
    if len(parts) != 3 or parts[0] != "vacancy" or parts[1] not in _ACTIONS:
        raise ValueError("vacancy callback is invalid")
    try:
        vacancy_id = uuid.UUID(parts[2])
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError("vacancy callback UUID is invalid") from exc
    if str(vacancy_id) != parts[2].lower():
        raise ValueError("vacancy callback UUID is not canonical")
    return parts[1], vacancy_id


class VacancyController:
    def __init__(self, submission_service):
        self._submissions = submission_service

    async def decide(self, user_id, payload, *, callback_id=None):
        action, vacancy_id = parse_vacancy_callback(payload)
        if action == "approve":
            return await self._submissions.approve_vacancy(
                user_id, vacancy_id, callback_id
            )
        return await self._submissions.reject_vacancy(
            user_id, vacancy_id, callback_id
        )


async def sync_vacancy_decision_ui(callback, result):
    """Idempotently render the durable decision even for callback replays."""

    if callback.message is None:
        return
    await callback.message.edit_reply_markup(reply_markup=None)
    status = (
        "Отклик одобрен и поставлен в очередь"
        if result.state in ("approved", "submitting", "submitted")
        else "Вакансия пропущена"
        if result.state == "rejected"
        else "Решение уже обработано"
    )
    await callback.message.answer(status)


def register_vacancy_handlers(router: Router, controller: VacancyController):
    @router.callback_query(F.data.startswith("vacancy:"))
    async def vacancy_decision(callback: CallbackQuery, user_id):
        try:
            result = await controller.decide(
                user_id,
                callback.data,
                callback_id=callback.id,
            )
        except EntitlementRequired:
            await callback.answer(
                "Для отправки отклика нужна активная подписка",
                show_alert=True,
            )
            return
        except (VacancyNotOwned, ValueError):
            await callback.answer("Вакансия недоступна", show_alert=True)
            return
        await sync_vacancy_decision_ui(callback, result)
        if result.accepted:
            await callback.answer()
        else:
            await callback.answer("Решение уже обработано", show_alert=True)
