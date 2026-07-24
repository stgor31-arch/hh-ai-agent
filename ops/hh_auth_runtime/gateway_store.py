"""One-time display-token registry shared by orchestrator and gateway."""

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone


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


class InMemoryGatewayRegistry:
    """Injectable test/local registry with production-equivalent semantics."""

    def __init__(self, grant_factory=None):
        self._records = {}
        self._grant_factory = grant_factory or (lambda: secrets.token_urlsafe(32))

    async def register(self, runtime_id, access_token, target, expires_at):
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

    async def revoke(self, runtime_id):
        record = self._records.get(runtime_id)
        if record is not None:
            record.revoked = True
            record.grant_hash = ""

    async def is_revoked(self, runtime_id):
        record = self._records.get(runtime_id)
        return record is None or record.revoked

    async def reap(self, now):
        current = _utc(now)
        for record in self._records.values():
            if record.expires_at <= current:
                record.revoked = True
                record.grant_hash = ""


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
  'revoked', '0')
redis.call('EXPIRE', key, ARGV[3])
return 'ok'
"""

    def __init__(self, redis, prefix="hh:display:"):
        self._redis = redis
        self._prefix = prefix

    def _key(self, runtime_id):
        return self._prefix + runtime_id

    async def register(self, runtime_id, access_token, target, expires_at):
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

    async def revoke(self, runtime_id):
        key = self._key(runtime_id)
        if await self._redis.exists(key):
            await self._redis.hset(
                key, mapping={"revoked": "1", "grant_hash": ""}
            )

    async def is_revoked(self, runtime_id):
        value = await self._redis.hget(self._key(runtime_id), "revoked")
        return value in (None, b"1", "1")

    async def reap(self, now):
        del now
        return None
