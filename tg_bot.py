import asyncio
import html

from aiogram import Bot, Dispatcher, F
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiogram.filters import Command

import database
from config import TG_BOT_TOKEN, TG_USER_ID


TELEGRAM_MESSAGE_LIMIT = 4096

bot = Bot(token=TG_BOT_TOKEN)
dp = Dispatcher()


def _escape_limited(value: str, limit: int) -> str:
    """Escapes a value without splitting HTML entities at the Telegram limit."""
    escaped_parts = []
    used = 0
    truncated = False
    text = str(value or "")
    for character in text:
        escaped = html.escape(character, quote=True)
        if used + len(escaped) > limit:
            truncated = True
            break
        escaped_parts.append(escaped)
        used += len(escaped)
    if truncated and used + 1 <= limit:
        escaped_parts.append("…")
    return "".join(escaped_parts)


def _split_escaped_text(value: str, limit: int) -> list[str]:
    """Returns independently valid escaped chunks, each no longer than limit."""
    if limit <= 0:
        raise ValueError("Telegram message limit must be positive")

    chunks: list[str] = []
    current: list[str] = []
    used = 0
    for character in str(value or ""):
        escaped = html.escape(character, quote=True)
        if current and used + len(escaped) > limit:
            chunks.append("".join(current))
            current = []
            used = 0
        current.append(escaped)
        used += len(escaped)
    if current or not chunks:
        chunks.append("".join(current))
    return chunks


def approval_keyboard(job_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(
                text="✅ Отправить отклик", callback_data=f"vacancy:approve:{job_id}"
            ),
            InlineKeyboardButton(
                text="❌ Пропустить", callback_data=f"vacancy:reject:{job_id}"
            ),
        ]]
    )


def build_vacancy_card(record: database.VacancyRecord) -> tuple[str, InlineKeyboardMarkup]:
    """Builds the bounded HTML card that asks the owner for a vacancy decision."""
    title = _escape_limited(record.title, 500) or "Без названия"
    employer = _escape_limited(record.employer, 350) or "Не указан"
    salary = _escape_limited(record.salary_text, 350) or "Не указана"
    location = _escape_limited(record.location, 300) or "Не указано"
    description = _escape_limited(record.description, 700) or "Не указано"
    relevance = _escape_limited(record.relevance, 800) or "Не указано"
    url = _escape_limited(record.url, 350)

    text = (
        "<b>Новая вакансия</b>\n\n"
        f"<b>{title}</b>\n"
        f"🏢 {employer}\n"
        f"💰 {salary}\n"
        f"📍 {location}\n\n"
        f"<b>Описание:</b>\n{description}\n\n"
        f"<b>Почему подходит:</b>\n{relevance}\n\n"
        f"<a href=\"{url}\">Открыть вакансию на HH.ru</a>"
    )
    return text[:TELEGRAM_MESSAGE_LIMIT], approval_keyboard(str(record.job_id))


def _cover_letter_messages(cover_letter: str) -> list[str]:
    heading = "<b>Сопроводительное письмо:</b>\n"
    chunks = _split_escaped_text(cover_letter, TELEGRAM_MESSAGE_LIMIT - len(heading))
    return [heading + chunks[0], *chunks[1:]]


def _telegram_is_configured() -> bool:
    return TG_BOT_TOKEN not in {"your_bot_token_here", "YOUR_BOT_TOKEN_HERE"} and TG_USER_ID not in {
        "your_telegram_id_here",
        "YOUR_USER_ID_HERE",
    }


async def send_vacancy_for_approval(record: database.VacancyRecord) -> None:
    """Sends a pending vacancy and records the Telegram card after delivery."""
    if not _telegram_is_configured():
        print("ОШИБКА: Не настроен Telegram. Карточка вакансии не отправлена.")
        return

    card, markup = build_vacancy_card(record)
    existing_message = database.get_telegram_message(record.job_id)
    if existing_message is not None:
        chat_id, message_id = existing_message
        await bot.edit_message_reply_markup(chat_id=chat_id, message_id=message_id, reply_markup=markup)
        database.set_delivery_cursor(record.job_id, -2)
        return
    cover_messages = _cover_letter_messages(record.cover_letter)
    combined = f"{card}\n\n{cover_messages[0]}"
    send_cover_separately = len(cover_messages) != 1 or len(combined) > TELEGRAM_MESSAGE_LIMIT

    if not send_cover_separately:
        card_message = await bot.send_message(
            chat_id=TG_USER_ID,
            text=combined,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
    else:
        cursor = database.get_delivery_cursor(record.job_id)
        for index, cover_message in enumerate(cover_messages[cursor:], start=cursor):
            await bot.send_message(chat_id=TG_USER_ID, text=cover_message, parse_mode="HTML")
            database.set_delivery_cursor(record.job_id, index + 1)
        card_message = await bot.send_message(
            chat_id=TG_USER_ID,
            text=card,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
    database.set_telegram_message(
        record.job_id, str(card_message.chat.id), card_message.message_id
    )
    database.set_delivery_cursor(record.job_id, -1)
    await bot.edit_message_reply_markup(
        chat_id=card_message.chat.id, message_id=card_message.message_id, reply_markup=markup
    )
    database.set_delivery_cursor(record.job_id, -2)


def _decision_card(record: database.VacancyRecord, decision_status: str = None) -> str:
    card, _ = build_vacancy_card(record)
    status = "✅ <b>Одобрено</b>" if decision_status == "approved" or record.status in {"approved", "submitted", "submitting"} else "❌ <b>Пропущено</b>"
    return f"{status}\n\n{card}"


async def _sync_decision_card(record: database.VacancyRecord, message=None, chat_id=None, message_id=None, decision_status=None) -> None:
    text = _decision_card(record, decision_status)
    if message is not None:
        await message.edit_text(text, parse_mode="HTML", disable_web_page_preview=True, reply_markup=None)
        return
    await bot.edit_message_text(
        chat_id=chat_id, message_id=message_id, text=text,
        parse_mode="HTML", disable_web_page_preview=True, reply_markup=None,
    )


async def retry_pending_telegram_sync() -> None:
    """Repair committed Telegram decisions whose UI update previously failed."""
    for record, decision_status, chat_id, message_id in database.list_telegram_status_pending():
        try:
            await _sync_decision_card(record, chat_id=chat_id, message_id=message_id, decision_status=decision_status)
        except Exception:
            continue
        database.clear_telegram_status_pending(record.job_id)


@dp.callback_query(F.data.startswith("vacancy:"))
async def handle_vacancy_decision(callback: CallbackQuery):
    """Applies a single owner-authorized decision to a pending vacancy."""
    if str(callback.from_user.id) != str(TG_USER_ID):
        await callback.answer("Нет доступа", show_alert=True)
        return

    parts = (callback.data or "").split(":", 2)
    decision = (
        {"approve": "approved", "reject": "rejected"}.get(parts[1])
        if len(parts) == 3 and parts[0] == "vacancy"
        else None
    )
    if decision is None:
        await callback.answer("Решение уже обработано", show_alert=True)
        return

    changed = database.record_decision(parts[2], decision)
    record = database.get_vacancy(parts[2])
    if not changed:
        if record is not None and callback.message is not None and database.has_telegram_status_pending(record.job_id):
            try:
                await _sync_decision_card(record, message=callback.message)
            except Exception:
                await callback.answer("Решение уже обработано", show_alert=True)
                return
            database.clear_telegram_status_pending(record.job_id)
        await callback.answer("Решение уже обработано", show_alert=True)
        return

    await callback.answer(
        "Отклик поставлен в очередь" if decision == "approved" else "Вакансия пропущена"
    )
    if record is not None and callback.message is not None:
        chat_id = getattr(getattr(callback.message, "chat", None), "id", TG_USER_ID)
        message_id = getattr(callback.message, "message_id", None)
        if message_id is not None:
            database.mark_telegram_status_pending(record.job_id, record.status, chat_id, message_id)
        try:
            await _sync_decision_card(record, message=callback.message)
        except Exception:
            return
        database.clear_telegram_status_pending(record.job_id)


async def send_notification(text: str):
    """Отправляет уведомление пользователю."""
    if TG_BOT_TOKEN == "your_bot_token_here" or TG_USER_ID == "your_telegram_id_here":
        print("ОШИБКА: Не настроен Telegram. Уведомление:")
        print(text)
        return
        
    await bot.send_message(chat_id=TG_USER_ID, text=text, parse_mode="HTML")


async def validate_telegram_delivery() -> None:
    """Verify both token and owner chat before HH automation can start."""
    try:
        me = await bot.get_me()
        chat = await bot.get_chat(TG_USER_ID)
    except Exception as exc:
        raise RuntimeError("Telegram bot or authorized chat is unreachable") from exc
    if me is None or chat is None or str(chat.id) != str(TG_USER_ID):
        raise RuntimeError("Telegram bot or authorized chat is unreachable")

@dp.message(Command("start"))
async def cmd_start(message: Message):
    if str(message.from_user.id) == TG_USER_ID:
        await message.answer("Привет! Я ваш ИИ-агент для поиска работы на HH.ru. Я буду присылать сюда уведомления.")
    else:
        await message.answer(f"Извините, у вас нет доступа к этому боту.\nВаш ID: <code>{message.from_user.id}</code>\nСкопируйте его и пропишите в файл .env как TG_USER_ID, после чего перезапустите скрипт.")

captcha_event = asyncio.Event()
captcha_solution = ""

async def send_captcha_request(filepath: str, text: str):
    """Отправляет фото капчи пользователю."""
    if TG_BOT_TOKEN == "your_bot_token_here" or TG_USER_ID == "your_telegram_id_here":
        print("ОШИБКА: Не настроен Telegram. Капча сохранена в", filepath)
        return
        
    try:
        from aiogram.types import FSInputFile
        photo = FSInputFile(filepath)
        captcha_event.clear() # Блокируем процесс
        await bot.send_photo(chat_id=TG_USER_ID, photo=photo, caption=text, parse_mode="HTML")
    except Exception as e:
        print(f"Ошибка при отправке капчи в TG: {e}")

@dp.message()
async def handle_text(message: Message):
    """Принимает текст капчи от пользователя."""
    if str(message.from_user.id) != TG_USER_ID:
        return
        
    global captcha_solution
    if not captcha_event.is_set():
        captcha_solution = message.text.strip()
        captcha_event.set()
        await message.answer("✅ Код принят, пробую ввести...")

async def start_bot():
    """Запускает бота (long-polling)"""
    print("Запуск Telegram-бота...")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(start_bot())
