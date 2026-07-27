"""Tenant-authorized Telegram status menu."""

from datetime import datetime, timezone
from html import escape
from typing import Callable, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import Message

from app.services.status import SearchCondition, UserStatus


_CONDITION_LABELS = {
    SearchCondition.RUNNING: "🟢 Поиск работает",
    SearchCondition.ATTENTION: "🟡 Требуется внимание",
    SearchCondition.STOPPED: "🔴 Поиск остановлен",
}
_HH_LABELS = {
    "connected": "Подключён",
    "identity_conflict": "Конфликт идентичности — требуется ручная проверка",
    "reauth_required": "Требуется повторный вход",
    "captcha": "Требуется проверка CAPTCHA",
    "disconnected": "Не подключён",
}


class StatusController:
    """Render a status read owned by the user ID injected by tenant middleware."""

    def __init__(self, status_service, *, clock: Optional[Callable[[], datetime]] = None):
        self._status_service = status_service
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    async def text(self, user_id) -> str:
        status = await self._status_service.build_user_status(user_id, self._clock())
        return render_status_card(status)


def render_status_card(status: UserStatus) -> str:
    """Return Telegram HTML with every database-derived value escaped."""

    condition = _CONDITION_LABELS.get(status.condition, "🟡 Требуется внимание")
    hh_state = _HH_LABELS.get(status.hh_state, "Неизвестно")
    entitlement = escape(str(status.entitlement.label), quote=True)
    if status.entitlement.ends_at is not None:
        entitlement += " до " + _format_time(status.entitlement.ends_at, status.timezone)
    today = status.today
    all_time = status.all_time
    return "\n".join(
        (
            "<b>%s</b>" % condition,
            "HH.ru: %s" % escape(hh_state, quote=True),
            "Активных профилей: %s из %s" % (status.active_profiles, status.profile_limit),
            "Последний поиск: %s" % _format_time(status.last_search_at, status.timezone),
            "Следующий поиск: %s" % _format_time(status.next_search_at, status.timezone),
            "Подписка / пробный период: %s" % entitlement,
            "",
            "<b>Сегодня</b> / <b>За всё время</b>",
            "Найдено: %s / %s" % (today.found, all_time.found),
            "Доставлено: %s / %s" % (today.delivered, all_time.delivered),
            "Одобрено: %s / %s" % (today.approved, all_time.approved),
            "Отклики отправлены: %s / %s" % (today.submitted, all_time.submitted),
            "Пропущено: %s / %s" % (today.skipped, all_time.skipped),
            "Ошибки: %s / %s" % (today.errors, all_time.errors),
        )
    )


def _format_time(value, timezone_name: str) -> str:
    if value is None:
        return "—"
    try:
        zone = ZoneInfo(timezone_name)
    except (TypeError, ZoneInfoNotFoundError):
        zone = timezone.utc
    if value.tzinfo is None or value.utcoffset() is None:
        value = value.replace(tzinfo=timezone.utc)
    return escape(value.astimezone(zone).strftime("%d.%m.%Y %H:%M"), quote=True)


def register_status_handlers(router: Router, controller: StatusController) -> None:
    """Install handlers after ``TenantContextMiddleware`` has supplied ``user_id``."""

    @router.message(Command("status"))
    @router.message(F.text == "📊 Статус")
    async def status(message: Message, user_id) -> None:
        await message.answer(await controller.text(user_id), parse_mode="HTML")
