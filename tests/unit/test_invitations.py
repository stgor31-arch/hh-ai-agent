import asyncio
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models import AuditEvent, Base, Invitation, User
from app.repositories.users import InvitationUnavailable, UsersRepository
from app.security import hash_token


def _test_database_url():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is required for invitation PostgreSQL tests")
    return url


@pytest_asyncio.fixture
async def user_repo():
    schema = "task3_%s" % uuid.uuid4().hex
    bootstrap_engine = create_async_engine(_test_database_url())
    async with bootstrap_engine.begin() as connection:
        await connection.execute(text('CREATE SCHEMA "%s"' % schema))
    engine = create_async_engine(
        _test_database_url(), connect_args={"server_settings": {"search_path": schema}}
    )
    async with engine.begin() as connection:
        await connection.run_sync(
            lambda sync_connection: Base.metadata.create_all(
                sync_connection, checkfirst=False
            )
        )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        async with session.begin():
            admin = User(telegram_id=1)
            session.add(admin)
        admin_user_id = admin.id
    try:
        yield UsersRepository(factory, administrator_telegram_ids={1}), factory, admin_user_id
    finally:
        await engine.dispose()
        async with bootstrap_engine.begin() as connection:
            await connection.execute(text('DROP SCHEMA "%s" CASCADE' % schema))
        await bootstrap_engine.dispose()


@pytest.mark.asyncio
async def test_invitation_is_single_use(user_repo):
    repository, _, admin_user_id = user_repo
    token = await repository.create_invitation(
        admin_user_id, datetime.now(timezone.utc) + timedelta(minutes=5)
    )

    first = await repository.redeem_invitation(token, telegram_id=100)

    assert first.telegram_id == 100
    with pytest.raises(InvitationUnavailable):
        await repository.redeem_invitation(token, telegram_id=200)


@pytest.mark.asyncio
async def test_invitation_creation_is_audited_without_raw_token(user_repo):
    repository, factory, admin_user_id = user_repo

    token = await repository.create_invitation(
        admin_user_id, datetime.now(timezone.utc) + timedelta(minutes=5)
    )

    async with factory() as session:
        event = await session.scalar(
            select(AuditEvent).where(
                AuditEvent.event_type == "invitation_created"
            )
        )
    assert event.user_id == admin_user_id
    assert event.actor_user_id == admin_user_id
    assert event.details is None
    assert token not in str(event.__dict__)


@pytest.mark.asyncio
async def test_invitation_persists_only_a_hash_and_audits_redemption(user_repo):
    repository, factory, admin_user_id = user_repo
    token = await repository.create_invitation(
        admin_user_id, datetime.now(timezone.utc) + timedelta(minutes=5)
    )

    user = await repository.redeem_invitation(token, telegram_id=101)

    async with factory() as session:
        invitation = await session.scalar(select(Invitation))
        event = await session.scalar(
            select(AuditEvent).where(
                AuditEvent.event_type == "invitation_redeemed"
            )
        )
    assert invitation.token_hash == hash_token(token)
    assert token not in invitation.token_hash
    assert invitation.redeemed_by_user_id == user.id
    assert event.user_id == user.id
    assert event.event_type == "invitation_redeemed"
    assert token not in str(event.details)


@pytest.mark.asyncio
async def test_concurrent_redemption_authorizes_exactly_one_user(user_repo):
    repository, factory, admin_user_id = user_repo
    token = await repository.create_invitation(
        admin_user_id, datetime.now(timezone.utc) + timedelta(minutes=5)
    )

    results = await asyncio.gather(
        repository.redeem_invitation(token, telegram_id=102),
        repository.redeem_invitation(token, telegram_id=103),
        return_exceptions=True,
    )

    assert sum(isinstance(result, InvitationUnavailable) for result in results) == 1
    assert sum(isinstance(result, User) for result in results) == 1
    async with factory() as session:
        redeemed_users = await session.scalars(
            select(User).where(User.telegram_id.in_([102, 103]))
        )
        redeemed_invitations = await session.scalars(
            select(Invitation).where(Invitation.redeemed_at.is_not(None))
        )
    assert len(list(redeemed_users)) == 1
    assert len(list(redeemed_invitations)) == 1


@pytest.mark.asyncio
async def test_suspended_user_cannot_consume_another_invitation(user_repo):
    repository, factory, admin_user_id = user_repo
    async with factory() as session:
        async with session.begin():
            session.add(User(telegram_id=104, state="suspended"))
    token = await repository.create_invitation(
        admin_user_id, datetime.now(timezone.utc) + timedelta(minutes=5)
    )

    with pytest.raises(InvitationUnavailable):
        await repository.redeem_invitation(token, telegram_id=104)

    async with factory() as session:
        invitation = await session.scalar(
            select(Invitation).where(Invitation.token_hash == hash_token(token))
        )
    assert invitation.redeemed_at is None


@pytest.mark.asyncio
async def test_deleted_user_cannot_consume_another_invitation(user_repo):
    repository, factory, admin_user_id = user_repo
    async with factory() as session:
        async with session.begin():
            session.add(User(telegram_id=105, state="deleted"))
    token = await repository.create_invitation(
        admin_user_id, datetime.now(timezone.utc) + timedelta(minutes=5)
    )

    with pytest.raises(InvitationUnavailable):
        await repository.redeem_invitation(token, telegram_id=105)

    async with factory() as session:
        invitation = await session.scalar(
            select(Invitation).where(Invitation.token_hash == hash_token(token))
        )
    assert invitation.redeemed_at is None


@pytest.mark.asyncio
async def test_invitation_expiring_while_waiting_for_row_lock_is_unavailable(user_repo):
    repository, factory, admin_user_id = user_repo
    token = await repository.create_invitation(
        admin_user_id, datetime.now(timezone.utc) + timedelta(milliseconds=300)
    )

    with pytest.raises(RuntimeError, match="rollback lock holder"):
        async with factory() as locking_session:
            async with locking_session.begin():
                await locking_session.scalar(
                    select(Invitation)
                    .where(Invitation.token_hash == hash_token(token))
                    .with_for_update()
                )
                redemption = asyncio.create_task(
                    repository.redeem_invitation(token, telegram_id=106)
                )
                await asyncio.sleep(0.6)
                raise RuntimeError("rollback lock holder")

    with pytest.raises(InvitationUnavailable):
        await redemption


@pytest.mark.asyncio
async def test_two_invitations_racing_for_one_telegram_account_create_one_user(user_repo):
    repository, factory, admin_user_id = user_repo
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=5)
    first_token = await repository.create_invitation(admin_user_id, expires_at)
    second_token = await repository.create_invitation(admin_user_id, expires_at)

    results = await asyncio.gather(
        repository.redeem_invitation(first_token, telegram_id=107),
        repository.redeem_invitation(second_token, telegram_id=107),
    )

    assert {result.telegram_id for result in results} == {107}
    assert len({result.id for result in results}) == 1
    async with factory() as session:
        users = await session.scalars(select(User).where(User.telegram_id == 107))
    assert len(list(users)) == 1


@pytest.mark.asyncio
async def test_only_configured_administrator_can_create_invitation(user_repo):
    repository, factory, _ = user_repo
    async with factory() as session:
        async with session.begin():
            non_admin = User(telegram_id=108)
            session.add(non_admin)
        non_admin_id = non_admin.id

    with pytest.raises(InvitationUnavailable):
        await repository.create_invitation(
            non_admin_id, datetime.now(timezone.utc) + timedelta(minutes=5)
        )


@pytest.mark.asyncio
async def test_configured_administrator_can_create_invitation(user_repo):
    repository, _, admin_user_id = user_repo

    token = await repository.create_invitation(
        admin_user_id, datetime.now(timezone.utc) + timedelta(minutes=5)
    )

    assert token


@pytest.mark.asyncio
async def test_empty_administrator_allowlist_fails_closed(user_repo):
    _, factory, admin_user_id = user_repo
    repository = UsersRepository(factory)

    with pytest.raises(InvitationUnavailable):
        await repository.create_invitation(
            admin_user_id, datetime.now(timezone.utc) + timedelta(minutes=5)
        )


@pytest.mark.asyncio
async def test_suspended_allowlisted_administrator_cannot_create_invitation(user_repo):
    repository, factory, admin_user_id = user_repo
    async with factory() as session:
        async with session.begin():
            administrator = await session.get(User, admin_user_id)
            administrator.state = "suspended"

    with pytest.raises(InvitationUnavailable):
        await repository.create_invitation(
            admin_user_id, datetime.now(timezone.utc) + timedelta(minutes=5)
        )

    async with factory() as session:
        invitations = await session.scalars(select(Invitation))
    assert list(invitations) == []


@pytest.mark.asyncio
async def test_deleted_allowlisted_administrator_cannot_create_invitation(user_repo):
    repository, factory, admin_user_id = user_repo
    async with factory() as session:
        async with session.begin():
            administrator = await session.get(User, admin_user_id)
            administrator.state = "deleted"

    with pytest.raises(InvitationUnavailable):
        await repository.create_invitation(
            admin_user_id, datetime.now(timezone.utc) + timedelta(minutes=5)
        )

    async with factory() as session:
        invitations = await session.scalars(select(Invitation))
    assert list(invitations) == []
