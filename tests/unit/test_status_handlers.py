from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app.bot.status_handlers import StatusController, render_status_card
from app.services.status import (
    SearchCondition,
    StatusCounters,
    UserStatus,
)


@pytest.mark.asyncio
async def test_status_card_renders_all_confirmed_fields_and_escapes_db_text():
    status = UserStatus(
        condition=SearchCondition.ATTENTION,
        hh_state="captcha",
        active_profiles=1,
        profile_limit=3,
        last_search_at=datetime(2026, 7, 23, 6, tzinfo=timezone.utc),
        next_search_at=datetime(2026, 7, 23, 7, tzinfo=timezone.utc),
        entitlement=SimpleNamespace(label="Пробный <script>", blocked=False, ends_at=None),
        today=StatusCounters(found=4, delivered=3, approved=2, submitted=1, skipped=1, errors=1),
        all_time=StatusCounters(found=8, delivered=6, approved=4, submitted=2, skipped=2, errors=2),
        timezone="Europe/Moscow",
    )

    class Service:
        async def build_user_status(self, user_id, now_utc):
            assert user_id == "tenant-id"
            return status

    text = await StatusController(Service(), clock=lambda: datetime(2026, 7, 23, 9, tzinfo=timezone.utc)).text("tenant-id")

    for label in (
        "Требуется внимание",
        "HH.ru",
        "Активных профилей: 1 из 3",
        "Последний поиск",
        "Следующий поиск",
        "Подписка / пробный период",
        "Сегодня",
        "За всё время",
        "Найдено",
        "Доставлено",
        "Одобрено",
        "Отклики отправлены",
        "Пропущено",
        "Ошибки",
    ):
        assert label in text
    assert "&lt;script&gt;" in text
    assert "<script>" not in text


def test_status_card_names_durable_hh_identity_conflict():
    status = UserStatus(
        condition=SearchCondition.ATTENTION,
        hh_state="identity_conflict",
        active_profiles=0,
        profile_limit=3,
        last_search_at=None,
        next_search_at=None,
        entitlement=SimpleNamespace(
            label="Требуется внимание: конфликт идентичности HH.ru",
            blocked=True,
            ends_at=None,
        ),
        today=StatusCounters(),
        all_time=StatusCounters(),
        timezone="Europe/Moscow",
    )

    text = render_status_card(status)

    assert "HH.ru: Конфликт идентичности — требуется ручная проверка" in text
    assert "HH.ru: Неизвестно" not in text
