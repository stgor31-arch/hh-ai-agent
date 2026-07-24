"""One-time display-token registry shared by orchestrator and gateway."""

import hashlib
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone

from app.hh_runtime_ids import require_runtime_id


class GatewayTokenUnavailable(Exception):
    pass


class GatewayTokenReplay(GatewayTokenUnavailable):
    pass


class GatewayTokenExpired(GatewayTokenUnavailable):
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

    def __init__(self, grant_factory=None):
        self._records = {}
        self._grant_factory = grant_factory or (lambda: secrets.token_urlsafe(32))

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
        return grant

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
        return record.target

    async def acquire_connection(self, runtime_id, grant, lease_id, now):
        target = await self.authorize(runtime_id, grant, now)
        record = self._records[runtime_id]
        if record.lease_id:
            raise GatewayTokenUnavailable("display connection already active")
        record.lease_id = lease_id
        return target

    async def validate_connection(self, runtime_id, grant, lease_id, now):
        target = await self.authorize(runtime_id, grant, now)
        if self._records[runtime_id].lease_id != lease_id:
            raise GatewayTokenExpired("display connection unavailable")
        return target

    async def release_connection(self, runtime_id, lease_id):
        record = self._records.get(runtime_id)
        if record is not None and record.lease_id == lease_id:
            record.lease_id = ""

    async def revoke(self, runtime_id):
        record = self._records.get(runtime_id)
        if record is not None:
            record.revoked = True
            record.grant_hash = ""
            record.lease_id = ""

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


class RedisGatewayRegistry:
    """Atomic Redis-backed registry used by separately deployed services."""

    _REDEEM_SCRIPT = """
local key = KEYS[1]
if redis.call('EXISTS', key) == 0 then return {err='expired'} end
if redis.call('HGET', key, 'revoked') == '1' then return {err='expired'} end
if redis.call('HGET', key, 'redeemed') == '1' then return {err='replay'} end
if redis.call('HGET', key, 'access_hash') ~= ARGV[1] then return {err='unavailable'} end
redis.call('HSET', key, 'redeemed', '1', 'grant_hash', ARGV[2])
return 'ok'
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
  'lease_id', '')
redis.call('EXPIRE', key, ARGV[3])
return 'ok'
"""
    _ACQUIRE_SCRIPT = """
local key = KEYS[1]
if redis.call('EXISTS', key) == 0 then return {err='expired'} end
if redis.call('HGET', key, 'revoked') == '1' then return {err='expired'} end
if redis.call('HGET', key, 'redeemed') ~= '1' then return {err='expired'} end
if redis.call('HGET', key, 'grant_hash') ~= ARGV[1] then return {err='expired'} end
if redis.call('HGET', key, 'lease_id') ~= '' then return {err='leased'} end
redis.call('HSET', key, 'lease_id', ARGV[2])
return redis.call('HGET', key, 'target')
"""
    _VALIDATE_SCRIPT = """
local key = KEYS[1]
if redis.call('EXISTS', key) == 0 then return {err='expired'} end
if redis.call('HGET', key, 'revoked') == '1' then return {err='expired'} end
if redis.call('HGET', key, 'grant_hash') ~= ARGV[1] then return {err='expired'} end
if redis.call('HGET', key, 'lease_id') ~= ARGV[2] then return {err='expired'} end
return redis.call('HGET', key, 'target')
"""
    _RELEASE_SCRIPT = """
local key = KEYS[1]
if redis.call('EXISTS', key) == 0 then return 0 end
if redis.call('HGET', key, 'lease_id') == ARGV[1] then
  redis.call('HSET', key, 'lease_id', '')
  return 1
end
return 0
"""
    _REVOKE_SCRIPT = """
local key = KEYS[1]
if redis.call('EXISTS', key) == 0 then return 0 end
redis.call('HSET', key, 'revoked', '1', 'grant_hash', '', 'lease_id', '')
return redis.call('TTL', key)
"""

    def __init__(self, redis, prefix="hh:display:"):
        self._redis = redis
        self._prefix = prefix

    def _key(self, runtime_id):
        return self._prefix + runtime_id

    async def register(self, runtime_id, access_token, target, expires_at):
        require_runtime_id(runtime_id)
        validate_display_target(runtime_id, target)
        ttl = int((_utc(expires_at) - datetime.now(timezone.utc)).total_seconds())
        if ttl <= 0:
            raise ValueError("display session is already expired")
        key = self._key(runtime_id)
        try:
            await self._redis.eval(
                self._REGISTER_SCRIPT,
                1,
                key,
                _hash(access_token),
                target,
                ttl,
            )
        except Exception as exc:
            raise ValueError("runtime already registered") from exc

    async def redeem(self, runtime_id, access_token, now):
        del now
        grant = secrets.token_urlsafe(32)
        try:
            await self._redis.eval(
                self._REDEEM_SCRIPT,
                1,
                self._key(runtime_id),
                _hash(access_token),
                _hash(grant),
            )
        except Exception as exc:
            message = str(exc)
            if "replay" in message:
                raise GatewayTokenReplay("display token already redeemed") from exc
            if "expired" in message:
                raise GatewayTokenExpired("display session unavailable") from exc
            raise GatewayTokenUnavailable("display token unavailable") from exc
        return grant

    async def authorize(self, runtime_id, grant, now):
        del now
        record = await self._redis.hgetall(self._key(runtime_id))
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
        return normalized["target"]

    async def acquire_connection(self, runtime_id, grant, lease_id, now):
        del now
        try:
            value = await self._redis.eval(
                self._ACQUIRE_SCRIPT,
                1,
                self._key(runtime_id),
                _hash(grant),
                lease_id,
            )
        except Exception as exc:
            if "leased" in str(exc):
                raise GatewayTokenUnavailable(
                    "display connection already active"
                ) from exc
            raise GatewayTokenExpired("display session unavailable") from exc
        return value.decode() if isinstance(value, bytes) else value

    async def validate_connection(self, runtime_id, grant, lease_id, now):
        del now
        try:
            value = await self._redis.eval(
                self._VALIDATE_SCRIPT,
                1,
                self._key(runtime_id),
                _hash(grant),
                lease_id,
            )
        except Exception as exc:
            raise GatewayTokenExpired("display session unavailable") from exc
        return value.decode() if isinstance(value, bytes) else value

    async def release_connection(self, runtime_id, lease_id):
        await self._redis.eval(
            self._RELEASE_SCRIPT, 1, self._key(runtime_id), lease_id
        )

    async def revoke(self, runtime_id):
        await self._redis.eval(self._REVOKE_SCRIPT, 1, self._key(runtime_id))

    async def is_revoked(self, runtime_id):
        value = await self._redis.hget(self._key(runtime_id), "revoked")
        return value in (None, b"1", "1")

    async def reap(self, now):
        del now
        return None
