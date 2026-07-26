import asyncio
import base64
import json
import os
import uuid
from datetime import timedelta
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest
import pytest_asyncio
from sqlalchemy import select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.security as security
from app.enums import UserState
from app.models import AuditEvent, Base, HHLoginToken, User
from app.security import hash_token
from app.services.hh_sessions import HHSessions, LoginTokenUnavailable


def _test_database_url():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.fail("TEST_DATABASE_URL is required for HH token tests", pytrace=False)
    if not url.startswith("postgresql"):
        pytest.fail("TEST_DATABASE_URL must target PostgreSQL", pytrace=False)
    if not (make_url(url).database or "").endswith("_test"):
        pytest.fail("TEST_DATABASE_URL must name a database ending in _test", pytrace=False)
    return url


@pytest_asyncio.fixture
async def hh_session_factory(monkeypatch):
    schema = "task6_token_%s" % uuid.uuid4().hex
    database_url = _test_database_url()
    bootstrap = create_async_engine(database_url)
    async with bootstrap.begin() as connection:
        await connection.execute(text('CREATE SCHEMA "%s"' % schema))
    engine = create_async_engine(
        database_url,
        connect_args={"server_settings": {"search_path": schema}},
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    key = base64.urlsafe_b64encode(b"t" * 32).decode().rstrip("=")
    identity_key = base64.urlsafe_b64encode(b"i" * 32).decode().rstrip("=")
    monkeypatch.setattr(
        security,
        "get_settings",
        lambda: SimpleNamespace(
            session_encryption_keys="v1:%s" % key,
            session_encryption_active_version="v1",
            hh_identity_hmac_keys="v1:%s" % identity_key,
            hh_identity_hmac_active_version="v1",
        ),
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield factory
    finally:
        await engine.dispose()
        async with bootstrap.begin() as connection:
            await connection.execute(text('DROP SCHEMA "%s" CASCADE' % schema))
        await bootstrap.dispose()


@pytest_asyncio.fixture
async def hh_sessions(hh_session_factory):
    async with hh_session_factory() as session:
        async with session.begin():
            user = User(telegram_id=61101, state=UserState.HH_PENDING)
            other = User(telegram_id=61102, state=UserState.READY)
            session.add_all([user, other])
        user_id, other_user_id = user.id, other.id
    yield (
        HHSessions(
            hh_session_factory,
            public_base_url="https://accounts.example.test",
        ),
        user_id,
        other_user_id,
    )


@pytest.mark.asyncio
async def test_login_token_is_hashed_single_use_and_expires(
    hh_sessions, hh_session_factory
):
    service, user_id, _ = hh_sessions

    link = await service.issue_login_link(user_id)
    raw_token = urlparse(link).fragment.removeprefix("token=")

    async with hh_session_factory() as session:
        stored = await session.scalar(
            select(HHLoginToken).where(HHLoginToken.user_id == user_id)
        )
        audits = list(
            await session.scalars(
                select(AuditEvent).where(AuditEvent.user_id == user_id)
            )
        )
    assert stored.token_hash == hash_token(raw_token)
    assert raw_token not in stored.token_hash
    assert raw_token not in json.dumps(
        [{"event": row.event_type, "details": row.details} for row in audits]
    )

    assert await service.consume_login_token(raw_token) == user_id
    with pytest.raises(LoginTokenUnavailable):
        await service.consume_login_token(raw_token)

    expiring_link = await service.issue_login_link(user_id)
    expiring_token = urlparse(expiring_link).fragment.removeprefix("token=")
    async with hh_session_factory() as session:
        async with session.begin():
            await session.execute(
                text(
                    """
                    UPDATE hh_login_tokens
                    SET expires_at = clock_timestamp() - interval '1 second'
                    WHERE token_hash = :token_hash
                    """
                ),
                {"token_hash": hash_token(expiring_token)},
            )
    with pytest.raises(LoginTokenUnavailable):
        await service.consume_login_token(expiring_token)


@pytest.mark.asyncio
async def test_login_token_consumption_is_atomic_under_race(hh_sessions):
    service, user_id, _ = hh_sessions
    link = await service.issue_login_link(user_id)
    raw_token = urlparse(link).fragment.removeprefix("token=")

    results = await asyncio.gather(
        service.consume_login_token(raw_token),
        service.consume_login_token(raw_token),
        return_exceptions=True,
    )

    assert results.count(user_id) == 1
    assert sum(isinstance(result, LoginTokenUnavailable) for result in results) == 1


@pytest.mark.asyncio
async def test_login_link_is_tenant_bound_and_uses_exact_fifteen_minute_ttl(
    hh_sessions, hh_session_factory
):
    service, user_id, other_user_id = hh_sessions

    link = await service.issue_login_link(user_id)
    raw_token = urlparse(link).fragment.removeprefix("token=")

    async with hh_session_factory() as session:
        row = await session.scalar(
            select(HHLoginToken).where(
                HHLoginToken.token_hash == hash_token(raw_token)
            )
        )
        ttl = row.expires_at - row.created_at

    assert link.startswith("https://accounts.example.test/hh/auth#token=")
    assert row.user_id == user_id
    assert timedelta(minutes=14, seconds=59) <= ttl <= timedelta(minutes=15, seconds=1)
    assert await service.consume_login_token(raw_token) != other_user_id


@pytest.mark.asyncio
async def test_token_issue_rejects_unknown_or_non_uuid_tenant(
    hh_sessions, hh_session_factory
):
    service, _, _ = hh_sessions

    with pytest.raises(LoginTokenUnavailable):
        await service.issue_login_link(uuid.uuid4())
    with pytest.raises(ValueError):
        await service.issue_login_link("telegram-123")
    async with hh_session_factory() as session:
        async with session.begin():
            terms_pending = User(
                telegram_id=61103,
                state=UserState.TERMS_PENDING,
            )
            session.add(terms_pending)
        terms_pending_id = terms_pending.id
    with pytest.raises(LoginTokenUnavailable):
        await service.issue_login_link(terms_pending_id)


@pytest.mark.asyncio
async def test_token_cannot_be_consumed_after_owner_is_suspended(
    hh_sessions, hh_session_factory
):
    service, user_id, _ = hh_sessions
    raw_token = urlparse(
        await service.issue_login_link(user_id)
    ).fragment.removeprefix("token=")
    async with hh_session_factory() as session:
        async with session.begin():
            await session.execute(
                update(User)
                .where(User.id == user_id)
                .values(state=UserState.SUSPENDED)
            )

    with pytest.raises(LoginTokenUnavailable):
        await service.consume_login_token(raw_token)


def test_login_links_require_an_absolute_https_public_origin():
    with pytest.raises(ValueError):
        HHSessions(object(), public_base_url="http://accounts.example.test")
    with pytest.raises(ValueError):
        HHSessions(
            object(),
            public_base_url="https://user:pass@accounts.example.test/path",
        )
