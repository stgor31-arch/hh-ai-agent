"""Telegram keyboards used by the closed onboarding flow."""

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton
from aiogram.utils.keyboard import ReplyKeyboardBuilder


def consent_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Принять условия и политику",
                    callback_data="onboarding:accept_consent",
                )
            ]
        ]
    )


def main_menu():
    builder = ReplyKeyboardBuilder()
    builder.add(KeyboardButton(text="📊 Статус"))
    builder.add(KeyboardButton(text="⚙️ Настройки поиска"))
    builder.add(KeyboardButton(text="💳 Подписка"))
    builder.add(KeyboardButton(text="❓ Помощь"))
    builder.adjust(2, 2)
    return builder.as_markup(resize_keyboard=True)
