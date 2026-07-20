import asyncio
import html

import database
from config import SEARCH_INTERVAL_SECONDS, TG_BOT_TOKEN, TG_USER_ID
from hh_client import HHClient


_TELEGRAM_TOKEN_PLACEHOLDERS = {"YOUR_BOT_TOKEN_HERE", "your_bot_token_here"}
_TELEGRAM_USER_ID_PLACEHOLDERS = {
    "YOUR_USER_ID_HERE",
    "your_telegram_id_here",
}
bot = None


async def send_vacancy_for_approval(record) -> None:
    """Load the Telegram client only after configuration validation."""
    from tg_bot import send_vacancy_for_approval as deliver_vacancy_card

    await deliver_vacancy_card(record)


async def send_notification(message: str) -> None:
    """Load the Telegram client only after configuration validation."""
    from tg_bot import send_notification as deliver_notification

    await deliver_notification(message)


async def start_bot() -> None:
    """Start Telegram polling after configuration validation."""
    from tg_bot import start_bot as run_bot

    await run_bot()


def validate_startup() -> None:
    """Reject placeholder Telegram settings before opening the HH browser."""
    token = str(TG_BOT_TOKEN or "").strip()
    token_id, separator, token_secret = token.partition(":")
    if (
        token in _TELEGRAM_TOKEN_PLACEHOLDERS
        or not separator
        or not token_id.isdigit()
        or not token_secret
    ):
        raise RuntimeError("Telegram bot token is not configured")

    user_id = str(TG_USER_ID or "").strip()
    if user_id in _TELEGRAM_USER_ID_PLACEHOLDERS or not user_id.isdigit() or int(user_id) <= 0:
        raise RuntimeError("Telegram user ID is not configured")


async def search_loop(client: HHClient) -> None:
    """Collect suitable vacancies and send cards; never submit an HH response."""
    while True:
        try:
            await client.collect_vacancies(send_vacancy_for_approval)
        except asyncio.CancelledError:
            raise
        except Exception:
            print("Vacancy collection failed; the next search will retry.")
        await asyncio.sleep(SEARCH_INTERVAL_SECONDS)


async def submission_loop(client: HHClient) -> None:
    """Submit only records explicitly approved by the Telegram owner."""
    while True:
        try:
            approved_records = database.list_approved_vacancies()
        except Exception:
            print("Approved vacancy queue is unavailable; retrying shortly.")
            approved_records = []

        for record in approved_records:
            try:
                submitted = await client.process_approved(record.job_id)
                if submitted:
                    await send_notification(
                        f"✅ Отклик отправлен: {html.escape(record.title)}"
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                try:
                    await send_notification(
                        "❌ Не удалось отправить отклик: "
                        f"{html.escape(record.title)}"
                    )
                except Exception:
                    print("Could not deliver the submission-failure notification.")
        await asyncio.sleep(2)


async def main() -> None:
    """Start the approval-only workflow and close every session on shutdown."""
    validate_startup()
    global bot
    from tg_bot import bot as telegram_bot

    bot = telegram_bot
    database.init_db()
    print("Database initialized.")

    client = HHClient()
    tasks = []
    try:
        await client.start()
        if not await client.login_if_needed():
            print("HH authorization was not completed. Shutting down.")
            return

        await send_notification("🤖 ИИ-агент запущен: вакансии ждут подтверждения в Telegram.")
        tasks = [
            asyncio.create_task(start_bot()),
            asyncio.create_task(search_loop(client)),
            asyncio.create_task(submission_loop(client)),
        ]
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        try:
            await client.stop()
        finally:
            session = getattr(bot, "session", None)
            if session is not None:
                try:
                    await session.close()
                except Exception:
                    print("Could not close the Telegram session cleanly.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("Shutdown requested.")
