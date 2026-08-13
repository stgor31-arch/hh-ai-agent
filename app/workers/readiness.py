"""Runtime readiness markers consumed by the heartbeat supervisor."""

import os
from pathlib import Path
import re
from sqlalchemy import text


_SERVICE_NAME = re.compile(r"[a-z][a-z0-9-]{0,31}$")


def mark_service_ready(service_name):
    """Atomically publish readiness only after dependency startup succeeds."""

    if _SERVICE_NAME.fullmatch(service_name) is None:
        raise ValueError("invalid service readiness name")
    directory = Path(os.environ.get("READY_DIR", "/tmp/service-ready"))
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = directory / (".%s.%s" % (service_name, os.getpid()))
    final = directory / ("%s.ready" % service_name)
    temporary.write_text("ready\n", encoding="ascii")
    temporary.chmod(0o400)
    os.replace(str(temporary), str(final))


async def verify_database_ready(session_factory):
    """Require a real database round trip before production readiness."""

    async with session_factory() as session:
        await session.execute(text("SELECT 1"))
