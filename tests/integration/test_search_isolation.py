import base64
import asyncio
import json
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.security as security
from app.enums import HHAccountState, SearchJobState, UserState, VacancyState
from app.models import (
    Base,
    HHAccount,
    Resume,
    ResumeSummaryProposal,
    ResumeSummaryVersion,
    SearchJob,
    SearchProfile,
    SearchProfileVersion,
    User,
    Vacancy,
    VacancyEvent,
)
from app.repositories.vacancies import VacancyRepository
from app.services.hh_sessions import HHSessions, HHStorageSnapshot
from app.services.search import SearchService
from app.workers.scheduler import SearchScheduleRepository
from hh_client import HHCaptchaDetected
from vacancy_rules import (
    SalaryData,
    VacancyData,
    VacancyDiscoveryBatch,
    VacancyDiscoveryFailure,
)


def _test_database_url():
    value = os.environ.get("TEST_DATABASE_URL")
    if not value:
        pytest.skip("TEST_DATABASE_URL is required for search PostgreSQL tests")
    return value


@pytest_asyncio.fixture
async def search_database(monkeypatch):
    schema = "task8_%s" % uuid.uuid4().hex
    bootstrap = create_async_engine(_test_database_url())
    async with bootstrap.begin() as connection:
        await connection.execute(text('CREATE SCHEMA "%s"' % schema))
    engine = create_async_engine(
        _test_database_url(),
        connect_args={"server_settings": {"search_path": schema}},
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    key = base64.urlsafe_b64encode(b"s" * 32).decode().rstrip("=")
    identity_key = base64.urlsafe_b64encode(b"i" * 32).decode().rstrip("=")
    monkeypatch.setattr(
        security,
        "get_settings",
        lambda: type(
            "Settings",
            (),
            {
                "session_encryption_keys": "v1:%s" % key,
                "session_encryption_active_version": "v1",
                "hh_identity_hmac_keys": "v1:%s" % identity_key,
                "hh_identity_hmac_active_version": "v1",
            },
        )(),
    )
    try:
        yield factory
    finally:
        await engine.dispose()
        async with bootstrap.begin() as connection:
            await connection.execute(text('DROP SCHEMA "%s" CASCADE' % schema))
        await bootstrap.dispose()


async def _seed_owner(
    factory,
    suffix,
    *,
    area="77",
    salary=290_000,
    work_formats=None,
):
    user_id = uuid.uuid4()
    summary_id = uuid.uuid4()
    now = datetime(2020, 7, 24, 10, tzinfo=timezone.utc)
    async with factory() as session:
        async with session.begin():
            user = User(
                id=user_id,
                telegram_id=80_000 + suffix,
                state=UserState.READY,
            )
            session.add(user)
            await session.flush()
            resume = Resume(
                id=uuid.uuid4(),
                user_id=user_id,
                hh_resume_id="resume-%s" % suffix,
                title="Resume %s" % suffix,
            )
            session.add(resume)
            await session.flush()
            proposal = ResumeSummaryProposal(
                id=uuid.uuid4(),
                user_id=user_id,
                resume_id=resume.id,
                source_digest="a" * 64,
                state="succeeded",
                summary_encrypted="proposal",
                model_provider="test",
                model_name="test",
                requested_by_user_id=user_id,
                idempotency_key_hash=("%064x" % suffix)[-64:],
            )
            session.add(proposal)
            await session.flush()
            summary = ResumeSummaryVersion(
                id=summary_id,
                user_id=user_id,
                resume_id=resume.id,
                proposal_id=proposal.id,
                version=1,
                source_digest="a" * 64,
                summary_encrypted="confirmed",
                confirmed_by_user_id=user_id,
                confirmation_idempotency_hash=("%064x" % (suffix + 100))[-64:],
                confirmed_at=now,
            )
            session.add(summary)
            await session.flush()
            resume.current_summary_version_id = summary.id
            resume.summary_confirmed_at = now
            profile = SearchProfile(
                id=uuid.uuid4(),
                user_id=user_id,
                name="Profile %s" % suffix,
                is_active=True,
                next_run_at=now - timedelta(minutes=1),
            )
            session.add(profile)
            await session.flush()
            version = SearchProfileVersion(
                id=uuid.uuid4(),
                user_id=user_id,
                profile_id=profile.id,
                version=1,
                queries=["generic manager"],
                target_titles=["manager"],
                hh_area_id=area,
                hh_area_name="Россия",
                minimum_salary_rub=salary,
                include_without_salary=False,
                work_formats=work_formats or [],
                resume_id=resume.id,
            )
            session.add(version)
            await session.flush()
            profile.current_version_id = version.id
            session.add(
                HHAccount(
                    user_id=user_id,
                    state=HHAccountState.CONNECTED,
                    encrypted_session="ciphertext-%s" % suffix,
                    session_expires_at=datetime(
                        2030, 7, 24, 10, tzinfo=timezone.utc
                    ),
                    session_generation=1,
                    session_ciphertext_hash="hash-%s" % suffix,
                )
            )
    return user_id, resume.id, profile.id, version.id, summary_id


class SessionStates:
    def __init__(self, values):
        self.values = values
        self.paused = []

    async def load_storage_state(self, user_id):
        return self.values[user_id]

    async def pause_owner(self, user_id, reason):
        self.paused.append((user_id, reason))


class BrowserContext:
    def __init__(self, state):
        self.state = state
        self.closed = False

    async def close(self):
        self.closed = True


class Browser:
    def __init__(self):
        self.states = []
        self.contexts = []

    async def new_context(self, *, storage_state):
        self.states.append(storage_state)
        context = BrowserContext(storage_state)
        self.contexts.append(context)
        return context


class DiscoveryClient:
    def __init__(self, context, values, results, submissions):
        self.context = context
        self.values = values
        self.results = results
        self.submissions = submissions

    async def discover(self):
        return list(self.results)

    async def submit_approved(self, record):
        self.submissions.append(record)


class BatchDiscoveryClient:
    def __init__(self, batch):
        self.batch = batch

    async def discover(self):
        return self.batch


@pytest.mark.asyncio
async def test_search_context_never_reuses_another_users_state_and_always_closes(
    search_database,
):
    factory = search_database
    user_a, _, _, version_a, _ = await _seed_owner(factory, 1)
    user_b, _, _, version_b, _ = await _seed_owner(factory, 2)
    states = SessionStates(
        {
            user_a: {"cookies": [{"name": "a"}], "origins": []},
            user_b: {"cookies": [{"name": "b"}], "origins": []},
        }
    )
    browser = Browser()
    submissions = []

    def client_factory(context, values):
        return DiscoveryClient(context, values, [], submissions)

    worker = SearchService(
        factory,
        VacancyRepository(factory),
        states,
        browser,
        client_factory=client_factory,
    )

    await worker.run_profile_search(user_a, version_a)
    await worker.run_profile_search(user_b, version_b)

    assert browser.states == [states.values[user_a], states.values[user_b]]
    assert all(context.closed for context in browser.contexts)
    assert submissions == []


@pytest.mark.asyncio
async def test_repeated_search_is_tenant_deduplicated_and_preserves_exact_versions(
    search_database,
):
    factory = search_database
    user_id, resume_id, _, version_id, summary_id = await _seed_owner(factory, 3)
    states = SessionStates(
        {user_id: {"cookies": [{"name": "owner"}], "origins": []}}
    )
    browser = Browser()
    vacancy = VacancyData(
        job_id="99001",
        title="Generic manager",
        url="https://hh.ru/vacancy/99001",
        employer="Synthetic employer",
        salary=SalaryData(300_000, None, "RUB", "от 300 000 ₽"),
        location="Россия",
        description="Synthetic vacancy",
    )

    worker = SearchService(
        factory,
        VacancyRepository(factory),
        states,
        browser,
        client_factory=lambda context, values: DiscoveryClient(
            context, values, [vacancy], []
        ),
    )

    first = await worker.run_profile_search(user_id, version_id)
    second = await worker.run_profile_search(user_id, version_id)

    assert first.created == 1
    assert second.created == 0
    async with factory() as session:
        rows = list(await session.scalars(select(Vacancy)))
        events = list(await session.scalars(select(VacancyEvent)))
    assert len(rows) == 1
    assert rows[0].user_id == user_id
    assert rows[0].resume_id == resume_id
    assert rows[0].profile_version_id == version_id
    assert rows[0].confirmed_summary_version_id == summary_id
    assert [event.event_type for event in events] == ["found"]


@pytest.mark.asyncio
async def test_salary_filter_records_one_immutable_filtered_event(search_database):
    factory = search_database
    user_id, _, _, version_id, _ = await _seed_owner(factory, 4)
    states = SessionStates(
        {user_id: {"cookies": [{"name": "owner"}], "origins": []}}
    )
    no_salary = VacancyData(
        job_id="99002",
        title="Manager",
        url="https://hh.ru/vacancy/99002",
        employer="Synthetic employer",
        salary=None,
        location="Россия",
        description="Synthetic vacancy",
    )
    worker = SearchService(
        factory,
        VacancyRepository(factory),
        states,
        Browser(),
        client_factory=lambda context, values: DiscoveryClient(
            context, values, [no_salary], []
        ),
    )

    await worker.run_profile_search(user_id, version_id)
    await worker.run_profile_search(user_id, version_id)

    async with factory() as session:
        row = await session.scalar(select(Vacancy))
        event_types = list(
            await session.scalars(
                select(VacancyEvent.event_type).order_by(VacancyEvent.event_type)
            )
        )
    assert row.state == VacancyState.FILTERED
    assert row.filtered_at is not None
    assert event_types == ["filtered", "found"]


@pytest.mark.asyncio
async def test_remote_only_profile_filters_an_onsite_vacancy(search_database):
    factory = search_database
    user_id, _, _, version_id, _ = await _seed_owner(
        factory, 8, work_formats=["remote"]
    )
    states = SessionStates(
        {user_id: {"cookies": [{"name": "owner"}], "origins": []}}
    )
    onsite = VacancyData(
        job_id="99008",
        title="Manager",
        url="https://hh.ru/vacancy/99008",
        employer="Synthetic employer",
        salary=SalaryData(300_000, None, "RUB", "от 300 000 ₽"),
        location="Москва",
        description="Synthetic vacancy",
        work_format="office",
    )
    worker = SearchService(
        factory,
        VacancyRepository(factory),
        states,
        Browser(),
        client_factory=lambda context, values: DiscoveryClient(
            context, values, [onsite], []
        ),
    )

    result = await worker.run_profile_search(user_id, version_id)

    async with factory() as session:
        row = await session.scalar(select(Vacancy))
    assert result.filtered == 1
    assert row.state == VacancyState.FILTERED


@pytest.mark.asyncio
async def test_one_bad_vacancy_keeps_good_records_and_persists_failure_event(
    search_database,
):
    factory = search_database
    user_id, _, _, version_id, _ = await _seed_owner(factory, 9)
    states = SessionStates(
        {user_id: {"cookies": [{"name": "owner"}], "origins": []}}
    )
    good = VacancyData(
        job_id="99009",
        title="Manager",
        url="https://hh.ru/vacancy/99009",
        employer="Synthetic employer",
        salary=SalaryData(300_000, None, "RUB", "от 300 000 ₽"),
        location="Россия",
        description="Synthetic vacancy",
    )
    failure = VacancyDiscoveryFailure(
        job_id="99010",
        title="Manager",
        url="https://hh.ru/vacancy/99010",
        failure_code="hh_detail_failed",
    )
    batch = VacancyDiscoveryBatch((good,), (failure,))
    worker = SearchService(
        factory,
        VacancyRepository(factory),
        states,
        Browser(),
        client_factory=lambda _context, _values: BatchDiscoveryClient(batch),
    )

    result = await worker.run_profile_search(user_id, version_id)

    async with factory() as session:
        rows = list(
            await session.scalars(
                select(Vacancy).order_by(Vacancy.hh_vacancy_id)
            )
        )
        events = list(
            await session.scalars(
                select(VacancyEvent).order_by(
                    VacancyEvent.vacancy_id, VacancyEvent.event_type
                )
            )
        )
    assert result.discovered == 2
    assert result.created == 2
    assert result.failed == 1
    assert [row.state for row in rows] == [
        VacancyState.FOUND,
        VacancyState.FAILED,
    ]
    assert sorted(event.event_type for event in events) == [
        "failure",
        "found",
        "found",
    ]
    assert next(
        event.failure_code for event in events if event.event_type == "failure"
    ) == "hh_detail_failed"


@pytest.mark.asyncio
async def test_retryable_detail_failure_can_recover_on_successful_rediscovery(
    search_database,
):
    factory = search_database
    user_id, _, _, version_id, _ = await _seed_owner(factory, 12)
    states = SessionStates(
        {user_id: {"cookies": [{"name": "owner"}], "origins": []}}
    )
    failure = VacancyDiscoveryFailure(
        job_id="99012",
        title="Manager",
        url="https://hh.ru/vacancy/99012",
        failure_code="hh_detail_timeout",
    )
    success = VacancyData(
        job_id="99012",
        title="Manager",
        url="https://hh.ru/vacancy/99012",
        employer="Recovered employer",
        salary=SalaryData(300_000, None, "RUB", "от 300 000 ₽"),
        location="Россия",
        description="Recovered vacancy",
    )
    outcomes = [
        VacancyDiscoveryBatch((), (failure,)),
        VacancyDiscoveryBatch((success,), ()),
    ]
    worker = SearchService(
        factory,
        VacancyRepository(factory),
        states,
        Browser(),
        client_factory=lambda _context, _values: BatchDiscoveryClient(
            outcomes.pop(0)
        ),
    )

    first = await worker.run_profile_search(user_id, version_id)
    second = await worker.run_profile_search(user_id, version_id)

    async with factory() as session:
        row = await session.scalar(select(Vacancy))
        events = list(
            await session.scalars(
                select(VacancyEvent.event_type).order_by(
                    VacancyEvent.event_type
                )
            )
        )
    assert first.failed == 1
    assert second.created == 0
    assert row.state == VacancyState.FOUND
    assert row.failure_code is None
    assert row.extracted_data_encrypted is not None
    assert events == ["failure", "found"]


@pytest.mark.asyncio
async def test_terminal_detail_failure_is_not_reopened_by_rediscovery(
    search_database,
):
    factory = search_database
    user_id, _, _, version_id, _ = await _seed_owner(factory, 13)
    states = SessionStates(
        {user_id: {"cookies": [{"name": "owner"}], "origins": []}}
    )
    failure = VacancyDiscoveryFailure(
        job_id="99013",
        title="Manager",
        url="https://hh.ru/vacancy/99013",
        failure_code="hh_detail_unavailable",
    )
    success = VacancyData(
        job_id="99013",
        title="Manager",
        url="https://hh.ru/vacancy/99013",
        employer="Should not overwrite",
        salary=None,
        location="Россия",
        description="Should remain terminal",
    )
    outcomes = [
        VacancyDiscoveryBatch((), (failure,)),
        VacancyDiscoveryBatch((success,), ()),
    ]
    worker = SearchService(
        factory,
        VacancyRepository(factory),
        states,
        Browser(),
        client_factory=lambda _context, _values: BatchDiscoveryClient(
            outcomes.pop(0)
        ),
    )

    await worker.run_profile_search(user_id, version_id)
    await worker.run_profile_search(user_id, version_id)

    async with factory() as session:
        row = await session.scalar(select(Vacancy))
    assert row.state == VacancyState.FAILED
    assert row.failure_code == "hh_detail_unavailable"
    assert row.extracted_data_encrypted is None


@pytest.mark.asyncio
async def test_browser_session_failure_pauses_only_the_loaded_session_generation(
    search_database,
):
    factory = search_database
    user_id, _, _, version_id, _ = await _seed_owner(factory, 10)

    class SnapshotSessions:
        def __init__(self):
            self.paused = []

        async def load_storage_snapshot(self, requested_user_id):
            assert requested_user_id == user_id
            return HHStorageSnapshot(
                storage_state={"cookies": [], "origins": []},
                session_generation=17,
                session_ciphertext_hash="loaded-hash",
            )

        async def pause_owner(self, requested_user_id, reason, **expected):
            self.paused.append((requested_user_id, reason, expected))
            return False

    class CaptchaClient:
        async def discover(self):
            raise HHCaptchaDetected("positive CAPTCHA selector")

    sessions = SnapshotSessions()
    browser = Browser()
    worker = SearchService(
        factory,
        VacancyRepository(factory),
        sessions,
        browser,
        client_factory=lambda _context, _values: CaptchaClient(),
    )

    with pytest.raises(HHCaptchaDetected):
        await worker.run_profile_search(user_id, version_id)

    assert sessions.paused == [
        (
            user_id,
            "captcha",
            {
                "expected_generation": 17,
                "expected_ciphertext_hash": "loaded-hash",
            },
        )
    ]
    assert browser.contexts[0].closed


@pytest.mark.asyncio
async def test_public_pause_cas_cannot_disable_a_newer_reauthenticated_session(
    search_database,
):
    factory = search_database
    user_id, _, profile_id, _, _ = await _seed_owner(factory, 11)
    service = HHSessions(
        factory, public_base_url="https://service.example"
    )
    async with factory() as session:
        async with session.begin():
            account = await session.scalar(
                select(HHAccount).where(HHAccount.user_id == user_id)
            )
            account.session_generation = 2
            account.session_ciphertext_hash = "newer-hash"

    paused = await service.pause_owner(
        user_id,
        "captcha",
        expected_generation=1,
        expected_ciphertext_hash="hash-11",
    )

    async with factory() as session:
        account = await session.scalar(
            select(HHAccount).where(HHAccount.user_id == user_id)
        )
        profile = await session.scalar(
            select(SearchProfile).where(SearchProfile.id == profile_id)
        )
    assert paused is False
    assert account.state == HHAccountState.CONNECTED
    assert profile.is_active is True


@pytest.mark.asyncio
async def test_durable_schedule_claim_recovers_expired_lease_without_duplicates(
    search_database,
):
    factory = search_database
    user_id, _, _, version_id, _ = await _seed_owner(factory, 5)
    repository = SearchScheduleRepository(factory)

    due = await repository.schedule_due(
        interval_seconds=1800,
        jitter=lambda _profile_id: 0,
    )
    assert len(due) == 1
    first = await repository.claim_job(
        due[0].id, user_id, version_id, lease_seconds=60
    )
    assert first is not None
    assert await repository.claim_job(
        due[0].id, user_id, version_id, lease_seconds=60
    ) is None

    async with factory() as session:
        async with session.begin():
            await session.execute(
                text(
                    "UPDATE search_jobs SET lease_expires_at = "
                    "clock_timestamp() - interval '1 second' WHERE id = :id"
                ),
                {"id": due[0].id},
            )

    recovered = await repository.claim_job(
        due[0].id, user_id, version_id, lease_seconds=60
    )
    assert recovered is not None
    assert recovered.claim_id != first.claim_id
    async with factory() as session:
        assert await session.scalar(select(func.count(SearchJob.id))) == 1


@pytest.mark.asyncio
async def test_mark_enqueued_requires_matching_tenant(search_database):
    factory = search_database
    user_id, _, _, _, _ = await _seed_owner(factory, 6)
    repository = SearchScheduleRepository(factory)
    due = await repository.schedule_due(
        interval_seconds=1800,
        jitter=lambda _profile_id: 0,
    )

    assert len(due) == 1
    assert not await repository.mark_enqueued(due[0].id, uuid.uuid4())
    assert await repository.mark_enqueued(due[0].id, user_id)


@pytest.mark.asyncio
async def test_claim_job_serializes_two_profiles_for_the_same_hh_account(
    search_database,
):
    factory = search_database
    user_id, resume_id, _, first_version_id, _ = await _seed_owner(factory, 7)
    now = datetime(2020, 7, 24, 10, tzinfo=timezone.utc)
    async with factory() as session:
        async with session.begin():
            second_profile = SearchProfile(
                id=uuid.uuid4(),
                user_id=user_id,
                name="Second owner profile",
                is_active=True,
                next_run_at=now - timedelta(minutes=1),
            )
            session.add(second_profile)
            await session.flush()
            second_version = SearchProfileVersion(
                id=uuid.uuid4(),
                user_id=user_id,
                profile_id=second_profile.id,
                version=1,
                queries=["second manager"],
                target_titles=["manager"],
                hh_area_id="77",
                hh_area_name="Россия",
                minimum_salary_rub=290_000,
                include_without_salary=False,
                work_formats=[],
                resume_id=resume_id,
            )
            session.add(second_version)
            await session.flush()
            second_profile.current_version_id = second_version.id

    repository = SearchScheduleRepository(factory)
    due = await repository.schedule_due(
        interval_seconds=1800,
        jitter=lambda _profile_id: 0,
    )
    assert len(due) == 2
    for job in due:
        assert await repository.mark_enqueued(job.id, user_id)

    claims = await asyncio.gather(
        *(
            repository.claim_job(
                job.id,
                user_id,
                job.profile_version_id,
                lease_seconds=60,
            )
            for job in due
        )
    )

    active_claim = next(
        claim for claim in claims if getattr(claim, "claim_id", None) is not None
    )
    deferred = next(
        claim for claim in claims if getattr(claim, "deferred", False)
    )
    async with factory() as session:
        deferred_job = await session.get(SearchJob, deferred.job_id)
    assert deferred.retry_after_seconds == 30
    assert deferred_job.state == SearchJobState.QUEUED
    assert deferred_job.claim_id is None
    assert deferred_job.lease_expires_at is None

    assert await repository.complete_job(active_claim)
    resumed = await repository.claim_job(
        deferred.job_id,
        deferred.user_id,
        deferred.profile_version_id,
        lease_seconds=60,
    )
    assert resumed is not None
    assert getattr(resumed, "claim_id", None) is not None
    assert {job.profile_version_id for job in due} == {
        first_version_id,
        second_version.id,
    }
