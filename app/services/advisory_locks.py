"""Shared PostgreSQL advisory locks for identity and external side effects.

Every transaction that needs more than one lock class must move only forward:

1. identity-pseudonym advisory locks, in signed-key order;
2. per-user external-boundary session advisory locks, in signed-key order;
3. ``HHAuthorizationSession`` rows, in primary-key order;
4. ``User`` rows, in primary-key order;
5. ``HHAccount`` rows, in primary-key order;
6. trial, vacancy, notification, profile, and audit rows.

A path that does not need an earlier class may start later in the list.  It
must never acquire an earlier class after a later one.  Session-level locks are
held on a pinned physical connection and explicitly released before that
connection can return to the pool.
"""

import asyncio
import hashlib
import uuid
from contextlib import asynccontextmanager

from sqlalchemy import func, select


_EXTERNAL_USER_LOCK_DOMAIN = b"hh-ai-agent:external-user-boundary:v1:"


def _signed_bigint(value):
    return value if value < 2**63 else value - 2**64


def external_user_lock_key(user_id):
    """Return a domain-separated signed advisory key for one internal user."""

    if not isinstance(user_id, uuid.UUID):
        raise TypeError("user_id must be an internal UUID")
    digest = hashlib.sha256(
        _EXTERNAL_USER_LOCK_DOMAIN + user_id.bytes
    ).digest()
    return _signed_bigint(int.from_bytes(digest[:8], "big"))


def _factory_engine(session_factory):
    bind = getattr(session_factory, "kw", {}).get("bind")
    if bind is None or not hasattr(bind, "connect"):
        raise RuntimeError(
            "session factory must expose an AsyncEngine bind for session locks"
        )
    return bind


async def _release_or_invalidate(connection, keys):
    try:
        if connection.in_transaction():
            await connection.rollback()
        for key in reversed(keys):
            released = await connection.scalar(
                select(func.pg_advisory_unlock(key))
            )
            if released is not True:
                raise RuntimeError("PostgreSQL session advisory lock was lost")
        await connection.commit()
    except BaseException:
        await connection.invalidate()
        raise


async def _finish_cleanup(connection, keys):
    cleanup = asyncio.create_task(
        _release_or_invalidate(connection, keys)
    )
    try:
        await asyncio.shield(cleanup)
    except asyncio.CancelledError:
        # The cleanup task is shielded so a cancelled delivery cannot return a
        # still-locked physical connection to the pool.
        await cleanup
        raise


@asynccontextmanager
async def _hold_session_lock_groups(session_factory, *ordered_groups):
    engine = _factory_engine(session_factory)
    keys = []
    seen = set()
    for group in ordered_groups:
        for key in sorted(set(group)):
            if key not in seen:
                keys.append(key)
                seen.add(key)

    async with engine.connect() as connection:
        acquired = []
        try:
            for key in keys:
                await connection.execute(
                    select(func.pg_advisory_lock(key))
                )
                acquired.append(key)
            # End the implicit acquisition transaction while retaining the
            # session locks on this pinned physical connection.
            await connection.commit()
            yield connection
        finally:
            if acquired:
                await _finish_cleanup(connection, acquired)


@asynccontextmanager
async def hold_user_external_boundary(
    session_factory,
    user_id,
    *,
    identity_keys=(),
):
    """Linearize one outbound external action against identity quarantine."""

    async with _hold_session_lock_groups(
        session_factory,
        tuple(identity_keys),
        (external_user_lock_key(user_id),),
    ) as connection:
        yield connection


@asynccontextmanager
async def hold_identity_user_boundary(
    session_factory,
    identity_keys,
    user_ids,
):
    """Pin identity then user locks through one durable owner transaction."""

    user_keys = tuple(external_user_lock_key(value) for value in user_ids)
    async with _hold_session_lock_groups(
        session_factory,
        tuple(identity_keys),
        user_keys,
    ) as connection:
        yield connection


# The quarantine name makes the shared linearization contract explicit at its
# most security-sensitive caller while authentication uses the generic name.
hold_identity_quarantine_boundary = hold_identity_user_boundary
