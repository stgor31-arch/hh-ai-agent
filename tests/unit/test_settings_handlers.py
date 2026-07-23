import pytest
from types import SimpleNamespace

from app.bot.settings_handlers import (
    PendingProfileEdit,
    SettingsController,
    archive_confirmation_keyboard,
    draft_actions_keyboard,
    profile_actions_keyboard,
)


@pytest.mark.asyncio
async def test_stale_save_callback_redisplays_current_state_without_writing():
    class Editor:
        async def draft(self, user_id, profile_id):
            return type("Draft", (), {"draft_version": 2})()

        async def confirm_draft(self, user_id, profile_id, expected_draft_version):
            raise AssertionError("stale callback must not confirm a draft")

    controller = SettingsController(Editor())
    result = await controller.save(1, "profile-id", 1)

    assert result.stale is True
    assert "устар" in result.text.lower()


def test_draft_actions_include_versioned_save_and_cancel_callbacks():
    markup = draft_actions_keyboard("profile-id", 7)
    callbacks = [button.callback_data for row in markup.inline_keyboard for button in row]

    assert callbacks == ["save:profile-id:7", "cancel:profile-id:7"]


def test_profile_actions_expose_each_field_and_lifecycle_callback():
    markup = profile_actions_keyboard("profile-id", is_active=True)
    callbacks = [button.callback_data for row in markup.inline_keyboard for button in row]

    assert "edit:profile-id:queries" in callbacks
    assert "edit:profile-id:resume_id" in callbacks
    assert "pause:profile-id" in callbacks
    assert "copy:profile-id" in callbacks
    assert "archive:profile-id" in callbacks


def test_archive_confirmation_requires_a_distinct_callback():
    markup = archive_confirmation_keyboard("profile-id")

    assert markup.inline_keyboard[0][0].callback_data == "archive_confirm:profile-id"


@pytest.mark.asyncio
async def test_only_a_pending_edit_consumes_a_regular_text_message():
    controller = SettingsController(object())
    filter_ = PendingProfileEdit(controller)

    assert await filter_(SimpleNamespace(), user_id=1) is False
    controller._pending_fields[(1, "profile-id")] = ("queries", 1)
    assert await filter_(SimpleNamespace(), user_id=1) is True


@pytest.mark.asyncio
async def test_invalid_value_keeps_durable_draft_and_returns_corrective_message():
    class Editor:
        async def update(self, *args):
            raise ValueError("salary must be a positive RUB amount")

    controller = SettingsController(Editor())
    controller._pending_fields[(1, "profile-id")] = ("minimum_salary_rub", 4)

    result = await controller.submit_value(1, "profile-id", "много")

    assert result.stale is False
    assert "проверьте" in result.text.lower()
    assert controller._pending_fields[(1, "profile-id")] == ("minimum_salary_rub", 4)


@pytest.mark.asyncio
async def test_profile_and_stale_rendering_include_complete_current_state():
    profile = SimpleNamespace(
        id="profile-id", name="Sales", is_active=True, updated_at=None
    )
    version = SimpleNamespace(
        version=3,
        queries=["sales director"],
        target_titles=["Sales Director"],
        hh_area_name="Москва",
        minimum_salary_rub=290000,
        include_without_salary=True,
        work_formats=["remote"],
        additional_preferences="B2B",
    )
    resume = SimpleNamespace(id="resume-id", title="Основное резюме")

    class Profiles:
        async def profile_details(self, user_id, profile_id):
            return profile, version, resume

    class Editor:
        async def draft(self, user_id, profile_id):
            return None

    controller = SettingsController(Editor(), Profiles())
    view = await controller.profile_view(1, "profile-id")
    stale = await controller.stale_view(1, "profile-id")

    for label in (
        "Изменено",
        "Запросы",
        "Должности",
        "Зарплата",
        "Без зарплаты",
        "Формат работы",
        "Резюме",
        "Предпочтения",
    ):
        assert label in view.text
        assert label in stale.text


@pytest.mark.asyncio
async def test_restart_view_recovers_live_draft_revision_and_save_cancel_controls():
    profile = SimpleNamespace(
        id="profile-id", name="Sales", is_active=True, updated_at=None
    )
    version = SimpleNamespace(
        version=1,
        queries=["sales"],
        target_titles=["Sales"],
        hh_area_name="Москва",
        minimum_salary_rub=290000,
        include_without_salary=False,
        work_formats=["remote"],
        additional_preferences=None,
    )
    resume = SimpleNamespace(id="resume-id", title="Основное резюме")

    class Profiles:
        async def profile_details(self, user_id, profile_id):
            return profile, version, resume

    class RestartedEditor:
        async def touch_draft(self, user_id, profile_id):
            return SimpleNamespace(draft_version=7, values={"minimum_salary_rub": 350000})

        async def draft(self, user_id, profile_id):
            return SimpleNamespace(draft_version=7, values={"minimum_salary_rub": 350000})

    controller = SettingsController(RestartedEditor(), Profiles())
    view = await controller.profile_view(1, "profile-id", refresh_draft=True)

    assert "Черновик 7" in view.text
    callbacks = [button.callback_data for row in view.markup.inline_keyboard for button in row]
    assert callbacks == ["save:profile-id:7", "cancel:profile-id:7"]
