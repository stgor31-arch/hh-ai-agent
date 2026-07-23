"""Telegram settings menu backed only by tenant-scoped profile operations."""

from dataclasses import dataclass

from aiogram import F, Router
from aiogram.filters import BaseFilter, Command
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from app.repositories.profiles import DraftUnavailable, ProfileLimitReached


@dataclass(frozen=True)
class SettingsResult:
    text: str
    stale: bool = False
    draft_version: object = None
    markup: object = None


class PendingProfileEdit(BaseFilter):
    """Let unrelated menu messages continue through the router untouched."""

    def __init__(self, controller):
        self._controller = controller

    async def __call__(self, message, user_id):
        return (
            sum(
                candidate_user_id == user_id
                for candidate_user_id, _ in self._controller._pending_fields
            )
            == 1
        )


def draft_actions_keyboard(profile_id, draft_version):
    """Bind save/cancel controls to the exact durable draft revision."""

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Сохранить",
                    callback_data="save:%s:%s" % (profile_id, draft_version),
                ),
                InlineKeyboardButton(
                    text="Отмена",
                    callback_data="cancel:%s:%s" % (profile_id, draft_version),
                ),
            ]
        ]
    )


def profile_actions_keyboard(profile_id, is_active):
    """Expose one focused edit per field plus bounded lifecycle controls."""

    edit_rows = (
        ("Запросы", "queries"),
        ("Должности", "target_titles"),
        ("Регион", "hh_area"),
        ("Зарплата", "minimum_salary_rub"),
        ("Без зарплаты", "include_without_salary"),
        ("Формат работы", "work_formats"),
        ("Резюме", "resume_id"),
        ("Предпочтения", "additional_preferences"),
    )
    rows = [
        [
            InlineKeyboardButton(
                text="Изменить: %s" % label,
                callback_data="edit:%s:%s" % (profile_id, field),
            )
        ]
        for label, field in edit_rows
    ]
    action = "pause" if is_active else "resume"
    action_label = "Пауза" if is_active else "Возобновить"
    rows.extend(
        (
            [
                InlineKeyboardButton(
                    text=action_label, callback_data="%s:%s" % (action, profile_id)
                ),
                InlineKeyboardButton(text="Копировать", callback_data="copy:%s" % profile_id),
            ],
            [InlineKeyboardButton(text="Удалить", callback_data="archive:%s" % profile_id)],
        )
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def profiles_keyboard(profiles):
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=profile.name, callback_data="profile:%s" % profile.id
                )
            ]
            for profile in profiles
        ]
    )


def archive_confirmation_keyboard(profile_id):
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Да, удалить", callback_data="archive_confirm:%s" % profile_id
                ),
                InlineKeyboardButton(text="Отмена", callback_data="profile:%s" % profile_id),
            ]
        ]
    )


class SettingsController:
    """Small transport-neutral callback controller, easy to exercise in tests."""

    def __init__(self, editor, profiles_repository=None):
        self._editor = editor
        self._profiles = profiles_repository
        self._pending_fields = {}

    async def begin_edit(self, user_id, profile_id, field):
        draft = await self._editor.begin_edit(user_id, profile_id, field)
        self._pending_fields[(user_id, str(profile_id))] = (
            field,
            draft.draft_version,
        )
        return SettingsResult(
            "Введите новое значение. Текущий черновик можно сохранить или отменить.",
            draft_version=draft.draft_version,
        )

    async def submit_value(self, user_id, profile_id, value):
        key = (user_id, str(profile_id))
        pending = self._pending_fields.get(key)
        if pending is None:
            return SettingsResult("Сначала выберите поле для редактирования.", stale=True)
        field, draft_version = pending
        try:
            draft = await self._editor.update(
                user_id, profile_id, field, value, draft_version
            )
        except ValueError:
            return SettingsResult(
                "Проверьте значение и попробуйте ещё раз. Черновик сохранён без изменений.",
                draft_version=draft_version,
            )
        except DraftUnavailable:
            self._pending_fields.pop(key, None)
            return SettingsResult("Черновик устарел. Открыта текущая версия профиля.", True)
        self._pending_fields[key] = (field, draft.draft_version)
        return SettingsResult(
            "Изменение принято. Нажмите «Сохранить», чтобы создать новую версию.",
            draft_version=draft.draft_version,
        )

    async def save(self, user_id, profile_id, draft_version):
        draft = await self._editor.draft(user_id, profile_id)
        if draft is None or draft.draft_version != draft_version:
            return await self.stale_view(user_id, profile_id)
        try:
            await self._editor.confirm_draft(user_id, profile_id, draft_version)
        except DraftUnavailable:
            return await self.stale_view(user_id, profile_id)
        self._pending_fields.pop((user_id, str(profile_id)), None)
        return SettingsResult("Настройки сохранены: создана новая версия профиля.")

    async def cancel(self, user_id, profile_id, draft_version):
        draft = await self._editor.draft(user_id, profile_id)
        if draft is None or draft.draft_version != draft_version:
            return await self.stale_view(user_id, profile_id)
        try:
            await self._editor.cancel_draft(user_id, profile_id, draft_version)
        except DraftUnavailable:
            return await self.stale_view(user_id, profile_id)
        self._pending_fields.pop((user_id, str(profile_id)), None)
        return SettingsResult("Изменения отменены.")

    async def pause(self, user_id, profile_id):
        await self._profiles.set_active(user_id, profile_id, False)
        return SettingsResult("Поиск по профилю приостановлен.")

    async def resume(self, user_id, profile_id):
        try:
            await self._profiles.set_active(user_id, profile_id, True)
        except ProfileLimitReached:
            return SettingsResult("Нельзя возобновить: достигнут лимит активных профилей.")
        return SettingsResult("Поиск по профилю возобновлён.")

    async def copy(self, user_id, profile_id):
        try:
            await self._profiles.copy(user_id, profile_id)
        except ProfileLimitReached:
            return SettingsResult("Нельзя скопировать: достигнут лимит профилей.")
        return SettingsResult("Создана копия профиля.")

    async def archive(self, user_id, profile_id):
        await self._profiles.archive(user_id, profile_id)
        return SettingsResult("Профиль удалён из активных настроек.")

    async def profiles_text(self, user_id):
        profiles = await self._profiles.list_profiles(user_id)
        if not profiles:
            return "Профили поиска пока не созданы."
        lines = ["Настройки поиска:"]
        for profile in profiles:
            state = "работает" if profile.is_active else "пауза"
            lines.append(
                "• %s — %s, изменён %s"
                % (profile.name, state, self._format_time(profile.updated_at))
            )
        return "\n".join(lines)

    async def profile_view(self, user_id, profile_id, refresh_draft=False):
        """Render every active setting, optionally renewing a live draft lease."""

        profile, version, resume = await self._profiles.profile_details(user_id, profile_id)
        if refresh_draft:
            draft = await self._editor.touch_draft(user_id, profile_id)
        else:
            draft = await self._editor.draft(user_id, profile_id)
        lines = [
            profile.name,
            "Статус: %s" % ("работает" if profile.is_active else "пауза"),
            "Версия: %s" % version.version,
            "Изменено: %s" % self._format_time(profile.updated_at),
            "Запросы: %s" % self._join(version.queries),
            "Должности: %s" % self._join(version.target_titles),
            "Регион: %s" % version.hh_area_name,
            "Зарплата: %s ₽"
            % (version.minimum_salary_rub if version.minimum_salary_rub else "не указана"),
            "Без зарплаты: %s" % ("да" if version.include_without_salary else "нет"),
            "Формат работы: %s" % self._join(version.work_formats),
            "Резюме: %s" % resume.title,
            "Предпочтения: %s" % (version.additional_preferences or "—"),
        ]
        if draft is not None:
            lines.append("Черновик %s: несохранённые изменения восстановлены." % draft.draft_version)
            markup = draft_actions_keyboard(profile_id, draft.draft_version)
            draft_version = draft.draft_version
        else:
            markup = profile_actions_keyboard(profile_id, profile.is_active)
            draft_version = None
        return SettingsResult(
            "\n".join(lines), draft_version=draft_version, markup=markup
        )

    async def stale_view(self, user_id, profile_id):
        """Read current state only; stale callback payloads must not mutate it."""

        if self._profiles is None:
            return SettingsResult("Черновик устарел. Показана текущая версия профиля.", True)
        view = await self.profile_view(user_id, profile_id)
        return SettingsResult(
            "Черновик устарел. Показана текущая версия профиля.\n\n" + view.text,
            True,
            markup=view.markup,
        )

    @staticmethod
    def _join(values):
        return ", ".join(values or ()) or "—"

    @staticmethod
    def _format_time(value):
        return value.strftime("%Y-%m-%d %H:%M UTC") if value is not None else "—"


def register_settings_handlers(router: Router, controller: SettingsController) -> None:
    """Attach non-legacy menu handlers after tenant middleware has injected user_id."""

    @router.message(Command("settings"))
    @router.message(F.text == "⚙️ Настройки поиска")
    async def settings(message: Message, user_id) -> None:
        profiles = await controller._profiles.list_profiles(user_id)
        await message.answer(
            await controller.profiles_text(user_id),
            reply_markup=profiles_keyboard(profiles) if profiles else None,
        )

    @router.message(PendingProfileEdit(controller), F.text)
    async def draft_value(message: Message, user_id) -> None:
        matching = [
            profile_id
            for candidate_user_id, profile_id in controller._pending_fields
            if candidate_user_id == user_id
        ]
        if len(matching) != 1:
            return
        result = await controller.submit_value(user_id, matching[0], message.text or "")
        markup = None
        if result.draft_version is not None:
            markup = draft_actions_keyboard(matching[0], result.draft_version)
        await message.answer(result.text, reply_markup=markup)

    @router.callback_query(F.data.startswith("profile:"))
    async def open_profile(callback: CallbackQuery, user_id) -> None:
        profile_id = (callback.data or "").split(":", 1)[1]
        try:
            result = await controller.profile_view(user_id, profile_id, refresh_draft=True)
        except (PermissionError, ValueError):
            result = SettingsResult("Профиль недоступен. Показаны текущие настройки.", True)
        await callback.answer()
        if callback.message is not None:
            await callback.message.answer(result.text, reply_markup=result.markup)

    @router.callback_query(F.data.startswith("edit:"))
    async def edit(callback: CallbackQuery, user_id) -> None:
        parts = (callback.data or "").split(":", 2)
        if len(parts) != 3:
            await callback.answer("Некорректное действие", show_alert=True)
            return
        try:
            result = await controller.begin_edit(user_id, parts[1], parts[2])
        except (PermissionError, ValueError):
            result = SettingsResult("Профиль или поле недоступны.", True)
        await callback.answer()
        if callback.message is not None:
            await callback.message.answer(result.text, reply_markup=result.markup)

    @router.callback_query(F.data.startswith("save:"))
    async def save(callback: CallbackQuery, user_id) -> None:
        parts = (callback.data or "").split(":", 2)
        try:
            result = await controller.save(user_id, parts[1], int(parts[2]))
        except (IndexError, ValueError, PermissionError):
            result = SettingsResult("Черновик устарел. Показаны текущие настройки.", True)
        await callback.answer()
        if callback.message is not None:
            await callback.message.answer(result.text, reply_markup=result.markup)

    @router.callback_query(F.data.startswith("cancel:"))
    async def cancel(callback: CallbackQuery, user_id) -> None:
        parts = (callback.data or "").split(":", 2)
        try:
            result = await controller.cancel(user_id, parts[1], int(parts[2]))
        except (IndexError, ValueError, PermissionError):
            result = SettingsResult("Черновик устарел. Показаны текущие настройки.", True)
        await callback.answer()
        if callback.message is not None:
            await callback.message.answer(result.text, reply_markup=result.markup)

    @router.callback_query(F.data.startswith("archive:"))
    async def archive_request(callback: CallbackQuery, user_id) -> None:
        profile_id = (callback.data or "").split(":", 1)[1]
        try:
            await controller._profiles.profile(user_id, profile_id)
            text = "Удалить профиль? История вакансий и версий будет сохранена."
            markup = archive_confirmation_keyboard(profile_id)
        except (PermissionError, ValueError):
            text = "Профиль недоступен."
            markup = None
        await callback.answer()
        if callback.message is not None:
            await callback.message.answer(text, reply_markup=markup)

    _register_profile_action(router, controller, "archive_confirm", "archive")
    for action in ("pause", "resume", "copy"):
        _register_profile_action(router, controller, action)


def _register_profile_action(router, controller, callback_action, method=None):
    method = method or callback_action

    async def handler(callback: CallbackQuery, user_id):
        profile_id = (callback.data or "").split(":", 1)[1]
        try:
            result = await getattr(controller, method)(user_id, profile_id)
        except (PermissionError, ValueError):
            result = SettingsResult("Профиль недоступен.", True)
        await callback.answer()
        if callback.message is not None:
            await callback.message.answer(result.text)

    router.callback_query.register(handler, F.data.startswith(callback_action + ":"))
