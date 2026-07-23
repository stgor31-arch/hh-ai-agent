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
