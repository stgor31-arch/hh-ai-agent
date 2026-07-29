"""Emit a short-lived service heartbeat without exposing runtime details."""

import asyncio
import os
import re
import sys

from redis.asyncio import Redis


_SERVICE = re.compile(r"[a-z][a-z0-9-]{0,31}$")


async def main():
    if len(sys.argv) != 2 or _SERVICE.fullmatch(sys.argv[1]) is None:
        raise SystemExit("usage: python -m ops.heartbeat <service-name>")
    redis = Redis.from_url(os.environ["REDIS_URL"])
    try:
        while True:
            await redis.set("heartbeat:%s" % sys.argv[1], "ok", ex=30)
            await asyncio.sleep(10)
    finally:
        await redis.aclose()


if __name__ == "__main__":
    asyncio.run(main())
