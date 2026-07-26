"""Privileged runtime orchestrator with durable destroy reconciliation."""

import asyncio
import fcntl
import os
import secrets
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from app.security import canonical_https_origin

from .engine import RuntimeEndpoints, RuntimeLaunchRequest


def _utc(value):
    if value.tzinfo is None:
        raise ValueError("timestamps must be timezone-aware")
    return value.astimezone(timezone.utc)


@dataclass(frozen=True)
class OrchestratorHandle:
    runtime_id: str
    display_url: str


@dataclass(frozen=True)
class RuntimeRow:
    runtime_id: str
    expires_at: datetime
    status: str
    attempts: int
    last_error: str


class RuntimeLedger:
    """SQLite WAL outbox surviving orchestrator restarts."""

    def __init__(self, path):
        self._lock_fd = None
        if str(path) != ":memory:":
            lock_path = str(path) + ".worker.lock"
            self._lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(
                    self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB
                )
            except BlockingIOError as exc:
                os.close(self._lock_fd)
                self._lock_fd = None
                raise RuntimeError(
                    "orchestrator ledger already has an active worker"
                ) from exc
        self._connection = sqlite3.connect(path, timeout=5)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA busy_timeout=5000")
        self._connection.execute("PRAGMA journal_mode=WAL")
        self._connection.execute(
            """
            CREATE TABLE IF NOT EXISTS runtimes (
                runtime_id TEXT PRIMARY KEY,
                expires_at TEXT NOT NULL,
                status TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT ''
            )
            """
        )
        self._connection.commit()

    def close(self):
        self._connection.close()
        if self._lock_fd is not None:
            fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
            os.close(self._lock_fd)
            self._lock_fd = None

    def add(self, runtime_id, expires_at):
        self._connection.execute(
            "INSERT INTO runtimes(runtime_id, expires_at, status) VALUES (?, ?, 'active')",
            (runtime_id, _utc(expires_at).isoformat()),
        )
        self._connection.commit()

    def mark_pending(self, runtime_id):
        self._connection.execute(
            "UPDATE runtimes SET status='destroy_pending' "
            "WHERE runtime_id=? AND status!='destroyed'",
            (runtime_id,),
        )
        self._connection.commit()

    def acknowledge(self, runtime_id):
        self._connection.execute(
            "UPDATE runtimes SET status='destroyed', last_error='' WHERE runtime_id=?",
            (runtime_id,),
        )
        self._connection.commit()

    def fail(self, runtime_id, error):
        self._connection.execute(
            "UPDATE runtimes SET status='destroy_pending', attempts=attempts+1, "
            "last_error=? WHERE runtime_id=?",
            (str(error)[:500], runtime_id),
        )
        self._connection.commit()

    def due(self, now, limit=100):
        current = _utc(now).isoformat()
        rows = self._connection.execute(
            """
            SELECT * FROM runtimes
            WHERE status='destroy_pending'
               OR (status='active' AND expires_at <= ?)
            ORDER BY expires_at, runtime_id
            LIMIT ?
            """,
            (current, limit),
        ).fetchall()
        return [self._row(row) for row in rows]

    def get(self, runtime_id):
        row = self._connection.execute(
            "SELECT * FROM runtimes WHERE runtime_id=?", (runtime_id,)
        ).fetchone()
        return self._row(row) if row else None

    def health(self):
        return self._connection.execute("SELECT 1").fetchone()[0] == 1

    @staticmethod
    def _row(row):
        return RuntimeRow(
            runtime_id=row["runtime_id"],
            expires_at=datetime.fromisoformat(row["expires_at"]),
            status=row["status"],
            attempts=row["attempts"],
            last_error=row["last_error"],
        )


class InMemoryRuntimeEngine:
    def __init__(self):
        self.launched = []
        self.destroyed = []
        self.fail_destroy_once = set()

    async def launch(self, request):
        self.launched.append(request.runtime_id)
        return RuntimeEndpoints(
            display_target=(
                "ws://browser-%s:6080/websockify?token=internal"
                % request.runtime_id
            ),
            display_token="internal",
        )

    async def snapshot(self, runtime_id):
        return {
            "current_url": "https://hh.ru/applicant/resumes",
            "visible_markers": ["applicant-account", "applicant-resumes"],
            "storage_state": {"cookies": [], "origins": []},
            "account_identity": "synthetic-applicant",
        }

    async def destroy(self, runtime_id):
        if runtime_id in self.fail_destroy_once:
            self.fail_destroy_once.remove(runtime_id)
            raise RuntimeError("injected destroy failure")
        self.destroyed.append(runtime_id)

    async def health(self):
        return True


class PrivilegedOrchestrator:
    """Own Docker lifecycle; the application receives metadata only."""

    def __init__(
        self,
        engine,
        gateway_registry,
        ledger,
        *,
        public_display_origin,
        runtime_id_factory=None,
        access_token_factory=None,
        max_ttl=timedelta(minutes=15),
        gateway_timeout=1.0,
    ):
        if gateway_timeout <= 0:
            raise ValueError("gateway_timeout must be positive")
        self._engine = engine
        self._gateway = gateway_registry
        self._ledger = ledger
        self._display_origin = canonical_https_origin(public_display_origin)
        self._runtime_id_factory = runtime_id_factory or (
            lambda: "runtime-" + secrets.token_urlsafe(18).replace("-", "_")
        )
        self._access_token_factory = access_token_factory or (
            lambda: secrets.token_urlsafe(32)
        )
        self._max_ttl = max_ttl
        self._gateway_timeout = gateway_timeout

    async def _gateway_call(self, awaitable):
        return await asyncio.wait_for(
            awaitable, timeout=self._gateway_timeout
        )

    async def create(
        self,
        *,
        authorization_session_id,
        user_id,
        generation,
        expires_at,
        now=None,
    ):
        uuid.UUID(str(authorization_session_id))
        uuid.UUID(str(user_id))
        if not isinstance(generation, int) or generation <= 0:
            raise ValueError("generation must be positive")
        current = _utc(now or datetime.now(timezone.utc))
        expiry = _utc(expires_at)
        if not (current < expiry <= current + self._max_ttl):
            raise ValueError("runtime expiry is outside the hard TTL")
        runtime_id = self._runtime_id_factory()
        access_token = self._access_token_factory()
        self._ledger.add(runtime_id, expiry)
        try:
            endpoints = await self._engine.launch(
                RuntimeLaunchRequest(runtime_id=runtime_id, expires_at=expiry)
            )
            await self._gateway_call(
                self._gateway.register(
                    runtime_id, access_token, endpoints.display_target, expiry
                )
            )
        except Exception:
            self._ledger.mark_pending(runtime_id)
            await self._cleanup(runtime_id)
            raise
        return OrchestratorHandle(
            runtime_id=runtime_id,
            display_url=(
                "%s/session/%s#access=%s"
                % (self._display_origin, runtime_id, access_token)
            ),
        )

    async def snapshot(self, runtime_id, *, now=None):
        row = self._ledger.get(runtime_id)
        current = _utc(now or datetime.now(timezone.utc))
        if row is None or row.status != "active" or row.expires_at <= current:
            if row is not None:
                self._ledger.mark_pending(runtime_id)
                await self._cleanup(runtime_id)
            raise KeyError("runtime unavailable")
        return await self._engine.snapshot(runtime_id)

    async def destroy(self, runtime_id):
        if self._ledger.get(runtime_id) is None:
            return False
        self._ledger.mark_pending(runtime_id)
        return await self._cleanup(runtime_id)

    async def _cleanup(self, runtime_id):
        errors = []
        try:
            await self._gateway_call(self._gateway.revoke(runtime_id))
        except Exception as exc:
            errors.append("gateway revoke: %s" % exc)
        try:
            await self._engine.destroy(runtime_id)
        except Exception as exc:
            errors.append("engine destroy: %s" % exc)
        if errors:
            self._ledger.fail(runtime_id, "; ".join(errors))
            return False
        self._ledger.acknowledge(runtime_id)
        return True

    async def reap(self, *, now=None, limit=100):
        current = _utc(now or datetime.now(timezone.utc))
        try:
            await self._gateway_call(self._gateway.reap(current))
        except Exception:
            pass
        due = self._ledger.due(current, limit)
        destroyed = 0
        for row in due:
            self._ledger.mark_pending(row.runtime_id)
            if await self._cleanup(row.runtime_id):
                destroyed += 1
        return {
            "due": len(due),
            "destroyed": destroyed,
            "pending": len(due) - destroyed,
        }

    async def health(self):
        if not self._ledger.health():
            return False
        gateway, engine = await asyncio.gather(
            self._gateway_call(self._gateway.health()),
            self._engine.health(),
            return_exceptions=True,
        )
        return gateway is True and engine is True
