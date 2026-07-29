import base64
import asyncio
import contextvars
import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from cryptography.fernet import InvalidToken
from sqlalchemy import func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import app.security as security
from app.enums import (
    EntitlementKind,
    HHAccountState,
    HHAuthorizationStatus,
    SubmissionState,
    SubscriptionState,
    UserState,
    VacancyState,
)
from app.hh_auth_markers import AUTHENTICATED_ACCOUNT_SELECTORS
from app.models import (
    AuditEvent,
    Base,
    HHAccount,
    HHAuthorizationSession,
    HHLoginToken,
    Resume,
    SearchProfile,
    SearchProfileVersion,
    SubmissionAttempt,
    Subscription,
    TrialIdentity,
    User,
    Vacancy,
)
from app.services.entitlements import CardLimitReached, EntitlementService
from app.services.hh_display import DisplaySessionHandle, DisplaySnapshot
from app.services.hh_sessions import (
    HHAuthenticationIncomplete,
    HHBrowserUnavailable,
    HHCaptchaRequired,
    HHRuntimeDestructionPending,
    HHSessionStateInvalid,
    HHSessions,
    _HHIdentityConflictDetected,
    _serialize_storage_state,
)
from app.services.status import (
    SearchCondition,
    StatusService,
    WorkerHealth,
)
from app.services.submissions import (
    EntitlementRequired,
    SubmissionService,
)
from app.web.auth_routes import create_auth_router
from app.workers.settings import WorkerSettings
from fastapi import FastAPI


def _test_database_url():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.fail(
            "TEST_DATABASE_URL is required for HH authorization integration tests",
            pytrace=False,
        )
    if not url.startswith("postgresql"):
        pytest.fail("TEST_DATABASE_URL must target PostgreSQL", pytrace=False)
    if not (make_url(url).database or "").endswith("_test"):
        pytest.fail("TEST_DATABASE_URL must name a database ending in _test", pytrace=False)
    return url


def test_storage_state_persists_canonical_playwright_origins():
    encoded = _serialize_storage_state(
        {
            "cookies": [],
            "origins": [
                {"origin": "https://HH.RU:443", "localStorage": []}
            ],
        }
    )
    assert json.loads(encoded)["origins"][0]["origin"] == "https://hh.ru"


@pytest_asyncio.fixture
async def hh_session_factory(monkeypatch):
    schema = "task6_%s" % uuid.uuid4().hex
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

    key = base64.urlsafe_b64encode(b"h" * 32).decode().rstrip("=")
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
            user = User(telegram_id=61001, state=UserState.HH_PENDING)
            other = User(telegram_id=61002, state=UserState.READY)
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


class FakeLocator:
    def __init__(self, visible=False, attributes=None):
        self._visible = visible
        self._attributes = attributes or {}
        self.first = self

    async def is_visible(self):
        return self._visible

    async def get_attribute(self, name):
        return self._attributes.get(name)


class FakePage:
    def __init__(
        self,
        visible_selectors=(),
        url="https://hh.ru/",
        account_identity="applicant-test-account",
    ):
        self.visible_selectors = set(visible_selectors)
        self.url = url
        self.urls = []
        self.account_identity = account_identity

    def locator(self, selector):
        attributes = {}
        if (
            selector in AUTHENTICATED_ACCOUNT_SELECTORS
            and self.account_identity is not None
        ):
            attributes["data-hh-account-id"] = self.account_identity
        return FakeLocator(selector in self.visible_selectors, attributes)

    async def goto(self, url, **_kwargs):
        self.urls.append(url)


class FakeContext:
    def __init__(self, page, state):
        self.page = page
        self.state = state
        self.closed = False

    async def new_page(self):
        return self.page

    async def storage_state(self):
        return self.state

    async def close(self):
        self.closed = True


class FakeBrowser:
    def __init__(self, pages, states):
        self.pages = list(pages)
        self.states = list(states)
        self.contexts = []
        self.context_options = []

    async def new_context(self, **options):
        self.context_options.append(options)
        context = FakeContext(self.pages.pop(0), self.states.pop(0))
        self.contexts.append(context)
        return context


VALID_STATE = {
    "cookies": [
        {
            "name": "hhtoken",
            "value": "private-cookie",
            "domain": ".hh.ru",
            "path": "/",
            "expires": -1,
            "httpOnly": True,
            "secure": True,
            "sameSite": "Lax",
        }
    ],
    "origins": [],
}
AUTH_SELECTORS = {
    '[data-qa="mainmenu_applicantProfile"]',
    'a[data-qa="resumes-link"]',
}


@pytest.mark.asyncio
async def test_storage_state_is_not_saved_without_positive_authenticated_marker(
    hh_sessions, hh_session_factory
):
    service, user_id, _ = hh_sessions
    ordinary_page_without_description = FakePage()

    with pytest.raises(HHAuthenticationIncomplete):
        await service.complete_login(
            user_id, ordinary_page_without_description, VALID_STATE
        )

    async with hh_session_factory() as session:
        account = await session.scalar(
            select(HHAccount).where(HHAccount.user_id == user_id)
        )
    assert account is None or account.encrypted_session is None


@pytest.mark.asyncio
async def test_authenticated_state_is_encrypted_validated_and_bound_to_owner(
    hh_sessions, hh_session_factory
):
    service, user_id, other_user_id = hh_sessions
    authenticated_page = FakePage(AUTH_SELECTORS)

    await service.complete_login(user_id, authenticated_page, VALID_STATE)

    loaded = await service.load_storage_state(user_id)
    assert loaded == VALID_STATE
    async with hh_session_factory() as session:
        account = await session.scalar(
            select(HHAccount).where(HHAccount.user_id == user_id)
        )
        user = await session.get(User, user_id)
    assert account.state == HHAccountState.CONNECTED
    assert account.hh_identity_hash is not None
    assert len(account.hh_identity_hash) == 64
    assert "private-cookie" not in account.encrypted_session
    assert user.state == UserState.RESUME_PENDING
    with pytest.raises(InvalidToken):
        security.decrypt_bytes(other_user_id, account.encrypted_session)

    oversized = {"cookies": [], "origins": [], "padding": "x" * (1024 * 1024)}
    with pytest.raises(HHSessionStateInvalid):
        await service.save_verified_storage_state(user_id, oversized)
    with pytest.raises(HHSessionStateInvalid):
        await service.save_verified_storage_state(user_id, '{"cookies":"bad"}')
    with pytest.raises(HHSessionStateInvalid):
        await service.save_verified_storage_state(
            user_id,
            {"cookies": [{"name": "missing-required-cookie-fields"}], "origins": []},
        )
    for unsafe_origin in (
        "https://user@hh.ru",
        "https://hh.ru:444",
        "https://hh.ru/path",
        "https://hh.ru?query=1",
        "https://hh.ru#fragment",
    ):
        with pytest.raises(HHSessionStateInvalid):
            await service.save_verified_storage_state(
                user_id,
                {
                    "cookies": VALID_STATE["cookies"],
                    "origins": [
                        {"origin": unsafe_origin, "localStorage": []}
                    ],
                },
            )


@pytest.mark.asyncio
async def test_rotated_hh_session_token_keeps_same_stable_account_fingerprint(
    hh_sessions, hh_session_factory
):
    service, first_user_id, second_user_id = hh_sessions
    rotated_state = {
        **VALID_STATE,
        "cookies": [{**VALID_STATE["cookies"][0], "value": "rotated-token"}],
    }

    await service.complete_login(
        first_user_id,
        FakePage(AUTH_SELECTORS, account_identity="stable-applicant-42"),
        VALID_STATE,
    )
    await service.complete_login(
        second_user_id,
        FakePage(AUTH_SELECTORS, account_identity="stable-applicant-42"),
        rotated_state,
    )

    async with hh_session_factory() as session:
        accounts = list(
            await session.scalars(
                select(HHAccount).where(
                    HHAccount.user_id.in_((first_user_id, second_user_id))
                )
            )
        )
    assert len(accounts) == 2
    assert accounts[0].hh_identity_hash == accounts[1].hh_identity_hash
    assert "stable-applicant-42" not in accounts[0].hh_identity_hash
    assert "rotated-token" not in accounts[0].hh_identity_hash


@pytest.mark.asyncio
async def test_identity_key_rotation_pins_existing_version_and_fails_closed(
    hh_sessions, hh_session_factory, monkeypatch
):
    service, user_id, _ = hh_sessions
    await service.complete_login(
        user_id,
        FakePage(AUTH_SELECTORS, account_identity="stable-applicant-rotation"),
        VALID_STATE,
    )
    async with hh_session_factory() as session:
        original = await session.scalar(
            select(HHAccount).where(HHAccount.user_id == user_id)
        )
        original_hash = original.hh_identity_hash
        assert original.hh_identity_version == "v1"

    encryption_key = base64.urlsafe_b64encode(b"h" * 32).decode().rstrip("=")
    v1_key = base64.urlsafe_b64encode(b"i" * 32).decode().rstrip("=")
    v2_key = base64.urlsafe_b64encode(b"j" * 32).decode().rstrip("=")
    monkeypatch.setattr(
        security,
        "get_settings",
        lambda: SimpleNamespace(
            session_encryption_keys="v1:%s" % encryption_key,
            session_encryption_active_version="v1",
            hh_identity_hmac_keys="v1:%s,v2:%s" % (v1_key, v2_key),
            hh_identity_hmac_active_version="v2",
        ),
    )
    await service.complete_login(
        user_id,
        FakePage(AUTH_SELECTORS, account_identity="stable-applicant-rotation"),
        VALID_STATE,
    )
    async with hh_session_factory() as session:
        pinned = await session.scalar(
            select(HHAccount).where(HHAccount.user_id == user_id)
        )
        assert pinned.hh_identity_version == "v1"
        assert pinned.hh_identity_hash == original_hash

    monkeypatch.setattr(
        security,
        "get_settings",
        lambda: SimpleNamespace(
            session_encryption_keys="v1:%s" % encryption_key,
            session_encryption_active_version="v1",
            hh_identity_hmac_keys="v2:%s" % v2_key,
            hh_identity_hmac_active_version="v2",
        ),
    )
    with pytest.raises(HHAuthenticationIncomplete):
        await service.complete_login(
            user_id,
            FakePage(
                AUTH_SELECTORS,
                account_identity="stable-applicant-rotation",
            ),
            VALID_STATE,
        )

    async with hh_session_factory() as session:
        still_pinned = await session.scalar(
            select(HHAccount).where(HHAccount.user_id == user_id)
        )
    assert still_pinned.hh_identity_version == "v1"
    assert still_pinned.hh_identity_hash == original_hash


@pytest.mark.asyncio
async def test_preledger_cross_version_login_reuses_one_trial_identity(
    hh_sessions, hh_session_factory, monkeypatch
):
    service, first_user_id, second_user_id = hh_sessions
    raw_identity = "stable-applicant-preledger"
    await service.complete_login(
        first_user_id,
        FakePage(AUTH_SELECTORS, account_identity=raw_identity),
        VALID_STATE,
    )
    async with hh_session_factory() as session:
        assert (
            await session.scalar(
                select(func.count(TrialIdentity.id))
            )
            == 0
        )

    encryption_key = base64.urlsafe_b64encode(b"h" * 32).decode().rstrip("=")
    v1_key = base64.urlsafe_b64encode(b"i" * 32).decode().rstrip("=")
    v2_key = base64.urlsafe_b64encode(b"j" * 32).decode().rstrip("=")
    monkeypatch.setattr(
        security,
        "get_settings",
        lambda: SimpleNamespace(
            session_encryption_keys="v1:%s" % encryption_key,
            session_encryption_active_version="v1",
            hh_identity_hmac_keys="v1:%s,v2:%s" % (v1_key, v2_key),
            hh_identity_hmac_active_version="v2",
        ),
    )
    await service.complete_login(
        second_user_id,
        FakePage(AUTH_SELECTORS, account_identity=raw_identity),
        VALID_STATE,
    )

    async with hh_session_factory() as session:
        accounts = list(
            await session.scalars(
                select(HHAccount).where(
                    HHAccount.user_id.in_(
                        (first_user_id, second_user_id)
                    )
                )
            )
        )
        assert len(accounts) == 2
        assert {account.hh_identity_version for account in accounts} == {"v1"}
        assert len({account.hh_identity_hash for account in accounts}) == 1
        await session.rollback()
        async with session.begin():
            resume = Resume(
                user_id=first_user_id,
                hh_resume_id="preledger-resume",
                title="Pre-ledger resume",
            )
            session.add(resume)
            await session.flush()
            profile = SearchProfile(
                user_id=first_user_id,
                name="Pre-ledger profile",
            )
            session.add(profile)
            await session.flush()
            profile_version = SearchProfileVersion(
                user_id=first_user_id,
                profile_id=profile.id,
                version=1,
                queries=["product manager"],
                target_titles=["Product manager"],
                hh_area_id="1",
                hh_area_name="Москва",
                include_without_salary=True,
                work_formats=[],
                resume_id=resume.id,
            )
            session.add(profile_version)
            await session.flush()
            profile.current_version_id = profile_version.id
            vacancies = [
                Vacancy(
                    user_id=first_user_id,
                    hh_vacancy_id="preledger-%s" % index,
                    resume_id=resume.id,
                    profile_version_id=profile_version.id,
                    state=VacancyState.PREPARED,
                    title="Pre-ledger vacancy",
                )
                for index in range(3)
            ]
            session.add_all(vacancies)

    entitlements = EntitlementService(hh_session_factory)
    for index, vacancy in enumerate(vacancies, start=1):
        assert await entitlements.reserve_trial_card(
            first_user_id, vacancy.id
        )
        assert await entitlements.record_card_delivery(
            first_user_id, vacancy.id, 8000 + index
        )
    assert await entitlements.remaining_trial_cards(first_user_id) == 0
    assert await entitlements.remaining_trial_cards(second_user_id) == 0

    async with hh_session_factory() as session:
        ledgers = list(await session.scalars(select(TrialIdentity)))
    assert len(ledgers) == 1
    assert ledgers[0].cards_delivered == 3
    assert raw_identity not in ledgers[0].hh_identity_hash


@pytest.mark.asyncio
async def test_conflicting_cross_version_identity_matches_durably_quarantine_all_tenants(
    hh_sessions, hh_session_factory, monkeypatch
):
    service, first_user_id, second_user_id = hh_sessions
    raw_identity = "stable-applicant-conflict"
    await service.complete_login(
        first_user_id,
        FakePage(AUTH_SELECTORS, account_identity=raw_identity),
        VALID_STATE,
    )

    encryption_key = base64.urlsafe_b64encode(b"h" * 32).decode().rstrip("=")
    v1_key = base64.urlsafe_b64encode(b"i" * 32).decode().rstrip("=")
    v2_key = base64.urlsafe_b64encode(b"j" * 32).decode().rstrip("=")
    monkeypatch.setattr(
        security,
        "get_settings",
        lambda: SimpleNamespace(
            session_encryption_keys="v1:%s" % encryption_key,
            session_encryption_active_version="v1",
            hh_identity_hmac_keys="v1:%s,v2:%s" % (v1_key, v2_key),
            hh_identity_hmac_active_version="v2",
        ),
    )
    v2_fingerprint = security.hh_account_identity_fingerprints(raw_identity)[0]
    third_user_id = uuid.uuid4()
    unrelated_user_id = uuid.uuid4()
    unrelated_fingerprint = security.hh_account_identity_fingerprints(
        "stable-applicant-unrelated"
    )[0]
    async with hh_session_factory() as session:
        async with session.begin():
            session.add_all(
                (
                    User(
                        id=third_user_id,
                        telegram_id=61003,
                        state=UserState.READY,
                    ),
                    User(
                        id=unrelated_user_id,
                        telegram_id=61004,
                        state=UserState.READY,
                    ),
                )
            )
            await session.flush()
            session.add_all(
                (
                    HHAccount(
                        user_id=second_user_id,
                        state=HHAccountState.CONNECTED,
                        hh_identity_version=v2_fingerprint.version,
                        hh_identity_hash=v2_fingerprint.digest,
                    ),
                    HHAccount(
                        user_id=unrelated_user_id,
                        state=HHAccountState.CONNECTED,
                        hh_identity_version=unrelated_fingerprint.version,
                        hh_identity_hash=unrelated_fingerprint.digest,
                    ),
                )
            )

    entitlements = EntitlementService(hh_session_factory)
    for user_id in (first_user_id, second_user_id):
        trial = await entitlements.trial_status(user_id)
        assert trial.eligible is True
        assert trial.remaining_cards == 3

    now = datetime.now(timezone.utc)
    tenant_rows = {}
    async with hh_session_factory() as session:
        async with session.begin():
            for suffix, user_id in enumerate(
                (first_user_id, second_user_id), start=1
            ):
                resume = Resume(
                    user_id=user_id,
                    hh_resume_id="conflict-resume-%s" % suffix,
                    title="Conflict resume",
                )
                profile = SearchProfile(
                    user_id=user_id,
                    name="Conflict profile %s" % suffix,
                    is_active=True,
                    next_run_at=now,
                )
                session.add_all((resume, profile))
                await session.flush()
                profile_version = SearchProfileVersion(
                    user_id=user_id,
                    profile_id=profile.id,
                    version=1,
                    queries=["product manager"],
                    target_titles=["Product manager"],
                    hh_area_id="1",
                    hh_area_name="Москва",
                    include_without_salary=True,
                    work_formats=[],
                    resume_id=resume.id,
                )
                session.add(profile_version)
                await session.flush()
                profile.current_version_id = profile_version.id

                reserve_vacancy = Vacancy(
                    user_id=user_id,
                    hh_vacancy_id="conflict-reserve-%s" % suffix,
                    resume_id=resume.id,
                    profile_version_id=profile_version.id,
                    state=VacancyState.PREPARED,
                    title="Reserved vacancy",
                )
                blocked_reserve_vacancy = Vacancy(
                    user_id=user_id,
                    hh_vacancy_id="conflict-blocked-reserve-%s" % suffix,
                    resume_id=resume.id,
                    profile_version_id=profile_version.id,
                    state=VacancyState.PREPARED,
                    title="Blocked reserve vacancy",
                )
                approval_vacancy = Vacancy(
                    user_id=user_id,
                    hh_vacancy_id="conflict-approval-%s" % suffix,
                    resume_id=resume.id,
                    profile_version_id=profile_version.id,
                    state=VacancyState.DELIVERED,
                    title="Approval vacancy",
                    delivery_entitlement_kind=EntitlementKind.PAID,
                    delivered_at=now,
                    telegram_message_id=9100 + suffix,
                )
                claim_vacancy = Vacancy(
                    user_id=user_id,
                    hh_vacancy_id="conflict-claim-%s" % suffix,
                    resume_id=resume.id,
                    profile_version_id=profile_version.id,
                    state=VacancyState.APPROVED,
                    title="Claim vacancy",
                    delivery_entitlement_kind=EntitlementKind.PAID,
                    delivered_at=now,
                    telegram_message_id=9200 + suffix,
                    decided_at=now,
                )
                session.add_all(
                    (
                        reserve_vacancy,
                        blocked_reserve_vacancy,
                        approval_vacancy,
                        claim_vacancy,
                        Subscription(
                            user_id=user_id,
                            kind=EntitlementKind.PAID,
                            state=SubscriptionState.ACTIVE,
                            starts_at=now - timedelta(days=1),
                            ends_at=now + timedelta(days=1),
                        ),
                    )
                )
                await session.flush()
                session.add(
                    SubmissionAttempt(
                        user_id=user_id,
                        vacancy_id=claim_vacancy.id,
                        state=SubmissionState.APPROVED,
                        approved_at=now,
                    )
                )
                tenant_rows[user_id] = {
                    "profile_id": profile.id,
                    "reserve_id": reserve_vacancy.id,
                    "blocked_reserve_id": blocked_reserve_vacancy.id,
                    "approval_id": approval_vacancy.id,
                    "claim_id": claim_vacancy.id,
                }

            unrelated_profile = SearchProfile(
                user_id=unrelated_user_id,
                name="Unrelated profile",
                is_active=True,
                next_run_at=now,
            )
            session.add(unrelated_profile)

    for user_id in (first_user_id, second_user_id):
        assert await entitlements.can_deliver_card(user_id) is True
        assert await entitlements.reserve_trial_card(
            user_id, tenant_rows[user_id]["reserve_id"]
        )

    with pytest.raises(
        HHAuthenticationIncomplete,
        match="manual identity review is required",
    ):
        await service.complete_login(
            third_user_id,
            FakePage(AUTH_SELECTORS, account_identity=raw_identity),
            VALID_STATE,
        )

    async with hh_session_factory() as session:
        accounts = {
            account.user_id: account
            for account in await session.scalars(
                select(HHAccount).where(
                    HHAccount.user_id.in_(
                        (first_user_id, second_user_id, unrelated_user_id)
                    )
                )
            )
        }
        users = {
            user.id: user
            for user in await session.scalars(
                select(User).where(
                    User.id.in_(
                        (
                            first_user_id,
                            second_user_id,
                            third_user_id,
                            unrelated_user_id,
                        )
                    )
                )
            )
        }
        ledgers = list(
            await session.scalars(
                select(TrialIdentity).where(
                    TrialIdentity.user_id.in_(
                        (first_user_id, second_user_id)
                    )
                )
            )
        )
        profiles = {
            profile.user_id: profile
            for profile in await session.scalars(
                select(SearchProfile).where(
                    SearchProfile.user_id.in_(
                        (first_user_id, second_user_id, unrelated_user_id)
                    )
                )
            )
        }
        third_account = await session.scalar(
            select(HHAccount).where(HHAccount.user_id == third_user_id)
        )

    assert third_account is None
    assert len(ledgers) == 2
    for user_id in (first_user_id, second_user_id):
        assert accounts[user_id].state == HHAccountState.REAUTH_REQUIRED
        assert accounts[user_id].last_error_code == "identity_conflict"
        assert getattr(accounts[user_id], "identity_conflicted_at", None) is not None
        assert getattr(users[user_id], "identity_conflicted_at", None) is not None
        assert profiles[user_id].is_active is False
        assert profiles[user_id].next_run_at is None
    assert all(
        getattr(ledger, "identity_conflicted_at", None) is not None
        for ledger in ledgers
    )
    assert getattr(users[third_user_id], "identity_conflicted_at", None) is not None
    assert getattr(users[unrelated_user_id], "identity_conflicted_at", None) is None
    assert accounts[unrelated_user_id].state == HHAccountState.CONNECTED
    assert (
        getattr(accounts[unrelated_user_id], "identity_conflicted_at", None)
        is None
    )
    assert profiles[unrelated_user_id].is_active is True

    restarted_entitlements = EntitlementService(hh_session_factory)
    restarted_submissions = SubmissionService(hh_session_factory)

    class HealthyWorkers:
        async def for_user(self, user_id):
            del user_id
            return WorkerHealth()

    restarted_status = StatusService(
        hh_session_factory,
        worker_health=HealthyWorkers(),
    )
    for user_id in (first_user_id, second_user_id):
        trial = await restarted_entitlements.trial_status(user_id)
        assert trial.eligible is False
        assert trial.remaining_cards == 0
        assert trial.reason == "identity_conflict"
        assert await restarted_entitlements.can_deliver_card(user_id) is False
        with pytest.raises(CardLimitReached, match="identity conflict"):
            await restarted_entitlements.reserve_trial_card(
                user_id,
                tenant_rows[user_id]["blocked_reserve_id"],
            )
        with pytest.raises(CardLimitReached, match="identity conflict"):
            await restarted_entitlements.record_card_delivery(
                user_id,
                tenant_rows[user_id]["reserve_id"],
                9300,
            )
        with pytest.raises(EntitlementRequired):
            await restarted_submissions.approve_vacancy(
                user_id,
                tenant_rows[user_id]["approval_id"],
            )
        with pytest.raises(EntitlementRequired):
            await restarted_submissions.claim_approved_submission(
                user_id,
                tenant_rows[user_id]["claim_id"],
            )
        status = await restarted_status.build_user_status(user_id, now)
        assert status.condition == SearchCondition.ATTENTION
        assert status.hh_state == "identity_conflict"
        assert status.entitlement.blocked is True
        assert status.entitlement.label == (
            "Требуется внимание: конфликт идентичности HH.ru"
        )


@pytest.mark.asyncio
async def test_quarantine_and_authorization_termination_use_one_lock_order(
    hh_session_factory,
):
    """A terminate/quarantine interleaving cannot deadlock or lose quarantine."""

    user_id = uuid.uuid4()
    authorization_id = uuid.uuid4()
    identity_hash = "a" * 64
    async with hh_session_factory() as session:
        async with session.begin():
            session.add(
                User(
                    id=user_id,
                    telegram_id=61031,
                    state=UserState.READY,
                )
            )
            await session.flush()
            session.add(
                HHAccount(
                    user_id=user_id,
                    state=HHAccountState.CONNECTED,
                    auth_generation=1,
                    session_generation=1,
                    hh_identity_version="v1",
                    hh_identity_hash=identity_hash,
                )
            )
            session.add(
                HHAuthorizationSession(
                    id=authorization_id,
                    user_id=user_id,
                    generation=1,
                    nonce_hash=security.hash_token("lock-order-nonce"),
                    runtime_id="runtime-lock-order",
                    status=HHAuthorizationStatus.ACTIVE,
                    expires_at=datetime.now(timezone.utc)
                    + timedelta(minutes=5),
                )
            )

    role = contextvars.ContextVar("quarantine_lock_order_role", default=None)
    quarantine_before_authorization = asyncio.Event()
    terminate_has_authorization = asyncio.Event()
    release_quarantine = asyncio.Event()

    def selected_entity(statement):
        descriptions = getattr(statement, "column_descriptions", ())
        return descriptions[0].get("entity") if descriptions else None

    class PausingSession(AsyncSession):
        async def scalars(self, statement, *args, **kwargs):
            if (
                role.get() == "quarantine"
                and selected_entity(statement) is HHAuthorizationSession
                and getattr(statement, "_for_update_arg", None) is not None
            ):
                quarantine_before_authorization.set()
                await release_quarantine.wait()
            return await super().scalars(statement, *args, **kwargs)

        async def scalar(self, statement, *args, **kwargs):
            result = await super().scalar(statement, *args, **kwargs)
            if (
                role.get() == "terminate"
                and selected_entity(statement) is HHAuthorizationSession
                and getattr(statement, "_for_update_arg", None) is not None
            ):
                terminate_has_authorization.set()
            return result

    pausing_factory = async_sessionmaker(
        hh_session_factory.kw["bind"],
        class_=PausingSession,
        expire_on_commit=False,
    )
    service = HHSessions(
        pausing_factory,
        public_base_url="https://accounts.example.test",
    )
    conflict = _HHIdentityConflictDetected(
        user_id,
        (("v1", identity_hash), ("v2", "b" * 64)),
    )

    async def quarantine():
        token = role.set("quarantine")
        try:
            return await service._quarantine_identity_conflict(conflict)
        finally:
            role.reset(token)

    async def terminate():
        token = role.set("terminate")
        try:
            return await service._terminate_authorization(
                authorization_id,
                user_id,
                1,
                HHAuthorizationStatus.FAILED,
            )
        finally:
            role.reset(token)

    quarantine_task = asyncio.create_task(quarantine())
    await asyncio.wait_for(quarantine_before_authorization.wait(), timeout=2)
    terminate_task = asyncio.create_task(terminate())
    terminate_reached_authorization_while_quarantine_held = False
    try:
        await asyncio.wait_for(
            terminate_has_authorization.wait(),
            timeout=0.1,
        )
        terminate_reached_authorization_while_quarantine_held = True
    except asyncio.TimeoutError:
        pass
    finally:
        release_quarantine.set()

    results = await asyncio.wait_for(
        asyncio.gather(
            quarantine_task,
            terminate_task,
            return_exceptions=True,
        ),
        timeout=5,
    )
    assert terminate_reached_authorization_while_quarantine_held is False
    assert not [result for result in results if isinstance(result, BaseException)]
    quarantined_ids, _ = results
    assert quarantined_ids == (user_id,)
    assert terminate_has_authorization.is_set()

    async with hh_session_factory() as session:
        user = await session.get(User, user_id)
        account = await session.scalar(
            select(HHAccount).where(HHAccount.user_id == user_id)
        )
    assert user.identity_conflicted_at is not None
    assert account.identity_conflicted_at is not None
    assert account.state == HHAccountState.REAUTH_REQUIRED

    restarted_entitlements = EntitlementService(hh_session_factory)
    assert await restarted_entitlements.can_deliver_card(user_id) is False


@pytest.mark.asyncio
async def test_quarantine_retries_postgresql_deadlock_and_commits_attention(
    hh_session_factory,
    monkeypatch,
):
    user_id = uuid.uuid4()
    identity_hash = "c" * 64
    async with hh_session_factory() as session:
        async with session.begin():
            session.add(
                User(
                    id=user_id,
                    telegram_id=61032,
                    state=UserState.READY,
                )
            )
            await session.flush()
            session.add(
                HHAccount(
                    user_id=user_id,
                    state=HHAccountState.CONNECTED,
                    hh_identity_version="v1",
                    hh_identity_hash=identity_hash,
                )
            )

    service = HHSessions(
        hh_session_factory,
        public_base_url="https://accounts.example.test",
    )
    conflict = _HHIdentityConflictDetected(
        user_id,
        (("v1", identity_hash), ("v2", "d" * 64)),
    )
    original = service._quarantine_identity_conflict_once
    attempts = 0
    delays = []

    class SyntheticDeadlock(Exception):
        sqlstate = "40P01"

    async def flaky_quarantine(value):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise OperationalError(
                "UPDATE users",
                {},
                SyntheticDeadlock("synthetic deadlock"),
            )
        return await original(value)

    async def capture_sleep(delay):
        delays.append(delay)

    monkeypatch.setattr(
        service,
        "_quarantine_identity_conflict_once",
        flaky_quarantine,
    )
    monkeypatch.setattr("app.services.hh_sessions.asyncio.sleep", capture_sleep)

    assert await service._quarantine_identity_conflict(conflict) == (user_id,)
    assert attempts == 3
    assert len(delays) == 2
    assert all(0 < delay <= 0.5 for delay in delays)

    async with hh_session_factory() as session:
        user = await session.get(User, user_id)
        account = await session.scalar(
            select(HHAccount).where(HHAccount.user_id == user_id)
        )
    assert user.identity_conflicted_at is not None
    assert account.identity_conflicted_at is not None
    assert account.state == HHAccountState.REAUTH_REQUIRED


@pytest.mark.asyncio
async def test_quarantine_retry_exhaustion_raises_manual_attention(
    hh_sessions,
    monkeypatch,
):
    service, user_id, _ = hh_sessions
    attempts = 0
    delays = []

    class SyntheticSerializationFailure(Exception):
        sqlstate = "40001"

    async def unavailable_quarantine(_conflict):
        nonlocal attempts
        attempts += 1
        raise OperationalError(
            "UPDATE users",
            {},
            SyntheticSerializationFailure("synthetic serialization failure"),
        )

    async def capture_sleep(delay):
        delays.append(delay)

    monkeypatch.setattr(
        service,
        "_quarantine_identity_conflict_once",
        unavailable_quarantine,
    )
    monkeypatch.setattr("app.services.hh_sessions.asyncio.sleep", capture_sleep)
    conflict = _HHIdentityConflictDetected(
        user_id,
        (("v1", "e" * 64), ("v2", "f" * 64)),
    )

    with pytest.raises(
        HHAuthenticationIncomplete,
        match="manual identity review is required",
    ):
        await service._quarantine_identity_conflict(conflict)
    assert attempts == 3
    assert len(delays) == 2


@pytest.mark.asyncio
async def test_removed_referenced_identity_version_blocks_new_binding(
    hh_sessions, monkeypatch
):
    service, first_user_id, second_user_id = hh_sessions
    raw_identity = "stable-applicant-removed-version"
    await service.complete_login(
        first_user_id,
        FakePage(AUTH_SELECTORS, account_identity=raw_identity),
        VALID_STATE,
    )

    encryption_key = base64.urlsafe_b64encode(b"h" * 32).decode().rstrip("=")
    v2_key = base64.urlsafe_b64encode(b"j" * 32).decode().rstrip("=")
    monkeypatch.setattr(
        security,
        "get_settings",
        lambda: SimpleNamespace(
            session_encryption_keys="v1:%s" % encryption_key,
            session_encryption_active_version="v1",
            hh_identity_hmac_keys="v2:%s" % v2_key,
            hh_identity_hmac_active_version="v2",
        ),
    )

    with pytest.raises(
        HHAuthenticationIncomplete,
        match="key version is unavailable",
    ):
        await service.complete_login(
            second_user_id,
            FakePage(AUTH_SELECTORS, account_identity=raw_identity),
            VALID_STATE,
        )


@pytest.mark.asyncio
async def test_identity_candidate_locks_serialize_cross_version_bindings(
    hh_sessions, hh_session_factory, monkeypatch
):
    service, first_user_id, second_user_id = hh_sessions
    raw_identity = "stable-applicant-concurrent-rotation"
    v1_key = base64.urlsafe_b64encode(b"i" * 32).decode().rstrip("=")
    v2_key = base64.urlsafe_b64encode(b"j" * 32).decode().rstrip("=")
    v1_settings = SimpleNamespace(
        hh_identity_hmac_keys="v1:%s,v2:%s" % (v1_key, v2_key),
        hh_identity_hmac_active_version="v1",
    )
    v2_settings = SimpleNamespace(
        hh_identity_hmac_keys="v1:%s,v2:%s" % (v1_key, v2_key),
        hh_identity_hmac_active_version="v2",
    )
    task_settings = contextvars.ContextVar(
        "hh_identity_test_settings", default=v2_settings
    )
    monkeypatch.setattr(
        security, "get_settings", lambda: task_settings.get()
    )

    first_session = hh_session_factory()
    await first_session.begin()
    second_started = asyncio.Event()
    second_task = None
    try:
        first_user = await first_session.scalar(
            select(User)
            .where(User.id == first_user_id)
            .with_for_update()
        )
        first_token = task_settings.set(v1_settings)
        try:
            first_account, first_fingerprint = (
                await service._select_identity_fingerprint(
                    first_session, first_user, raw_identity
                )
            )
        finally:
            task_settings.reset(first_token)
        assert first_account is None

        async def bind_second():
            second_token = task_settings.set(v2_settings)
            try:
                async with hh_session_factory() as second_session:
                    async with second_session.begin():
                        second_user = await second_session.scalar(
                            select(User)
                            .where(User.id == second_user_id)
                            .with_for_update()
                        )
                        second_started.set()
                        second_account, second_fingerprint = (
                            await service._select_identity_fingerprint(
                                second_session,
                                second_user,
                                raw_identity,
                            )
                        )
                        assert second_account is None
                        second_session.add(
                            HHAccount(
                                user_id=second_user_id,
                                state=HHAccountState.CONNECTED,
                                hh_identity_version=(
                                    second_fingerprint.version
                                ),
                                hh_identity_hash=second_fingerprint.digest,
                            )
                        )
                        return second_fingerprint
            finally:
                task_settings.reset(second_token)

        second_task = asyncio.create_task(bind_second())
        await second_started.wait()
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(
                asyncio.shield(second_task),
                timeout=0.1,
            )

        first_session.add(
            HHAccount(
                user_id=first_user_id,
                state=HHAccountState.CONNECTED,
                hh_identity_version=first_fingerprint.version,
                hh_identity_hash=first_fingerprint.digest,
            )
        )
        await first_session.commit()
        second_fingerprint = await asyncio.wait_for(second_task, timeout=2)
        assert second_fingerprint == first_fingerprint
    finally:
        if first_session.in_transaction():
            await first_session.rollback()
        await first_session.close()
        if second_task is not None and not second_task.done():
            second_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await second_task


@pytest.mark.asyncio
async def test_authenticated_login_without_stable_account_identity_fails_closed(
    hh_sessions, hh_session_factory
):
    service, user_id, _ = hh_sessions

    with pytest.raises(HHAuthenticationIncomplete):
        await service.complete_login(
            user_id,
            FakePage(AUTH_SELECTORS, account_identity=None),
            VALID_STATE,
        )

    async with hh_session_factory() as session:
        account = await session.scalar(
            select(HHAccount).where(HHAccount.user_id == user_id)
        )
    assert account is None or account.encrypted_session is None


@pytest.mark.asyncio
async def test_explicit_captcha_pauses_only_owner_and_never_uses_missing_description(
    hh_sessions, hh_session_factory
):
    service, user_id, other_user_id = hh_sessions
    async with hh_session_factory() as session:
        async with session.begin():
            session.add_all(
                [
                    SearchProfile(user_id=user_id, name="Owner", is_active=True),
                    SearchProfile(user_id=other_user_id, name="Other", is_active=True),
                ]
            )

    page = FakePage({'iframe[src*="captcha"]'})
    with pytest.raises(HHCaptchaRequired):
        await service.complete_login(user_id, page, VALID_STATE)

    async with hh_session_factory() as session:
        owner_account = await session.scalar(
            select(HHAccount).where(HHAccount.user_id == user_id)
        )
        profiles = list(
            await session.scalars(
                select(SearchProfile).order_by(SearchProfile.name)
            )
        )
    assert owner_account.state == HHAccountState.CAPTCHA
    assert {profile.name: profile.is_active for profile in profiles} == {
        "Other": True,
        "Owner": False,
    }


@pytest.mark.asyncio
async def test_invalid_saved_session_and_disconnect_are_owner_only_and_atomic(
    hh_sessions, hh_session_factory
):
    service, user_id, other_user_id = hh_sessions
    await service.complete_login(
        user_id,
        FakePage(AUTH_SELECTORS),
        VALID_STATE,
    )
    await service.complete_login(
        other_user_id,
        FakePage(AUTH_SELECTORS),
        VALID_STATE,
    )
    async with hh_session_factory() as session:
        async with session.begin():
            session.add_all(
                [
                    SearchProfile(user_id=user_id, name="Owner", is_active=True),
                    SearchProfile(user_id=other_user_id, name="Other", is_active=True),
                ]
            )

    browser = FakeBrowser([FakePage()], [VALID_STATE])
    assert await service.validate_saved_session(user_id, browser) is False

    async with hh_session_factory() as session:
        owner = await session.scalar(
            select(HHAccount).where(HHAccount.user_id == user_id)
        )
        other = await session.scalar(
            select(HHAccount).where(HHAccount.user_id == other_user_id)
        )
        profiles = {
            row.name: row.is_active
            for row in await session.scalars(select(SearchProfile))
        }
    assert owner.state.value == "reauth_required"
    assert other.state == HHAccountState.CONNECTED
    assert profiles == {"Owner": False, "Other": True}

    await service.disconnect(user_id)
    async with hh_session_factory() as session:
        owner = await session.scalar(
            select(HHAccount).where(HHAccount.user_id == user_id)
        )
        other = await session.scalar(
            select(HHAccount).where(HHAccount.user_id == other_user_id)
        )
        audits = list(
            await session.scalars(
                select(AuditEvent).where(AuditEvent.user_id == user_id)
            )
        )
    assert owner.state == HHAccountState.DELETED
    assert owner.encrypted_session is None
    assert other.encrypted_session is not None
    assert all("private-cookie" not in json.dumps(row.details or {}) for row in audits)


@pytest.mark.asyncio
async def test_corrupt_encrypted_state_becomes_reauth_required_for_owner_only(
    hh_sessions, hh_session_factory
):
    service, user_id, other_user_id = hh_sessions
    await service.complete_login(
        user_id,
        FakePage(AUTH_SELECTORS),
        VALID_STATE,
    )
    async with hh_session_factory() as session:
        async with session.begin():
            account = await session.scalar(
                select(HHAccount).where(HHAccount.user_id == user_id)
            )
            account.encrypted_session = "v1.corrupt"
            session.add_all(
                [
                    SearchProfile(user_id=user_id, name="Owner corrupt", is_active=True),
                    SearchProfile(user_id=other_user_id, name="Other safe", is_active=True),
                ]
            )

    browser = FakeBrowser([], [])
    assert await service.validate_saved_session(user_id, browser) is False

    async with hh_session_factory() as session:
        account = await session.scalar(
            select(HHAccount).where(HHAccount.user_id == user_id)
        )
        profiles = {
            row.name: row.is_active
            for row in await session.scalars(select(SearchProfile))
        }
    assert account.state.value == "reauth_required"
    assert profiles == {"Owner corrupt": False, "Other safe": True}
    assert browser.contexts == []


@pytest.mark.asyncio
async def test_each_browser_operation_uses_and_closes_a_fresh_context(hh_sessions):
    service, user_id, other_user_id = hh_sessions
    browser = FakeBrowser(
        [
            FakePage(AUTH_SELECTORS),
            FakePage(AUTH_SELECTORS),
        ],
        [VALID_STATE, VALID_STATE],
    )

    first = await service.authorize_in_fresh_context(user_id, browser)
    second = await service.authorize_in_fresh_context(other_user_id, browser)

    assert first is True and second is True
    assert len(browser.contexts) == 2
    assert browser.contexts[0] is not browser.contexts[1]
    assert browser.context_options == [{}, {}]
    assert all(context.closed for context in browser.contexts)


@pytest.mark.asyncio
async def test_web_login_session_cannot_cross_tenants_and_closes_context(
    hh_session_factory,
):
    async with hh_session_factory() as session:
        async with session.begin():
            owner = User(telegram_id=61801, state=UserState.HH_PENDING)
            other = User(telegram_id=61802, state=UserState.HH_PENDING)
            session.add_all([owner, other])
        owner_id, other_id = owner.id, other.id
    browser = FakeBrowser(
        [FakePage(AUTH_SELECTORS)],
        [VALID_STATE],
    )
    service = HHSessions(
        hh_session_factory,
        public_base_url="https://accounts.example.test",
        browser=browser,
    )

    await service.begin_web_login(owner_id, "s" * 32)
    with pytest.raises(HHAuthenticationIncomplete):
        await service.complete_web_login(other_id, "s" * 32)
    assert browser.contexts[0].closed is False

    await service.disconnect(owner_id)
    assert browser.contexts[0].closed is True
    with pytest.raises(HHAuthenticationIncomplete):
        await service.complete_web_login(owner_id, "s" * 32)

    second_browser = FakeBrowser(
        [FakePage(AUTH_SELECTORS)],
        [VALID_STATE],
    )
    service._browser = second_browser
    await service.begin_web_login(owner_id, "z" * 32)
    await service.complete_web_login(owner_id, "z" * 32)

    assert second_browser.contexts[0].closed is True
    assert await service.load_storage_state(owner_id) == VALID_STATE
    with pytest.raises(HHAuthenticationIncomplete):
        await service.complete_web_login(owner_id, "s" * 32)


@pytest.mark.asyncio
async def test_unfinished_web_login_context_expires_and_closes(
    hh_session_factory,
):
    async with hh_session_factory() as session:
        async with session.begin():
            owner = User(telegram_id=61803, state=UserState.HH_PENDING)
            session.add(owner)
        owner_id = owner.id
    browser = FakeBrowser([FakePage()], [{"cookies": [], "origins": []}])
    service = HHSessions(
        hh_session_factory,
        public_base_url="https://accounts.example.test",
        browser=browser,
        interactive_session_ttl_seconds=0.01,
    )

    await service.begin_web_login(owner_id, "e" * 32)
    await asyncio.sleep(0.03)

    assert browser.contexts[0].closed is True
    with pytest.raises(HHAuthenticationIncomplete):
        await service.complete_web_login(owner_id, "e" * 32)


class FakeDisplayOrchestrator:
    def __init__(self):
        self.requests = []
        self.destroyed = []
        self.closed = False
        self.snapshot_entered = asyncio.Event()
        self.snapshot_release = asyncio.Event()
        self.block_snapshot = False
        self.fail_destroy_once = set()
        self.fail_snapshot = False
        self.close_error = None
        self.create_entered = asyncio.Event()
        self.create_release = asyncio.Event()
        self.block_create = False
        self.fail_create = False

    async def create(self, request):
        self.create_entered.set()
        if self.block_create:
            await self.create_release.wait()
        if self.fail_create:
            raise RuntimeError("injected create failure")
        self.requests.append(request)
        return DisplaySessionHandle(
            runtime_id="runtime-%s" % len(self.requests),
            display_url=(
                "https://display.example.test/session/%s"
                "#access=display-access-token-123456"
            )
            % len(self.requests),
        )

    async def snapshot(self, runtime_id):
        if self.fail_snapshot:
            raise RuntimeError("injected snapshot failure")
        self.snapshot_entered.set()
        if self.block_snapshot:
            await self.snapshot_release.wait()
        return DisplaySnapshot(
            current_url="https://hh.ru/applicant/resumes",
            visible_markers=frozenset(
                {"applicant-account", "applicant-resumes"}
            ),
            storage_state=VALID_STATE,
            account_identity="applicant-test-account",
        )

    async def destroy(self, runtime_id):
        if runtime_id in self.fail_destroy_once:
            self.fail_destroy_once.remove(runtime_id)
            raise RuntimeError("injected destroy failure")
        self.destroyed.append(runtime_id)

    async def aclose(self):
        self.closed = True
        if self.close_error is not None:
            raise self.close_error


@pytest.mark.asyncio
async def test_destroy_user_runtimes_requires_ack_and_scrubs_runtime_metadata(
    hh_session_factory,
):
    async with hh_session_factory() as session:
        async with session.begin():
            user = User(telegram_id=61809, state=UserState.SUSPENDED)
            session.add(user)
            await session.flush()
            authorization = HHAuthorizationSession(
                user_id=user.id,
                generation=1,
                nonce_hash="a" * 64,
                runtime_id="runtime-delete",
                status=HHAuthorizationStatus.ACTIVE,
                expires_at=await session.scalar(select(func.clock_timestamp()))
                + timedelta(minutes=15),
            )
            session.add(authorization)
        user_id = user.id
    orchestrator = FakeDisplayOrchestrator()
    orchestrator.fail_destroy_once.add("runtime-delete")
    service = HHSessions(
        hh_session_factory,
        public_base_url="https://accounts.example.test",
        display_orchestrator=orchestrator,
    )

    with pytest.raises(HHRuntimeDestructionPending):
        await service.destroy_user_runtimes(user_id)

    async with hh_session_factory() as session:
        pending = await session.scalar(
            select(HHAuthorizationSession).where(
                HHAuthorizationSession.user_id == user_id
            )
        )
    assert pending.destroy_pending is True
    assert pending.runtime_id == "runtime-delete"
    assert pending.destroy_last_error == "RuntimeError"

    await service.destroy_user_runtimes(user_id)

    async with hh_session_factory() as session:
        destroyed = await session.scalar(
            select(HHAuthorizationSession).where(
                HHAuthorizationSession.user_id == user_id
            )
        )
    assert orchestrator.destroyed == ["runtime-delete"]
    assert destroyed.destroy_pending is False
    assert destroyed.destroyed_at is not None
    assert destroyed.runtime_id is None
    assert destroyed.destroy_last_error is None


@pytest.mark.asyncio
async def test_runtime_creation_boundary_precedes_destroy_without_pool_starvation(
    hh_session_factory,
):
    async with hh_session_factory() as session:
        async with session.begin():
            user = User(telegram_id=61808, state=UserState.HH_PENDING)
            session.add(user)
        user_id = user.id
    orchestrator = FakeDisplayOrchestrator()
    orchestrator.block_create = True
    service = HHSessions(
        hh_session_factory,
        public_base_url="https://accounts.example.test",
        display_orchestrator=orchestrator,
    )
    creation = asyncio.create_task(service.begin_web_login(user_id, "z" * 32))
    await orchestrator.create_entered.wait()
    destruction = asyncio.create_task(service.destroy_user_runtimes(user_id))
    await asyncio.sleep(0.05)
    assert not destruction.done()

    orchestrator.create_release.set()
    handle = await asyncio.wait_for(creation, timeout=3)
    await asyncio.wait_for(destruction, timeout=3)

    assert orchestrator.destroyed == [handle.runtime_id]
    async with hh_session_factory() as session:
        authorization = await session.scalar(
            select(HHAuthorizationSession).where(
                HHAuthorizationSession.user_id == user_id
            )
        )
    assert authorization.runtime_id is None
    assert authorization.destroy_pending is False


@pytest.mark.asyncio
async def test_cancelled_runtime_create_is_reaped_before_boundary_release(
    hh_session_factory,
):
    async with hh_session_factory() as session:
        async with session.begin():
            user = User(telegram_id=61807, state=UserState.HH_PENDING)
            session.add(user)
        user_id = user.id
    orchestrator = FakeDisplayOrchestrator()
    orchestrator.block_create = True
    service = HHSessions(
        hh_session_factory,
        public_base_url="https://accounts.example.test",
        display_orchestrator=orchestrator,
    )
    creation = asyncio.create_task(service.begin_web_login(user_id, "y" * 32))
    await orchestrator.create_entered.wait()
    creation.cancel()
    orchestrator.create_release.set()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(creation, timeout=3)

    await service.destroy_user_runtimes(user_id)
    assert orchestrator.destroyed == ["runtime-1"]


@pytest.mark.asyncio
async def test_orchestrated_login_is_durable_hashed_and_destroyed_after_completion(
    hh_session_factory,
):
    async with hh_session_factory() as session:
        async with session.begin():
            user = User(telegram_id=61810, state=UserState.HH_PENDING)
            session.add(user)
        user_id = user.id
    orchestrator = FakeDisplayOrchestrator()
    service = HHSessions(
        hh_session_factory,
        public_base_url="https://accounts.example.test",
        display_orchestrator=orchestrator,
    )
    nonce = "n" * 32

    handle = await service.begin_web_login(user_id, nonce)
    async with hh_session_factory() as session:
        authorization = await session.get(
            HHAuthorizationSession, handle.authorization_session_id
        )
    assert authorization.status == HHAuthorizationStatus.ACTIVE
    assert authorization.nonce_hash == security.hash_token(nonce)
    assert nonce not in authorization.nonce_hash

    await service.complete_web_login(
        user_id, nonce, handle.authorization_session_id
    )

    assert await service.load_storage_state(user_id) == VALID_STATE
    assert orchestrator.destroyed == [handle.runtime_id]
    async with hh_session_factory() as session:
        authorization = await session.get(
            HHAuthorizationSession, handle.authorization_session_id
        )
        account = await session.scalar(
            select(HHAccount).where(HHAccount.user_id == user_id)
        )
    assert authorization.status == HHAuthorizationStatus.COMPLETED
    assert account.session_generation == authorization.generation
    assert account.session_ciphertext_hash == security.hash_token(
        account.encrypted_session
    )
    assert account.hh_identity_hash is not None


@pytest.mark.asyncio
async def test_disconnect_wins_snapshot_race_and_prevents_state_resurrection(
    hh_session_factory,
):
    async with hh_session_factory() as session:
        async with session.begin():
            user = User(telegram_id=61811, state=UserState.HH_PENDING)
            session.add(user)
        user_id = user.id
    orchestrator = FakeDisplayOrchestrator()
    orchestrator.block_snapshot = True
    service = HHSessions(
        hh_session_factory,
        public_base_url="https://accounts.example.test",
        display_orchestrator=orchestrator,
    )
    nonce = "r" * 32
    handle = await service.begin_web_login(user_id, nonce)
    completion = asyncio.create_task(
        service.complete_web_login(
            user_id, nonce, handle.authorization_session_id
        )
    )
    await orchestrator.snapshot_entered.wait()

    await service.disconnect(user_id)
    orchestrator.snapshot_release.set()
    with pytest.raises(HHAuthenticationIncomplete):
        await completion

    async with hh_session_factory() as session:
        account = await session.scalar(
            select(HHAccount).where(HHAccount.user_id == user_id)
        )
        authorization = await session.get(
            HHAuthorizationSession, handle.authorization_session_id
        )
    assert account.state == HHAccountState.DELETED
    assert account.encrypted_session is None
    assert authorization.status == HHAuthorizationStatus.REVOKED
    assert handle.runtime_id in orchestrator.destroyed


@pytest.mark.asyncio
async def test_global_and_owner_display_quotas_release_after_disconnect(
    hh_session_factory,
):
    async with hh_session_factory() as session:
        async with session.begin():
            owner = User(telegram_id=61812, state=UserState.HH_PENDING)
            other = User(telegram_id=61813, state=UserState.HH_PENDING)
            session.add_all([owner, other])
        owner_id, other_id = owner.id, other.id
    orchestrator = FakeDisplayOrchestrator()
    service = HHSessions(
        hh_session_factory,
        public_base_url="https://accounts.example.test",
        display_orchestrator=orchestrator,
        max_global_sessions=1,
    )

    await service.begin_web_login(owner_id, "a" * 32)
    with pytest.raises(HHBrowserUnavailable):
        await service.begin_web_login(other_id, "b" * 32)
    with pytest.raises(HHBrowserUnavailable):
        await service.begin_web_login(owner_id, "c" * 32)

    await service.disconnect(owner_id)
    handle = await service.begin_web_login(other_id, "d" * 32)
    assert handle.runtime_id == "runtime-2"


@pytest.mark.asyncio
async def test_cleanup_is_bounded_and_removes_retained_tokens(
    hh_session_factory,
):
    old = datetime.now(timezone.utc) - timedelta(days=3)
    async with hh_session_factory() as session:
        async with session.begin():
            user = User(telegram_id=61814, state=UserState.HH_PENDING)
            session.add(user)
            await session.flush()
            account = HHAccount(user_id=user.id, auth_generation=1)
            session.add(account)
            session.add(
                HHAuthorizationSession(
                    user_id=user.id,
                    generation=1,
                    nonce_hash=security.hash_token("cleanup-nonce"),
                    runtime_id="runtime-cleanup",
                    status=HHAuthorizationStatus.ACTIVE,
                    expires_at=old,
                )
            )
            for index in range(2):
                session.add(
                    HHLoginToken(
                        user_id=user.id,
                        token_hash=security.hash_token(
                            "retained-token-%s" % index
                        ),
                        expires_at=old,
                        consumed_at=old,
                    )
                )
    orchestrator = FakeDisplayOrchestrator()
    service = HHSessions(
        hh_session_factory,
        public_base_url="https://accounts.example.test",
        display_orchestrator=orchestrator,
    )

    assert await service.cleanup_expired(limit=1) == 1
    assert orchestrator.destroyed == ["runtime-cleanup"]
    assert await service.cleanup_expired(limit=1) == 1

    async with hh_session_factory() as session:
        authorization = await session.scalar(select(HHAuthorizationSession))
        token_count = await session.scalar(select(func.count(HHLoginToken.id)))
    assert authorization.status == HHAuthorizationStatus.EXPIRED
    assert token_count == 1


@pytest.mark.asyncio
async def test_destroy_outbox_retries_failures_without_blocking_other_runtimes(
    hh_session_factory,
):
    old = datetime.now(timezone.utc) - timedelta(minutes=1)
    async with hh_session_factory() as session:
        async with session.begin():
            first = User(telegram_id=61815, state=UserState.HH_PENDING)
            second = User(telegram_id=61816, state=UserState.HH_PENDING)
            session.add_all([first, second])
            await session.flush()
            rows = [
                HHAuthorizationSession(
                    user_id=first.id,
                    generation=1,
                    nonce_hash=security.hash_token("destroy-first"),
                    runtime_id="runtime-destroy-first",
                    status=HHAuthorizationStatus.ACTIVE,
                    expires_at=old,
                ),
                HHAuthorizationSession(
                    user_id=second.id,
                    generation=1,
                    nonce_hash=security.hash_token("destroy-second"),
                    runtime_id="runtime-destroy-second",
                    status=HHAuthorizationStatus.ACTIVE,
                    expires_at=old,
                ),
            ]
            session.add_all(rows)
    orchestrator = FakeDisplayOrchestrator()
    orchestrator.fail_destroy_once.add("runtime-destroy-first")
    service = HHSessions(
        hh_session_factory,
        public_base_url="https://accounts.example.test",
        display_orchestrator=orchestrator,
    )

    await service.cleanup_expired(limit=10)

    async with hh_session_factory() as session:
        first_row = await session.scalar(
            select(HHAuthorizationSession).where(
                HHAuthorizationSession.runtime_id == "runtime-destroy-first"
            )
        )
        second_row = await session.scalar(
            select(HHAuthorizationSession).where(
                HHAuthorizationSession.runtime_id == "runtime-destroy-second"
            )
        )
    assert first_row.destroy_pending is True
    assert first_row.destroy_attempts == 1
    assert first_row.destroyed_at is None
    assert second_row.destroy_pending is False
    assert second_row.destroyed_at is not None
    assert orchestrator.destroyed == ["runtime-destroy-second"]

    await service.cleanup_expired(limit=10)
    async with hh_session_factory() as session:
        first_row = await session.scalar(
            select(HHAuthorizationSession).where(
                HHAuthorizationSession.runtime_id == "runtime-destroy-first"
            )
        )
    assert first_row.destroy_pending is False
    assert first_row.destroyed_at is not None
    assert orchestrator.destroyed[-1] == "runtime-destroy-first"


@pytest.mark.asyncio
async def test_shutdown_and_quarantine_lock_authorizations_in_primary_key_order(
    hh_session_factory,
):
    """Shutdown must not deadlock quarantine by scanning authorization rows."""

    low_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
    high_id = uuid.UUID("ffffffff-ffff-ffff-ffff-fffffffffff0")
    first_user_id = uuid.uuid4()
    second_user_id = uuid.uuid4()
    first_hash = "1" * 64
    second_hash = "2" * 64
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=5)
    async with hh_session_factory() as session:
        async with session.begin():
            session.add_all(
                [
                    User(
                        id=first_user_id,
                        telegram_id=61821,
                        state=UserState.READY,
                    ),
                    User(
                        id=second_user_id,
                        telegram_id=61822,
                        state=UserState.READY,
                    ),
                ]
            )
            await session.flush()
            session.add_all(
                [
                    HHAccount(
                        user_id=first_user_id,
                        state=HHAccountState.CONNECTED,
                        hh_identity_version="v1",
                        hh_identity_hash=first_hash,
                    ),
                    HHAccount(
                        user_id=second_user_id,
                        state=HHAccountState.CONNECTED,
                        hh_identity_version="v2",
                        hh_identity_hash=second_hash,
                    ),
                ]
            )
            session.add(
                HHAuthorizationSession(
                    id=high_id,
                    user_id=first_user_id,
                    generation=1,
                    nonce_hash=security.hash_token("shutdown-high-first"),
                    runtime_id="runtime-shutdown-high",
                    status=HHAuthorizationStatus.ACTIVE,
                    expires_at=expires_at,
                )
            )
            await session.flush()
            session.add(
                HHAuthorizationSession(
                    id=low_id,
                    user_id=second_user_id,
                    generation=1,
                    nonce_hash=security.hash_token("shutdown-low-second"),
                    runtime_id="runtime-shutdown-low",
                    status=HHAuthorizationStatus.ACTIVE,
                    expires_at=expires_at,
                )
            )

    async with hh_session_factory() as session:
        async with session.begin():
            await session.execute(text("SET LOCAL enable_indexscan = off"))
            await session.execute(text("SET LOCAL enable_bitmapscan = off"))
            scan_order = list(
                await session.scalars(
                    select(HHAuthorizationSession.id).where(
                        HHAuthorizationSession.status
                        == HHAuthorizationStatus.ACTIVE
                    )
                )
            )
    assert scan_order == [high_id, low_id]
    assert scan_order != sorted(scan_order)

    role = contextvars.ContextVar("shutdown_quarantine_role", default=None)
    quarantine_holds_low = asyncio.Event()
    release_quarantine = asyncio.Event()
    shutdown_query_started = asyncio.Event()
    quarantine_paused = False
    shutdown_pid = {}
    database_errors = []

    def selected_entity(statement):
        descriptions = getattr(statement, "column_descriptions", ())
        return descriptions[0].get("entity") if descriptions else None

    class InterleavingSession(AsyncSession):
        async def scalars(self, statement, *args, **kwargs):
            nonlocal quarantine_paused
            authorization_lock = (
                selected_entity(statement) is HHAuthorizationSession
                and getattr(statement, "_for_update_arg", None) is not None
            )
            if (
                role.get() == "quarantine"
                and authorization_lock
                and not quarantine_paused
            ):
                quarantine_paused = True
                await self.execute(
                    select(HHAuthorizationSession.id)
                    .where(HHAuthorizationSession.id == low_id)
                    .with_for_update()
                )
                quarantine_holds_low.set()
                await release_quarantine.wait()
            elif role.get() == "shutdown" and authorization_lock:
                await self.execute(text("SET LOCAL enable_indexscan = off"))
                await self.execute(text("SET LOCAL enable_bitmapscan = off"))
                shutdown_pid["value"] = await self.scalar(
                    select(func.pg_backend_pid())
                )
                shutdown_query_started.set()
            try:
                return await super().scalars(statement, *args, **kwargs)
            except DBAPIError as exc:
                database_errors.append(exc)
                raise

    interleaving_factory = async_sessionmaker(
        hh_session_factory.kw["bind"],
        class_=InterleavingSession,
        expire_on_commit=False,
    )
    orchestrator = FakeDisplayOrchestrator()
    service = HHSessions(
        interleaving_factory,
        public_base_url="https://accounts.example.test",
        display_orchestrator=orchestrator,
    )
    conflict = _HHIdentityConflictDetected(
        first_user_id,
        (("v1", first_hash), ("v2", second_hash)),
    )

    async def quarantine():
        token = role.set("quarantine")
        try:
            return await service._quarantine_identity_conflict(conflict)
        finally:
            role.reset(token)

    async def shutdown():
        token = role.set("shutdown")
        try:
            return await service.shutdown()
        finally:
            role.reset(token)

    quarantine_task = asyncio.create_task(quarantine())
    await asyncio.wait_for(quarantine_holds_low.wait(), timeout=2)
    shutdown_task = asyncio.create_task(shutdown())
    await asyncio.wait_for(shutdown_query_started.wait(), timeout=2)

    deadline = asyncio.get_running_loop().time() + 2
    while True:
        async with hh_session_factory() as session:
            blockers = await session.scalar(
                text("SELECT pg_blocking_pids(:pid)"),
                {"pid": shutdown_pid["value"]},
            )
        if blockers:
            break
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("shutdown did not block on quarantine")
        await asyncio.sleep(0.01)

    release_quarantine.set()
    results = await asyncio.wait_for(
        asyncio.gather(
            quarantine_task,
            shutdown_task,
            return_exceptions=True,
        ),
        timeout=5,
    )

    assert database_errors == []
    assert not [result for result in results if isinstance(result, BaseException)]
    assert results[0] == tuple(sorted((first_user_id, second_user_id)))
    assert orchestrator.closed is True

    async with hh_session_factory() as session:
        users = list(
            await session.scalars(
                select(User)
                .where(User.id.in_((first_user_id, second_user_id)))
                .order_by(User.id)
            )
        )
        authorizations = list(
            await session.scalars(
                select(HHAuthorizationSession).order_by(
                    HHAuthorizationSession.id
                )
            )
        )
    assert all(user.identity_conflicted_at is not None for user in users)
    assert all(
        authorization.status == HHAuthorizationStatus.REVOKED
        for authorization in authorizations
    )


@pytest.mark.asyncio
async def test_shutdown_closes_display_when_destroy_reconciliation_fails(
    hh_session_factory,
    monkeypatch,
):
    async with hh_session_factory() as session:
        async with session.begin():
            user = User(telegram_id=61823, state=UserState.HH_PENDING)
            session.add(user)
            await session.flush()
            session.add(
                HHAuthorizationSession(
                    user_id=user.id,
                    generation=1,
                    nonce_hash=security.hash_token(
                        "shutdown-reconciliation-failure"
                    ),
                    runtime_id="runtime-reconciliation-failure",
                    status=HHAuthorizationStatus.ACTIVE,
                    expires_at=datetime.now(timezone.utc)
                    + timedelta(minutes=5),
                )
            )

    orchestrator = FakeDisplayOrchestrator()
    service = HHSessions(
        hh_session_factory,
        public_base_url="https://accounts.example.test",
        display_orchestrator=orchestrator,
    )

    async def fail_reconciliation(*, limit=100, authorization_ids=None):
        raise RuntimeError("injected reconciliation database failure")

    monkeypatch.setattr(
        service,
        "_reconcile_destroy_pending",
        fail_reconciliation,
    )

    with pytest.raises(
        RuntimeError,
        match="injected reconciliation database failure",
    ):
        await service.shutdown()
    assert orchestrator.closed is True
    async with hh_session_factory() as session:
        authorization = await session.scalar(select(HHAuthorizationSession))
    assert authorization.status == HHAuthorizationStatus.REVOKED
    assert authorization.destroy_pending is True


@pytest.mark.asyncio
async def test_shutdown_preserves_reconciliation_error_when_display_close_also_fails(
    hh_session_factory,
    monkeypatch,
    caplog,
):
    async with hh_session_factory() as session:
        async with session.begin():
            user = User(telegram_id=61824, state=UserState.HH_PENDING)
            session.add(user)
            await session.flush()
            session.add(
                HHAuthorizationSession(
                    user_id=user.id,
                    generation=1,
                    nonce_hash=security.hash_token(
                        "shutdown-double-failure"
                    ),
                    runtime_id="runtime-double-failure",
                    status=HHAuthorizationStatus.ACTIVE,
                    expires_at=datetime.now(timezone.utc)
                    + timedelta(minutes=5),
                )
            )

    reconciliation_error = RuntimeError(
        "distinct reconciliation database failure"
    )
    close_error = RuntimeError(
        "sensitive display close failure must not be logged"
    )
    orchestrator = FakeDisplayOrchestrator()
    orchestrator.close_error = close_error
    service = HHSessions(
        hh_session_factory,
        public_base_url="https://accounts.example.test",
        display_orchestrator=orchestrator,
    )

    async def fail_reconciliation(*, limit=100, authorization_ids=None):
        raise reconciliation_error

    monkeypatch.setattr(
        service,
        "_reconcile_destroy_pending",
        fail_reconciliation,
    )

    with caplog.at_level("ERROR", logger="app.services.hh_sessions"):
        with pytest.raises(RuntimeError) as raised:
            await service.shutdown()

    assert raised.value is reconciliation_error
    assert orchestrator.closed is True
    assert "RuntimeError" in caplog.text
    assert str(close_error) not in caplog.text
    async with hh_session_factory() as session:
        authorization = await session.scalar(select(HHAuthorizationSession))
    assert authorization.status == HHAuthorizationStatus.REVOKED
    assert authorization.destroy_pending is True


@pytest.mark.asyncio
async def test_shutdown_propagates_display_close_error_after_reconciliation_succeeds(
    hh_session_factory,
):
    close_error = RuntimeError("distinct display close failure")
    orchestrator = FakeDisplayOrchestrator()
    orchestrator.close_error = close_error
    service = HHSessions(
        hh_session_factory,
        public_base_url="https://accounts.example.test",
        display_orchestrator=orchestrator,
    )

    with pytest.raises(RuntimeError) as raised:
        await service.shutdown()

    assert raised.value is close_error
    assert orchestrator.closed is True


@pytest.mark.asyncio
async def test_snapshot_failure_becomes_terminal_and_queues_runtime_destruction(
    hh_session_factory,
):
    async with hh_session_factory() as session:
        async with session.begin():
            user = User(telegram_id=61817, state=UserState.HH_PENDING)
            session.add(user)
        user_id = user.id
    orchestrator = FakeDisplayOrchestrator()
    orchestrator.fail_snapshot = True
    service = HHSessions(
        hh_session_factory,
        public_base_url="https://accounts.example.test",
        display_orchestrator=orchestrator,
    )
    nonce = "snapshot-failure-nonce-value"
    handle = await service.begin_web_login(user_id, nonce)

    with pytest.raises(HHAuthenticationIncomplete):
        await service.complete_web_login(
            user_id, nonce, handle.authorization_session_id
        )

    async with hh_session_factory() as session:
        authorization = await session.get(
            HHAuthorizationSession, handle.authorization_session_id
        )
    assert authorization.status == HHAuthorizationStatus.FAILED
    assert authorization.destroy_pending is False
    assert authorization.destroyed_at is not None
    assert orchestrator.destroyed == [handle.runtime_id]


class BlockingPage(FakePage):
    def __init__(self, entered, release):
        super().__init__()
        self._entered = entered
        self._release = release

    async def goto(self, url, **_kwargs):
        self.url = url
        self._entered.set()
        await self._release.wait()


@pytest.mark.asyncio
async def test_stale_validator_cannot_pause_newer_connected_generation(
    hh_sessions, hh_session_factory
):
    service, user_id, _ = hh_sessions
    await service.complete_login(user_id, FakePage(AUTH_SELECTORS), VALID_STATE)
    entered = asyncio.Event()
    release = asyncio.Event()
    browser = FakeBrowser([BlockingPage(entered, release)], [VALID_STATE])
    validation = asyncio.create_task(service.validate_saved_session(user_id, browser))
    await entered.wait()

    await service.complete_login(user_id, FakePage(AUTH_SELECTORS), VALID_STATE)
    release.set()
    assert await validation is False

    async with hh_session_factory() as session:
        account = await session.scalar(
            select(HHAccount).where(HHAccount.user_id == user_id)
        )
    assert account.state == HHAccountState.CONNECTED
    assert account.session_generation == 2


@pytest.mark.asyncio
async def test_search_worker_shutdown_does_not_revoke_web_authorization_sessions(
    hh_session_factory,
):
    async with hh_session_factory() as session:
        async with session.begin():
            user = User(telegram_id=61819, state=UserState.HH_PENDING)
            session.add(user)
            await session.flush()
            authorization = HHAuthorizationSession(
                user_id=user.id,
                generation=1,
                nonce_hash=security.hash_token("worker-shutdown-owner"),
                runtime_id="runtime-owned-by-web",
                status=HHAuthorizationStatus.ACTIVE,
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
            )
            session.add(authorization)
            await session.flush()
            authorization_id = authorization.id

    class WorkerResource:
        def __init__(self):
            self.closed = False

        async def close(self):
            self.closed = True

        async def stop(self):
            self.closed = True

    browser = WorkerResource()
    playwright = WorkerResource()
    sessions = HHSessions(
        hh_session_factory,
        public_base_url="https://accounts.example.test",
    )

    await WorkerSettings.on_shutdown(
        {
            "_search_hh_sessions": sessions,
            "_search_browser": browser,
            "_search_playwright": playwright,
        }
    )

    async with hh_session_factory() as session:
        authorization = await session.get(
            HHAuthorizationSession, authorization_id
        )
    assert authorization.status == HHAuthorizationStatus.ACTIVE
    assert authorization.revoked_at is None
    assert browser.closed
    assert playwright.closed


class RouteSessions:
    def __init__(self, user_id):
        self.user_id = user_id
        self.consumed = []
        self.begun = []
        self.completed = []

    async def consume_login_token(self, token):
        if token in self.consumed:
            from app.services.hh_sessions import LoginTokenUnavailable

            raise LoginTokenUnavailable
        self.consumed.append(token)
        return self.user_id

    async def begin_web_login(self, user_id, session_id):
        self.begun.append((user_id, session_id))
        return DisplaySessionHandle(
            runtime_id="runtime-1",
            display_url=(
                "https://display.example.test/session/runtime-1"
                "#access=display-access-token-123456"
            ),
            authorization_session_id=uuid.uuid4(),
        )

    async def complete_web_login(
        self, user_id, session_id, authorization_session_id=None
    ):
        self.completed.append((user_id, session_id, authorization_session_id))


@pytest.mark.asyncio
async def test_protected_web_exchange_blocks_replay_idor_and_csrf_and_disables_cache(
    caplog,
    monkeypatch,
):
    key = base64.urlsafe_b64encode(b"r" * 32).decode().rstrip("=")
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
    user_id = uuid.uuid4()
    sessions = RouteSessions(user_id)
    app = FastAPI()
    app.include_router(
        create_auth_router(
            sessions,
            public_base_url="https://accounts.example.test",
            display_public_base_url="https://display.example.test",
        )
    )
    transport = httpx.ASGITransport(app=app)
    raw_login_token = "one-time-login-token-with-enough-entropy"
    async with httpx.AsyncClient(
        transport=transport,
        base_url="https://accounts.example.test",
    ) as client:
        landing = await client.get("/hh/auth")
        assert landing.status_code == 200
        assert landing.headers["cache-control"] == "no-store"
        assert landing.headers["referrer-policy"] == "no-referrer"
        assert "frame-ancestors 'none'" in landing.headers["content-security-policy"]
        assert "<iframe" not in landing.text
        assert 'target="_blank"' in landing.text
        assert 'rel="noopener noreferrer"' in landing.text
        assert "unsafe-inline" not in landing.headers["content-security-policy"]
        assert "frame-src 'none'" in landing.headers["content-security-policy"]

        wrong_origin = await client.post(
            "/hh/auth/exchange",
            json={"token": raw_login_token},
            headers={"Origin": "https://evil.example"},
        )
        assert wrong_origin.status_code == 403
        assert raw_login_token not in wrong_origin.text

        async def oversized_exchange_chunks():
            yield b"x" * 1500
            yield b"x" * 600
            raise AssertionError("exchange read beyond the 2 KiB cap")

        oversized_exchange = await client.post(
            "/hh/auth/exchange",
            headers={
                "Origin": "https://accounts.example.test",
                "Content-Type": "application/json",
            },
            content=oversized_exchange_chunks(),
        )
        assert oversized_exchange.status_code == 400
        assert sessions.consumed == []

        exchange = await client.post(
            "/hh/auth/exchange",
            json={"token": raw_login_token},
            headers={"Origin": "https://accounts.example.test"},
        )
        assert exchange.status_code == 200
        assert exchange.headers["cache-control"] == "no-store"
        csrf = exchange.json()["csrf_token"]
        assert exchange.json()["display_url"].startswith(
            "https://display.example.test/session/"
        )
        assert exchange.cookies.get("__Host-hh_auth")
        assert sessions.begun[-1][0] == user_id

        replay = await client.post(
            "/hh/auth/exchange",
            json={"token": raw_login_token},
            headers={"Origin": "https://accounts.example.test"},
        )
        assert replay.status_code == 410
        assert replay.headers["cache-control"] == "no-store"
        assert raw_login_token not in replay.text

        missing_csrf = await client.post("/hh/auth/complete")
        assert missing_csrf.status_code == 403
        credential_body = await client.post(
            "/hh/auth/complete",
            headers={
                "Origin": "https://accounts.example.test",
                "X-CSRF-Token": csrf,
            },
            json={"password": "must-never-be-proxied"},
        )
        assert credential_body.status_code == 400
        assert sessions.completed == []

        async def credential_chunks():
            yield b'{"password":"chunked-secret"}'

        chunked_body = await client.post(
            "/hh/auth/complete",
            headers={
                "Origin": "https://accounts.example.test",
                "X-CSRF-Token": csrf,
            },
            content=credential_chunks(),
        )
        assert chunked_body.status_code == 400
        assert sessions.completed == []
        supplied_idor = await client.post(
            "/hh/auth/complete?user_id=%s" % uuid.uuid4(),
            headers={
                "Origin": "https://accounts.example.test",
                "X-CSRF-Token": csrf,
            },
        )
        assert supplied_idor.status_code == 200
        assert sessions.completed[-1][0] == user_id

        reused_session = await client.post(
            "/hh/auth/complete",
            headers={
                "Origin": "https://accounts.example.test",
                "X-CSRF-Token": csrf,
            },
        )
        assert reused_session.status_code == 401

    openapi = app.openapi()
    assert "requestBody" not in openapi["paths"]["/hh/auth/complete"]["post"]
    exchange_schema = json.dumps(
        openapi["paths"]["/hh/auth/exchange"]["post"].get("requestBody", {})
    ).lower()
    assert all(field not in exchange_schema for field in ("password", "username", "otp"))
    assert raw_login_token not in caplog.text
    assert "must-never-be-proxied" not in caplog.text
    assert "chunked-secret" not in caplog.text
