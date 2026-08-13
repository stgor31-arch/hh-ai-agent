"""Production polling entrypoint for the composed Telegram service."""

import asyncio
import logging

from app.bot.factory import create_bot, create_dispatcher
from app.observability import configure_logging
from app.workers.readiness import mark_service_ready


logger = logging.getLogger(__name__)


async def main():
    configure_logging()
    bot = create_bot()
    dispatcher = create_dispatcher()

    async def signal_ready(**_kwargs):
        from app.config import get_settings
        from app.db import engine
        from app.workers.heartbeats import start_worker_heartbeat
        from redis.asyncio import Redis
        from sqlalchemy import text

        settings = get_settings()
        await bot.get_me()
        if settings.environment == "production":
            async with engine.connect() as connection:
                await connection.execute(text("SELECT 1"))
        heartbeat_context = {
            "redis": Redis.from_url(settings.redis_url),
        }
        await start_worker_heartbeat(heartbeat_context, "bot")
        dispatcher["heartbeat_context"] = heartbeat_context
        mark_service_ready("bot")

    async def stop_heartbeat(**_kwargs):
        from app.workers.cleanup import cleanup_owned
        from app.workers.heartbeats import stop_worker_heartbeat

        heartbeat_context = dispatcher.pop("heartbeat_context", None)
        if heartbeat_context is not None:
            await cleanup_owned(
                lambda: stop_worker_heartbeat(heartbeat_context),
                heartbeat_context["redis"].aclose,
            )

    dispatcher.startup.register(signal_ready)
    dispatcher.shutdown.register(stop_heartbeat)
    primary_error = None
    primary_traceback = None
    try:
        await dispatcher.start_polling(bot, close_bot_session=False)
    except BaseException as exc:
        primary_error = exc
        primary_traceback = exc.__traceback__
    try:
        await bot.session.close()
    except BaseException as exc:
        logger.error(
            "Telegram Bot session cleanup failed: %s",
            type(exc).__name__,
        )
        if primary_error is None:
            raise
    if primary_error is not None:
        raise primary_error.with_traceback(primary_traceback)


if __name__ == "__main__":
    asyncio.run(main())
