"""Worker event-loop heartbeat lifecycle."""

import asyncio
import logging


logger = logging.getLogger(__name__)


class EventLoopHeartbeat:
    def __init__(
        self,
        redis,
        service_name,
        *,
        interval_seconds=10,
        ttl_seconds=30,
    ):
        self.redis = redis
        self.service_name = service_name
        self.interval_seconds = interval_seconds
        self.ttl_seconds = ttl_seconds
        self._task = None
        self._stopped = False

    @property
    def key(self):
        return "heartbeat:%s" % self.service_name

    async def start(self):
        if self._task is not None:
            return
        self._stopped = False
        try:
            await self._refresh()
        except Exception as exc:
            error_type = type(exc).__name__
            logger.error(
                "heartbeat initial refresh failed: %s",
                error_type,
                extra={"service": self.service_name},
            )
            raise RuntimeError(
                "heartbeat initial refresh failed: %s" % error_type
            ) from None
        self._task = asyncio.create_task(
            self._run(),
            name="event-loop-heartbeat:%s" % self.service_name,
        )

    async def stop(self):
        if self._stopped:
            return
        self._stopped = True
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        try:
            await self.redis.delete(self.key)
        except asyncio.CancelledError:
            logger.error(
                "heartbeat cleanup failed: CancelledError",
                extra={"service": self.service_name},
            )
            raise
        except Exception as exc:
            logger.error(
                "heartbeat cleanup failed: %s",
                type(exc).__name__,
                extra={"service": self.service_name},
            )

    async def _refresh(self):
        await self.redis.set(self.key, "ok", ex=self.ttl_seconds, nx=False)

    async def _run(self):
        try:
            while True:
                await asyncio.sleep(self.interval_seconds)
                await self._refresh()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(
                "heartbeat refresh failed: %s",
                type(exc).__name__,
                extra={"service": self.service_name},
            )


async def start_worker_heartbeat(ctx, service_name):
    """Start a heartbeat acknowledged by the worker's own event loop."""

    heartbeat = EventLoopHeartbeat(ctx["redis"], service_name)
    await heartbeat.start()
    ctx["_event_loop_heartbeat"] = heartbeat


async def stop_worker_heartbeat(ctx):
    heartbeat = ctx.pop("_event_loop_heartbeat", None)
    if heartbeat is not None:
        await heartbeat.stop()
