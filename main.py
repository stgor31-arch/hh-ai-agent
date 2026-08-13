import asyncio
import html
import os
import time
from datetime import datetime
from urllib.parse import urlsplit, urlunsplit

import aiohttp
import database
from config import (
    HH_SUBMISSIONS_ENABLED,
    OLLAMA_MODEL,
    OLLAMA_URL,
    SEARCH_INTERVAL_SECONDS,
    TG_BOT_TOKEN,
    TG_USER_ID,
)
from hh_client import HHClient
from playwright.async_api import async_playwright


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


async def validate_telegram_delivery() -> None:
    from tg_bot import validate_telegram_delivery as validate_delivery

    await validate_delivery()


async def retry_pending_telegram_sync() -> None:
    from tg_bot import retry_pending_telegram_sync as retry_sync

    await retry_sync()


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


def _ollama_tags_url() -> str:
    parsed = urlsplit(OLLAMA_URL)
    if not parsed.scheme or not parsed.netloc:
        raise RuntimeError("Ollama URL is not configured")
    return urlunsplit((parsed.scheme, parsed.netloc, "/api/tags", "", ""))


def _configured_model_is_available(data) -> bool:
    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, list):
        return False

    for model in models:
        name = model.get("name") if isinstance(model, dict) else None
        if not isinstance(name, str):
            continue
        if name == OLLAMA_MODEL or name.split(":", 1)[0] == OLLAMA_MODEL:
            return True
    return False


async def validate_runtime_dependencies() -> None:
    """Prove the configured Ollama model and Chromium are usable before startup."""
    try:
        timeout = aiohttp.ClientTimeout(total=5)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(_ollama_tags_url()) as response:
                if response.status != 200:
                    raise RuntimeError("Ollama model list is unavailable")
                data = await response.json()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        raise RuntimeError("Ollama is unavailable or not ready") from exc

    if not _configured_model_is_available(data):
        raise RuntimeError("Configured Ollama model is not available")

    playwright = None
    browser = None
    try:
        playwright = await async_playwright().start()
        browser = await playwright.chromium.launch(headless=True)
        await browser.close()
        browser = None
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        raise RuntimeError("Chromium is unavailable or cannot launch") from exc
    finally:
        if browser is not None:
            try:
                await browser.close()
            except Exception:
                pass
        if playwright is not None:
            try:
                await playwright.stop()
            except Exception:
                pass


async def search_loop(client: HHClient) -> None:
    """Collect suitable vacancies and send cards; never submit an HH response."""
    while True:
        from tg_bot import set_runtime_status

        try:
            await retry_pending_telegram_sync()
        except Exception:
            print("Telegram status sync will retry shortly.")
        try:
            await client.collect_vacancies(send_vacancy_for_approval)
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            next_search = datetime.fromtimestamp(
                time.time() + SEARCH_INTERVAL_SECONDS
            ).strftime("%Y-%m-%d %H:%M:%S")
            set_runtime_status(last_search_at=now, next_search_at=next_search, last_error="")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            set_runtime_status(last_error=str(exc)[:300])
            print("Vacancy collection failed; the next search will retry.")
        await asyncio.sleep(SEARCH_INTERVAL_SECONDS)


async def submission_loop(client: HHClient) -> None:
    """Submit only records explicitly approved by the Telegram owner."""
    while True:
        try:
            pending_notifications = database.list_pending_notifications()
        except Exception:
            pending_notifications = []
        for job_id, text in pending_notifications:
            try:
                await send_notification(text)
            except Exception:
                continue
            database.clear_pending_notification(job_id)
        if not HH_SUBMISSIONS_ENABLED:
            await asyncio.sleep(2)
            continue
        try:
            approved_records = database.list_approved_vacancies()
        except Exception:
            print("Approved vacancy queue is unavailable; retrying shortly.")
            approved_records = []

        for record in approved_records:
            try:
                submitted = await client.process_approved(record.job_id)
                if submitted:
                    success_text = f"✅ Отклик отправлен: {html.escape(record.title)}"
                    try:
                        await send_notification(success_text)
                    except Exception:
                        pass
                    else:
                        try:
                            database.clear_pending_notification(record.job_id)
                        except Exception:
                            pass
            except asyncio.CancelledError:
                raise
            except Exception:
                failure_text = "❌ Не удалось отправить отклик: " f"{html.escape(record.title)}"
                try:
                    await send_notification(failure_text)
                except Exception:
                    database.queue_notification(record.job_id, failure_text)
                else:
                    try:
                        database.clear_pending_notification(record.job_id)
                    except Exception:
                        pass
        await asyncio.sleep(2)


async def main() -> None:
    """Start the approval-only workflow and close every session on shutdown."""
    validate_startup()
    await validate_runtime_dependencies()
    await validate_telegram_delivery()
    global bot
    from tg_bot import bot as telegram_bot

    bot = telegram_bot
    database.init_db()
    print("Database initialized.")
    from tg_bot import set_runtime_status
    set_runtime_status(started_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))

    client = HHClient()
    tasks = []
    try:
        await client.start()
        if not await client.login_if_needed():
            print("HH authorization was not completed. Shutting down.")
            return

        await client.reconcile_interrupted_submissions()
        database.retry_connection_closed_submissions()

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


async def run_selected_mode(*, legacy_runner=None, multi_user_runner=None) -> str:
    """Select the pilot runtime explicitly while preserving the rollback path."""

    mode = os.getenv("APP_MODE", "legacy").strip().lower()
    if mode not in {"legacy", "multi_user"}:
        raise RuntimeError("APP_MODE must be either legacy or multi_user")
    if mode == "legacy":
        runner = legacy_runner or main
        print("Starting legacy single-owner mode. Set APP_MODE=multi_user for the VPS service.")
    else:
        if multi_user_runner is None:
            from ops.run_bot import main as multi_user_runner
        runner = multi_user_runner
        print("Starting multi-user service mode; legacy rollback remains available.")
    await runner()
    return mode


if __name__ == "__main__":
    try:
        asyncio.run(run_selected_mode())
    except KeyboardInterrupt:
        print("Shutdown requested.")
