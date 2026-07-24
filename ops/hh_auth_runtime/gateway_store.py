"""One-time display-token registry shared by orchestrator and gateway."""

import asyncio
import hashlib
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from app.hh_runtime_ids import require_runtime_id


class GatewayTokenUnavailable(Exception):
    pass


class GatewayTokenReplay(GatewayTokenUnavailable):
    pass


class GatewayTokenExpired(GatewayTokenUnavailable):
    pass


class GatewayLeaseActive(GatewayTokenUnavailable):
    pass


def _hash(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _utc(value):
    if value.tzinfo is None:
        raise ValueError("timestamps must be timezone-aware")
    return value.astimezone(timezone.utc)


@dataclass
class _GatewayRecord:
    access_hash: str
    target: str
    expires_at: datetime
    redeemed: bool = False
    grant_hash: str = ""
    revoked: bool = False
    lease_id: str = ""
    lease_until: datetime = None


@dataclass(frozen=True)
class GatewayGrant:
    grant: str
    expires_at: datetime


@dataclass(frozen=True)
class GatewayAuthorization:
    target: str
    expires_at: datetime


_DISPLAY_TARGET = re.compile(
    r"ws://browser-(runtime-[A-Za-z0-9_]{1,96}):6080/"
    r"websockify\?token=[A-Za-z0-9_-]{1,256}"
)


def validate_display_target(runtime_id, target):
    """Prevent the public gateway from becoming a proxy to its control plane."""

    require_runtime_id(runtime_id)
    match = _DISPLAY_TARGET.fullmatch(target) if isinstance(target, str) else None
    if match is None or match.group(1) != runtime_id:
        raise ValueError("invalid display target")
    return target


class InMemoryGatewayRegistry:
    """Injectable test/local registry with production-equivalent semantics."""

    def __init__(self, grant_factory=None, lease_seconds=3):
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        self._records = {}
        self._grant_factory = grant_factory or (lambda: secrets.token_urlsafe(32))
        self._lease_seconds = lease_seconds

    async def register(self, runtime_id, access_token, target, expires_at):
        require_runtime_id(runtime_id)
        validate_display_target(runtime_id, target)
        if runtime_id in self._records:
            raise ValueError("runtime already registered")
        self._records[runtime_id] = _GatewayRecord(
            access_hash=_hash(access_token),
            target=target,
            expires_at=_utc(expires_at),
        )

    async def redeem(self, runtime_id, access_token, now):
        record = self._records.get(runtime_id)
        current = _utc(now)
        if record is None or record.revoked or record.expires_at <= current:
            raise GatewayTokenExpired("display session unavailable")
        if record.redeemed:
            raise GatewayTokenReplay("display token already redeemed")
        if not secrets.compare_digest(record.access_hash, _hash(access_token)):
            raise GatewayTokenUnavailable("display token unavailable")
        grant = self._grant_factory()
        record.redeemed = True
        record.grant_hash = _hash(grant)
        return GatewayGrant(grant=grant, expires_at=record.expires_at)

    async def authorize(self, runtime_id, grant, now):
        record = self._records.get(runtime_id)
        current = _utc(now)
        if (
            record is None
            or record.revoked
            or not record.redeemed
            or record.expires_at <= current
            or not secrets.compare_digest(record.grant_hash, _hash(grant))
        ):
            raise GatewayTokenExpired("display session unavailable")
        return GatewayAuthorization(
            target=validate_display_target(runtime_id, record.target),
            expires_at=record.expires_at,
        )

    async def acquire_connection(self, runtime_id, grant, lease_id, now):
        authorization = await self.authorize(runtime_id, grant, now)
        record = self._records[runtime_id]
        current = _utc(now)
        if (
            record.lease_id
            and record.lease_until is not None
            and record.lease_until > current
        ):
            raise GatewayLeaseActive("display connection already active")
        record.lease_id = lease_id
        record.lease_until = current + timedelta(seconds=self._lease_seconds)
        return authorization

    async def renew_connection(self, runtime_id, grant, lease_id, now):
        authorization = await self.authorize(runtime_id, grant, now)
        current = _utc(now)
        record = self._records[runtime_id]
        if (
            record.lease_id != lease_id
            or record.lease_until is None
            or record.lease_until <= current
        ):
            raise GatewayTokenExpired("display connection unavailable")
        record.lease_until = current + timedelta(seconds=self._lease_seconds)
        return authorization

    async def validate_connection(self, runtime_id, grant, lease_id, now):
        return await self.renew_connection(runtime_id, grant, lease_id, now)

    async def release_connection(self, runtime_id, lease_id):
        record = self._records.get(runtime_id)
        if record is not None and record.lease_id == lease_id:
            record.lease_id = ""
            record.lease_until = None

    async def revoke(self, runtime_id):
        record = self._records.get(runtime_id)
        if record is not None:
            record.revoked = True
            record.grant_hash = ""
            record.lease_id = ""
            record.lease_until = None

    async def is_revoked(self, runtime_id):
        record = self._records.get(runtime_id)
        return record is None or record.revoked

    async def reap(self, now):
        current = _utc(now)
        for record in self._records.values():
            if record.expires_at <= current:
                record.revoked = True
                record.grant_hash = ""
                record.lease_id = ""
                record.lease_until = None

    async def health(self):
        return True


class RedisGatewayRegistry:
    """Atomic Redis-backed registry used by separately deployed services."""

    _REDEEM_SCRIPT = """
local key = KEYS[1]
if redis.call('EXISTS', key) == 0 then return {err='expired'} end
if redis.call('HGET', key, 'revoked') == '1' then return {err='expired'} end
if redis.call('HGET', key, 'redeemed') == '1' then return {err='replay'} end
if redis.call('HGET', key, 'access_hash') ~= ARGV[1] then return {err='unavailable'} end
redis.call('HSET', key, 'redeemed', '1', 'grant_hash', ARGV[2])
return redis.call('HGET', key, 'expires_at')
"""
    _REGISTER_SCRIPT = """
local key = KEYS[1]
if redis.call('EXISTS', key) ~= 0 then return {err='exists'} end
redis.call('HSET', key,
  'access_hash', ARGV[1],
  'target', ARGV[2],
  'redeemed', '0',
  'grant_hash', '',
  'revoked', '0',
  'lease_id', '',
  'lease_until', '0',
  'expires_at', ARGV[4])
redis.call('EXPIRE', key, ARGV[3])
return 'ok'
"""
    _ACQUIRE_SCRIPT = """
local key = KEYS[1]
if redis.call('EXISTS', key) == 0 then return {err='expired'} end
if redis.call('HGET', key, 'revoked') == '1' then return {err='expired'} end
if redis.call('HGET', key, 'redeemed') ~= '1' then return {err='expired'} end
if redis.call('HGET', key, 'grant_hash') ~= ARGV[1] then return {err='expired'} end
local lease_id = redis.call('HGET', key, 'lease_id')
local lease_until = tonumber(redis.call('HGET', key, 'lease_until') or '0')
if lease_id ~= '' and lease_until > tonumber(ARGV[3]) then return {err='leased'} end
redis.call('HSET', key, 'lease_id', ARGV[2], 'lease_until', ARGV[4])
return {redis.call('HGET', key, 'target'), redis.call('HGET', key, 'expires_at')}
"""
    _RENEW_SCRIPT = """
local key = KEYS[1]
if redis.call('EXISTS', key) == 0 then return {err='expired'} end
if redis.call('HGET', key, 'revoked') == '1' then return {err='expired'} end
if redis.call('HGET', key, 'grant_hash') ~= ARGV[1] then return {err='expired'} end
if redis.call('HGET', key, 'lease_id') ~= ARGV[2] then return {err='expired'} end
if tonumber(redis.call('HGET', key, 'lease_until') or '0') <= tonumber(ARGV[3]) then return {err='expired'} end
redis.call('HSET', key, 'lease_until', ARGV[4])
return {redis.call('HGET', key, 'target'), redis.call('HGET', key, 'expires_at')}
"""
    _RELEASE_SCRIPT = """
local key = KEYS[1]
if redis.call('EXISTS', key) == 0 then return 0 end
if redis.call('HGET', key, 'lease_id') == ARGV[1] then
  redis.call('HSET', key, 'lease_id', '', 'lease_until', '0')
  return 1
end
return 0
"""
    _REVOKE_SCRIPT = """
local key = KEYS[1]
if redis.call('EXISTS', key) == 0 then return 0 end
redis.call('HSET', key, 'revoked', '1', 'grant_hash', '', 'lease_id', '', 'lease_until', '0')
return redis.call('TTL', key)
"""

    def __init__(
        self,
        redis,
        prefix="hh:display:",
        lease_seconds=3,
        operation_timeout=1.0,
    ):
        if lease_seconds <= 0 or operation_timeout <= 0:
            raise ValueError("gateway registry timeouts must be positive")
        self._redis = redis
        self._prefix = prefix
        self._lease_seconds = lease_seconds
        self._operation_timeout = operation_timeout

    def _key(self, runtime_id):
        return self._prefix + runtime_id

    async def _call(self, awaitable):
        return await asyncio.wait_for(awaitable, timeout=self._operation_timeout)

    @staticmethod
    def _authorization(runtime_id, value):
        if not isinstance(value, (list, tuple)) or len(value) != 2:
            raise GatewayTokenExpired("display session unavailable")
        target = value[0].decode() if isinstance(value[0], bytes) else value[0]
        expires = value[1].decode() if isinstance(value[1], bytes) else value[1]
        validate_display_target(runtime_id, target)
        try:
            expires_at = datetime.fromtimestamp(float(expires), timezone.utc)
        except (TypeError, ValueError, OverflowError) as exc:
            raise GatewayTokenExpired("display session unavailable") from exc
        return GatewayAuthorization(target=target, expires_at=expires_at)

    async def register(self, runtime_id, access_token, target, expires_at):
        require_runtime_id(runtime_id)
        validate_display_target(runtime_id, target)
        ttl = int((_utc(expires_at) - datetime.now(timezone.utc)).total_seconds())
        if ttl <= 0:
            raise ValueError("display session is already expired")
        key = self._key(runtime_id)
        try:
            await self._call(
                self._redis.eval(
                    self._REGISTER_SCRIPT,
                    1,
                    key,
                    _hash(access_token),
                    target,
                    ttl,
                    str(int(_utc(expires_at).timestamp())),
                )
            )
        except Exception as exc:
            raise ValueError("runtime already registered") from exc

    async def redeem(self, runtime_id, access_token, now):
        del now
        grant = secrets.token_urlsafe(32)
        try:
            expires = await self._call(
                self._redis.eval(
                    self._REDEEM_SCRIPT,
                    1,
                    self._key(runtime_id),
                    _hash(access_token),
                    _hash(grant),
                )
            )
        except Exception as exc:
            message = str(exc)
            if "replay" in message:
                raise GatewayTokenReplay("display token already redeemed") from exc
            if "expired" in message:
                raise GatewayTokenExpired("display session unavailable") from exc
            raise GatewayTokenUnavailable("display token unavailable") from exc
        if isinstance(expires, bytes):
            expires = expires.decode()
        return GatewayGrant(
            grant=grant,
            expires_at=datetime.fromtimestamp(float(expires), timezone.utc),
        )

    async def authorize(self, runtime_id, grant, now):
        del now
        record = await self._call(self._redis.hgetall(self._key(runtime_id)))
        normalized = {
            (key.decode() if isinstance(key, bytes) else key): (
                value.decode() if isinstance(value, bytes) else value
            )
            for key, value in record.items()
        }
        if (
            not normalized
            or normalized.get("revoked") == "1"
            or normalized.get("redeemed") != "1"
            or not secrets.compare_digest(
                normalized.get("grant_hash", ""), _hash(grant)
            )
        ):
            raise GatewayTokenExpired("display session unavailable")
        validate_display_target(runtime_id, normalized["target"])
        return GatewayAuthorization(
            target=normalized["target"],
            expires_at=datetime.fromtimestamp(
                float(normalized["expires_at"]), timezone.utc
            ),
        )

    async def acquire_connection(self, runtime_id, grant, lease_id, now):
        try:
            current = _utc(now)
            value = await self._call(
                self._redis.eval(
                    self._ACQUIRE_SCRIPT,
                    1,
                    self._key(runtime_id),
                    _hash(grant),
                    lease_id,
                    str(current.timestamp()),
                    str(current.timestamp() + self._lease_seconds),
                )
            )
        except Exception as exc:
            if "leased" in str(exc):
                raise GatewayLeaseActive(
                    "display connection already active"
                ) from exc
            raise GatewayTokenExpired("display session unavailable") from exc
        return self._authorization(runtime_id, value)

    async def renew_connection(self, runtime_id, grant, lease_id, now):
        try:
            current = _utc(now)
            value = await self._call(
                self._redis.eval(
                    self._RENEW_SCRIPT,
                    1,
                    self._key(runtime_id),
                    _hash(grant),
                    lease_id,
                    str(current.timestamp()),
                    str(current.timestamp() + self._lease_seconds),
                )
            )
        except Exception as exc:
            raise GatewayTokenExpired("display session unavailable") from exc
        return self._authorization(runtime_id, value)

    async def validate_connection(self, runtime_id, grant, lease_id, now):
        return await self.renew_connection(runtime_id, grant, lease_id, now)

    async def release_connection(self, runtime_id, lease_id):
        await self._call(
            self._redis.eval(
                self._RELEASE_SCRIPT, 1, self._key(runtime_id), lease_id
            )
        )

    async def revoke(self, runtime_id):
        await self._call(
            self._redis.eval(self._REVOKE_SCRIPT, 1, self._key(runtime_id))
        )

    async def is_revoked(self, runtime_id):
        value = await self._call(
            self._redis.hget(self._key(runtime_id), "revoked")
        )
        return value in (None, b"1", "1")

    async def reap(self, now):
        del now
        return None

    async def health(self):
        return bool(await self._call(self._redis.ping()))
