import asyncio
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models import Base, Resume, SearchProfileDraft, User
from app.repositories.profiles import DraftUnavailable, ProfileLimitReached, ProfileRepository
from app.services.profile_editor import ProfileEditor


def _test_database_url():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is required for profile PostgreSQL tests")
    return url


@pytest_asyncio.fixture
async def profile_repo():
    schema = "task4_%s" % uuid.uuid4().hex
    bootstrap = create_async_engine(_test_database_url())
    async with bootstrap.begin() as connection:
        await connection.execute(text('CREATE SCHEMA "%s"' % schema))
    engine = create_async_engine(
        _test_database_url(), connect_args={"server_settings": {"search_path": schema}}
    )
    async with engine.begin() as connection:
        await connection.run_sync(
            lambda sync_connection: Base.metadata.create_all(sync_connection, checkfirst=False)
        )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        async with session.begin():
            user = User(telegram_id=1001)
            other = User(telegram_id=1002)
            session.add_all([user, other])
        user_id, other_user_id = user.id, other.id
        async with session.begin():
            resume = Resume(user_id=user_id, hh_resume_id="owned", title="Owned")
            other_resume = Resume(
                user_id=other_user_id, hh_resume_id="other", title="Other"
            )
            session.add_all([resume, other_resume])
        resume_id, other_resume_id = resume.id, other_resume.id
    try:
        yield (
            ProfileRepository(factory),
            user_id,
            other_user_id,
            resume_id,
            other_resume_id,
        )
    finally:
        await engine.dispose()
        async with bootstrap.begin() as connection:
            await connection.execute(text('DROP SCHEMA "%s" CASCADE' % schema))
        await bootstrap.dispose()


def _base_values(resume_id):
    return {
        "queries": ["sales director"],
        "target_titles": ["Sales Director"],
        "hh_area_id": "1",
        "hh_area_name": "Москва",
        "minimum_salary_rub": 290000,
        "include_without_salary": True,
        "work_formats": ["remote"],
        "resume_id": resume_id,
        "additional_preferences": "B2B",
    }


@pytest.mark.asyncio
async def test_draft_does_not_change_active_version(profile_repo):
    repository, user_id, _, resume_id, _ = profile_repo
    profile = await repository.create(user_id, "Sales", _base_values(resume_id))

    await repository.save_draft(
        user_id, profile.id, {"minimum_salary_rub": 350000}
    )

    assert (
        await repository.current_version(user_id, profile.id)
    ).minimum_salary_rub == 290000
    new_version = await repository.confirm_draft(user_id, profile.id)
    assert new_version.version == 2
    assert new_version.minimum_salary_rub == 350000


@pytest.mark.asyncio
async def test_fourth_active_profile_is_rejected(profile_repo):
    repository, user_id, _, resume_id, _ = profile_repo
    for index in range(3):
        await repository.create(user_id, "p%d" % index, _base_values(resume_id))

    with pytest.raises(ProfileLimitReached):
        await repository.create(user_id, "fourth", _base_values(resume_id))


@pytest.mark.asyncio
async def test_concurrent_creates_cannot_exceed_three_non_archived_profiles(profile_repo):
    repository, user_id, _, resume_id, _ = profile_repo

    results = await asyncio.gather(
        *[
            repository.create(user_id, "p%d" % index, _base_values(resume_id))
            for index in range(4)
        ],
        return_exceptions=True,
    )

    assert sum(not isinstance(result, Exception) for result in results) == 3
    assert sum(isinstance(result, ProfileLimitReached) for result in results) == 1


@pytest.mark.asyncio
async def test_other_tenant_cannot_use_or_read_a_profile_or_resume(profile_repo):
    repository, user_id, other_user_id, resume_id, other_resume_id = profile_repo
    profile = await repository.create(user_id, "Sales", _base_values(resume_id))

    assert await repository.list_profiles(other_user_id) == []
    with pytest.raises(PermissionError):
        await repository.save_draft(
            other_user_id, profile.id, {"minimum_salary_rub": 350000}
        )
    with pytest.raises(PermissionError):
        await repository.create(other_user_id, "Wrong", _base_values(resume_id))
    assert (await repository.current_version(user_id, profile.id)).resume_id != other_resume_id


@pytest.mark.asyncio
async def test_cancel_and_expired_draft_leave_current_version_unchanged(profile_repo):
    repository, user_id, _, resume_id, _ = profile_repo
    profile = await repository.create(user_id, "Sales", _base_values(resume_id))
    draft = await repository.save_draft(
        user_id, profile.id, {"minimum_salary_rub": 350000}
    )
    await repository.cancel_draft(user_id, profile.id, draft.draft_version)
    assert (await repository.current_version(user_id, profile.id)).version == 1

    draft = await repository.save_draft(
        user_id, profile.id, {"minimum_salary_rub": 350000}
    )
    async with repository._session_factory() as session:
        async with session.begin():
            await session.execute(
                update(SearchProfileDraft)
                .where(SearchProfileDraft.id == draft.id)
                .values(expires_at=datetime.now(timezone.utc) - timedelta(microseconds=1))
            )
    assert await repository.draft(user_id, profile.id) is None
    with pytest.raises(DraftUnavailable):
        await repository.confirm_draft(user_id, profile.id, draft.draft_version)
    assert (await repository.current_version(user_id, profile.id)).version == 1


@pytest.mark.asyncio
async def test_pause_resume_copy_and_archive_are_tenant_scoped(profile_repo):
    repository, user_id, _, resume_id, _ = profile_repo
    profile = await repository.create(user_id, "Sales", _base_values(resume_id))

    paused = await repository.set_active(user_id, profile.id, False)
    assert paused.is_active is False
    resumed = await repository.set_active(user_id, profile.id, True)
    assert resumed.is_active is True
    copied = await repository.copy(user_id, profile.id)
    assert (await repository.current_version(user_id, copied.id)).version == 1
    await repository.archive(user_id, profile.id)
    assert [item.id for item in await repository.list_profiles(user_id)] == [copied.id]


@pytest.mark.asyncio
async def test_concurrent_confirm_creates_exactly_one_next_version(profile_repo):
    repository, user_id, _, resume_id, _ = profile_repo
    profile = await repository.create(user_id, "Sales", _base_values(resume_id))
    draft = await repository.save_draft(
        user_id, profile.id, {"minimum_salary_rub": 350000}
    )

    results = await asyncio.gather(
        repository.confirm_draft(user_id, profile.id, draft.draft_version),
        repository.confirm_draft(user_id, profile.id, draft.draft_version),
        return_exceptions=True,
    )

    assert sum(not isinstance(result, Exception) for result in results) == 1
    assert sum(isinstance(result, DraftUnavailable) for result in results) == 1
    assert (await repository.current_version(user_id, profile.id)).version == 2


@pytest.mark.asyncio
async def test_reopening_live_draft_refreshes_expiry_and_recovers_values_after_restart(profile_repo):
    repository, user_id, _, resume_id, _ = profile_repo
    profile = await repository.create(user_id, "Sales", _base_values(resume_id))
    draft = await repository.save_draft(
        user_id, profile.id, {"minimum_salary_rub": 350000}
    )

    restarted_editor = ProfileEditor(repository)
    recovered = await restarted_editor.begin_edit(
        user_id, profile.id, "minimum_salary_rub"
    )

    assert recovered.draft_version == draft.draft_version
    assert recovered.value == 350000
    live_draft = await repository.draft(user_id, profile.id)
    assert live_draft.expires_at > draft.expires_at
