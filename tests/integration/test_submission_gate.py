import base64
import asyncio
import json
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.security as security
from app.enums import (
    EntitlementKind,
    HHAccountState,
    NotificationState,
    PaymentState,
    SubmissionState,
    SubscriptionState,
    UserState,
    VacancyState,
)
from app.models import (
    AuditEvent,
    Base,
    HHAccount,
    Notification,
    Payment,
    Resume,
    ResumeSummaryProposal,
    ResumeSummaryVersion,
    SearchProfile,
    SearchProfileVersion,
    SubmissionAttempt,
    Subscription,
    User,
    Vacancy,
    VacancyEvent,
)
from app.security import encrypt_bytes, hash_token
from app.bot.billing_handlers import StarsBillingController
from app.repositories.billing import BillingRepository, PaymentEvent
from app.services.advisory_locks import hold_user_external_boundary
from app.services.entitlements import EntitlementService
from app.services.hh_sessions import (
    HH_STORAGE_PURPOSE,
    HHStorageSnapshot,
    HHSessions,
    _HHIdentityConflictDetected,
)
from app.services.notifications import NotificationService
from app.services.submissions import (
    HHSubmissionEvidence,
    SubmissionDeferred,
    SubmissionService,
    VacancyNotOwned,
)
from app.workers.ai_jobs import VACANCY_LETTER_PURPOSE, TelegramHTMLLetter
from app.workers.submission_jobs import (
    HHSubmissionAuthRequired,
    enqueue_approved_submissions,
    enqueue_due_notifications,
    run_notification_delivery,
    run_approved_submission,
)


VALID_STATE = {
    "cookies": [
        {
            "name": "hhtoken",
            "value": "synthetic-private-cookie",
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


def _test_database_url():
    value = os.environ.get("TEST_DATABASE_URL")
    if not value:
        pytest.skip("TEST_DATABASE_URL is required for submission gate tests")
    return value


@pytest_asyncio.fixture
async def submission_database(monkeypatch):
    schema = "task9_submission_%s" % uuid.uuid4().hex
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
    key = base64.urlsafe_b64encode(b"t" * 32).decode().rstrip("=")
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


@pytest_asyncio.fixture
async def tiny_pool_submission_database(monkeypatch):
    schema = "task10_tiny_pool_%s" % uuid.uuid4().hex
    bootstrap = create_async_engine(_test_database_url())
    async with bootstrap.begin() as connection:
        await connection.execute(text('CREATE SCHEMA "%s"' % schema))
    engine = create_async_engine(
        _test_database_url(),
        connect_args={"server_settings": {"search_path": schema}},
        pool_size=2,
        max_overflow=0,
        pool_timeout=5,
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    key = base64.urlsafe_b64encode(b"t" * 32).decode().rstrip("=")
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


async def _wait_for_checked_out(factory, count):
    pool = factory.kw["bind"].pool
    for _ in range(100):
        if pool.checkedout() == count:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(
        "expected %s checked-out connections, got %s"
        % (count, pool.checkedout())
    )


async def _same_user_contender(factory, user_id, entered, release):
    async with hold_user_external_boundary(factory, user_id):
        entered.set()
        await release.wait()


async def _seed_delivered(factory, suffix=1):
    user_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    session_plaintext = json.dumps(
        VALID_STATE, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")
    session_ciphertext = encrypt_bytes(
        user_id, session_plaintext, purpose=HH_STORAGE_PURPOSE
    )
    async with factory() as session:
        async with session.begin():
            user = User(
                id=user_id,
                telegram_id=920_000 + suffix,
                state=UserState.READY,
                trial_cards_delivered=1,
            )
            session.add(user)
            await session.flush()
            resume = Resume(
                id=uuid.uuid4(),
                user_id=user_id,
                hh_resume_id="resume-%s" % suffix,
                title="Synthetic resume",
            )
            session.add(resume)
            await session.flush()
            proposal = ResumeSummaryProposal(
                id=uuid.uuid4(),
                user_id=user_id,
                resume_id=resume.id,
                source_digest="a" * 64,
                state="succeeded",
                summary_encrypted="v1.synthetic-proposal",
                model_provider="test",
                model_name="test",
                requested_by_user_id=user_id,
                idempotency_key_hash=("%064x" % suffix)[-64:],
            )
            session.add(proposal)
            await session.flush()
            summary = ResumeSummaryVersion(
                id=uuid.uuid4(),
                user_id=user_id,
                resume_id=resume.id,
                proposal_id=proposal.id,
                version=1,
                source_digest="a" * 64,
                summary_encrypted="v1.synthetic-summary",
                confirmed_by_user_id=user_id,
                confirmation_idempotency_hash=("%064x" % (suffix + 100))[-64:],
                confirmed_at=now,
            )
            session.add(summary)
            await session.flush()
            resume.current_summary_version_id = summary.id
            resume.summary_confirmed_at = now
            profile = SearchProfile(
                id=uuid.uuid4(), user_id=user_id, name="Synthetic profile"
            )
            session.add(profile)
            await session.flush()
            version = SearchProfileVersion(
                id=uuid.uuid4(),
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
            session.add(version)
            await session.flush()
            profile.current_version_id = version.id
            session.add(
                HHAccount(
                    user_id=user_id,
                    state=HHAccountState.CONNECTED,
                    hh_identity_hash=("%064x" % (suffix + 500))[-64:],
                    hh_identity_version="v1",
                    encrypted_session=session_ciphertext,
                    session_expires_at=now + timedelta(days=30),
                    session_generation=7,
                    session_ciphertext_hash=hash_token(session_ciphertext),
                )
            )
            vacancy = Vacancy(
                id=uuid.uuid4(),
                user_id=user_id,
                hh_vacancy_id=str(880_000 + suffix),
                resume_id=resume.id,
                profile_version_id=version.id,
                confirmed_summary_version_id=summary.id,
                state=VacancyState.DELIVERED,
                title="Senior Product Manager",
                employer_name="Synthetic employer",
                hh_url="https://hh.ru/vacancy/%s" % (880_000 + suffix),
                letter_text_encrypted=encrypt_bytes(
                    user_id,
                    "Подтверждённое сопроводительное письмо".encode("utf-8"),
                    purpose=VACANCY_LETTER_PURPOSE,
                ),
                delivered_at=now,
                telegram_message_id=700 + suffix,
                delivery_entitlement_kind="trial",
            )
            session.add(vacancy)
    return user_id, vacancy.id


async def _quarantine_seeded_user(factory, user_id):
    async with factory() as session:
        account = await session.scalar(
            select(HHAccount).where(HHAccount.user_id == user_id)
        )
    conflict = _HHIdentityConflictDetected(
        user_id,
        (
            (account.hh_identity_version, account.hh_identity_hash),
            ("v2", ("%064x" % (user_id.int % (2**256)))[-64:]),
        ),
    )
    service = HHSessions(
        factory,
        public_base_url="https://service.example",
    )
    return await service._quarantine_identity_conflict(conflict)


async def _seed_paid_submission(factory, user_id, vacancy_id, charge_id):
    billing = BillingRepository(
        factory,
        subscription_price_stars=41,
        regular_price_stars=83,
    )
    async with factory() as session:
        user = await session.get(User, user_id)
    quote = await billing.quote_renewal(
        user_id,
        "telegram_stars",
        expected_bot_id=900_001,
    )
    await billing.apply_payment(
        PaymentEvent(
            user_id=user_id,
            provider="telegram_stars",
            charge_id=charge_id,
            invoice_payload=quote.invoice_payload,
            currency="XTR",
            gross_amount=quote.gross_amount,
            telegram_user_id=user.telegram_id,
            bot_id=900_001,
        )
    )
    async with factory() as session:
        async with session.begin():
            vacancy = await session.get(Vacancy, vacancy_id)
            vacancy.delivery_entitlement_kind = EntitlementKind.PAID
    service = SubmissionService(factory)
    await service.approve_vacancy(user_id, vacancy_id)
    return billing, service


@pytest.mark.asyncio
async def test_other_user_cannot_approve_vacancy(submission_database):
    owner_id, vacancy_id = await _seed_delivered(submission_database, 1)
    other_id, _ = await _seed_delivered(submission_database, 2)
    service = SubmissionService(submission_database)

    with pytest.raises(VacancyNotOwned):
        await service.approve_vacancy(other_id, vacancy_id)

    async with submission_database() as session:
        vacancy = await session.get(Vacancy, vacancy_id)
        attempts = list(await session.scalars(select(SubmissionAttempt)))
    assert vacancy.user_id == owner_id
    assert vacancy.state == VacancyState.DELIVERED
    assert attempts == []


@pytest.mark.asyncio
async def test_repeated_approval_and_concurrent_workers_produce_one_claim(
    submission_database,
):
    user_id, vacancy_id = await _seed_delivered(submission_database, 3)
    service = SubmissionService(submission_database)

    first = await service.approve_vacancy(user_id, vacancy_id, "callback-1")
    repeated = await service.approve_vacancy(user_id, vacancy_id, "callback-2")
    claims = await __import__("asyncio").gather(
        service.claim_approved_submission(user_id, vacancy_id),
        service.claim_approved_submission(user_id, vacancy_id),
    )

    assert first.accepted is True
    assert repeated.accepted is False
    assert sum(claim is not None for claim in claims) == 1
    async with submission_database() as session:
        attempt = await session.scalar(
            select(SubmissionAttempt).where(
                SubmissionAttempt.user_id == user_id,
                SubmissionAttempt.vacancy_id == vacancy_id,
            )
        )
        vacancy = await session.get(Vacancy, vacancy_id)
    assert attempt.state == SubmissionState.SUBMITTING
    assert attempt.attempt_count == 1
    assert vacancy.state == VacancyState.SUBMITTING


@pytest.mark.asyncio
async def test_same_owner_concurrent_vacancies_allow_only_one_live_hh_worker(
    submission_database,
):
    user_id, first_id = await _seed_delivered(submission_database, 31)
    async with submission_database() as session:
        async with session.begin():
            first = await session.get(Vacancy, first_id)
            second = Vacancy(
                id=uuid.uuid4(),
                user_id=user_id,
                hh_vacancy_id="889031",
                resume_id=first.resume_id,
                profile_version_id=first.profile_version_id,
                confirmed_summary_version_id=first.confirmed_summary_version_id,
                state=VacancyState.DELIVERED,
                title="Second approved vacancy",
                employer_name="Synthetic employer",
                hh_url="https://hh.ru/vacancy/889031",
                letter_text_encrypted=first.letter_text_encrypted,
                delivered_at=first.delivered_at,
                telegram_message_id=1_031,
                delivery_entitlement_kind="trial",
            )
            session.add(second)
            user = await session.get(User, user_id)
            user.trial_cards_delivered = 2
    service = SubmissionService(submission_database)
    await service.approve_vacancy(user_id, first_id)
    await service.approve_vacancy(user_id, second.id)

    claims = await __import__("asyncio").gather(
        service.claim_approved_submission(user_id, first_id),
        service.claim_approved_submission(user_id, second.id),
    )

    assert sum(
        claim is not None and not isinstance(claim, SubmissionDeferred)
        for claim in claims
    ) == 1
    assert sum(isinstance(claim, SubmissionDeferred) for claim in claims) == 1


class FakeContext:
    def __init__(self):
        self.closed = False

    async def close(self):
        self.closed = True


class FakeBrowser:
    def __init__(self):
        self.states = []
        self.contexts = []

    async def new_context(self, *, storage_state):
        self.states.append(storage_state)
        context = FakeContext()
        self.contexts.append(context)
        return context


class FakeHHSubmission:
    def __init__(self, evidence=None, fail=None):
        self.evidence = evidence
        self.fail = fail
        self.submit_calls = 0
        self.evidence_checks = 0
        self.available_checks = 0
        self.letters = []

    async def recheck_available(self, material):
        self.available_checks += 1
        return True

    async def check_success_evidence(self, material):
        self.evidence_checks += 1
        return self.evidence if self.submit_calls == 0 else None

    async def submit_once(self, material):
        self.submit_calls += 1
        self.letters.append(material.letter_text)
        if self.fail is not None:
            raise self.fail
        return self.evidence


class RecordingTelegram:
    def __init__(self):
        self.cards = []
        self.notifications = []

    async def send_vacancy_card(self, telegram_id, card):
        self.cards.append((telegram_id, card))
        return type(
            "Message",
            (),
            {
                "message_id": 811,
                "chat": type("Chat", (), {"id": telegram_id})(),
            },
        )()

    async def send_notification(self, telegram_id, text_html):
        self.notifications.append((telegram_id, text_html))
        return type(
            "Message",
            (),
            {
                "message_id": 812,
                "chat": type("Chat", (), {"id": telegram_id})(),
            },
        )()


@pytest.mark.asyncio
async def test_only_positive_hh_evidence_writes_submitted_and_uses_owner_session(
    submission_database,
):
    user_id, vacancy_id = await _seed_delivered(submission_database, 4)
    service = SubmissionService(submission_database)
    await service.approve_vacancy(user_id, vacancy_id)
    browser = FakeBrowser()
    adapter = FakeHHSubmission(
        HHSubmissionEvidence(
            evidence_type="success_marker",
            marker="vacancy-response-success",
            response_id="synthetic-response-1",
        )
    )
    ctx = {
        "submission_service": service,
        "submission_hh_sessions": HHSessions(
            submission_database, public_base_url="https://service.example"
        ),
        "submission_browser": browser,
        "submission_adapter_factory": lambda context: adapter,
        "submission_claim_seconds": 60,
    }

    result = await run_approved_submission(ctx, user_id, vacancy_id)

    assert result is True
    assert adapter.submit_calls == 1
    assert adapter.letters == ["Подтверждённое сопроводительное письмо"]
    assert browser.states == [VALID_STATE]
    assert all(context.closed for context in browser.contexts)
    async with submission_database() as session:
        attempt = await session.scalar(
            select(SubmissionAttempt).where(
                SubmissionAttempt.vacancy_id == vacancy_id
            )
        )
        vacancy = await session.get(Vacancy, vacancy_id)
    assert attempt.state == SubmissionState.SUBMITTED
    assert attempt.hh_evidence == {
        "evidence_type": "success_marker",
        "marker": "vacancy-response-success",
        "response_id": "synthetic-response-1",
    }
    assert vacancy.state == VacancyState.SUBMITTED


@pytest.mark.asyncio
async def test_click_without_positive_evidence_fails_terminal_once(
    submission_database,
):
    user_id, vacancy_id = await _seed_delivered(submission_database, 5)
    service = SubmissionService(submission_database)
    await service.approve_vacancy(user_id, vacancy_id)
    adapter = FakeHHSubmission(None)
    ctx = {
        "submission_service": service,
        "submission_hh_sessions": HHSessions(
            submission_database, public_base_url="https://service.example"
        ),
        "submission_browser": FakeBrowser(),
        "submission_adapter_factory": lambda context: adapter,
        "submission_claim_seconds": 60,
    }

    assert await run_approved_submission(ctx, user_id, vacancy_id) is False
    assert await run_approved_submission(ctx, user_id, vacancy_id) is None

    async with submission_database() as session:
        attempt = await session.scalar(
            select(SubmissionAttempt).where(
                SubmissionAttempt.vacancy_id == vacancy_id
            )
        )
        events = list(
            await session.scalars(
                select(VacancyEvent).where(
                    VacancyEvent.vacancy_id == vacancy_id,
                    VacancyEvent.event_type == "submission_failure",
                )
            )
        )
        notices = list(
            await session.scalars(
                select(Notification).where(
                    Notification.vacancy_id == vacancy_id,
                    Notification.kind == "submission_error",
                )
            )
        )
    assert attempt.state == SubmissionState.FAILED
    assert attempt.retry_classification == "manual_review"
    assert attempt.hh_evidence is None
    assert len(events) == 1
    assert len(notices) == 1

    telegram = RecordingTelegram()
    notifications = NotificationService(
        submission_database,
        EntitlementService(submission_database),
        telegram,
    )
    assert (
        await notifications.deliver_notification(user_id, notices[0].id)
        is True
    )
    async with submission_database() as session:
        delivered_notice = await session.get(Notification, notices[0].id)
    assert delivered_notice.status == NotificationState.SENT
    assert delivered_notice.telegram_message_id == 812
    assert telegram.notifications


@pytest.mark.asyncio
async def test_positive_captcha_pauses_only_claim_owner_with_session_cas(
    submission_database,
):
    user_id, vacancy_id = await _seed_delivered(submission_database, 15)
    other_user_id, _ = await _seed_delivered(submission_database, 16)
    service = SubmissionService(submission_database)
    await service.approve_vacancy(user_id, vacancy_id)

    class CaptchaAdapter(FakeHHSubmission):
        async def recheck_available(self, material):
            raise HHSubmissionAuthRequired("captcha")

    hh_sessions = HHSessions(
        submission_database, public_base_url="https://service.example"
    )
    ctx = {
        "submission_service": service,
        "submission_hh_sessions": hh_sessions,
        "submission_browser": FakeBrowser(),
        "submission_adapter_factory": lambda context: CaptchaAdapter(),
        "submission_claim_seconds": 60,
    }

    assert await run_approved_submission(ctx, user_id, vacancy_id) is False

    async with submission_database() as session:
        owner = await session.scalar(
            select(HHAccount).where(HHAccount.user_id == user_id)
        )
        other = await session.scalar(
            select(HHAccount).where(HHAccount.user_id == other_user_id)
        )
        attempt = await session.scalar(
            select(SubmissionAttempt).where(
                SubmissionAttempt.vacancy_id == vacancy_id
            )
        )
    assert owner.state == HHAccountState.CAPTCHA
    assert owner.last_error_code == "captcha"
    assert other.state == HHAccountState.CONNECTED
    assert attempt.error_class == "hh_captcha"


@pytest.mark.asyncio
async def test_paid_entitlement_expiry_is_rechecked_before_submit_once(
    submission_database,
):
    user_id, vacancy_id = await _seed_delivered(submission_database, 18)
    now = datetime.now(timezone.utc)
    async with submission_database() as session:
        async with session.begin():
            vacancy = await session.get(Vacancy, vacancy_id)
            vacancy.delivery_entitlement_kind = EntitlementKind.PAID
            session.add(
                Subscription(
                    user_id=user_id,
                    kind=EntitlementKind.PAID,
                    state=SubscriptionState.ACTIVE,
                    starts_at=now - timedelta(days=1),
                    ends_at=now + timedelta(days=1),
                )
            )
    service = SubmissionService(submission_database)
    await service.approve_vacancy(user_id, vacancy_id)

    class ExpiringAdapter(FakeHHSubmission):
        async def recheck_available(self, material):
            async with submission_database() as session:
                async with session.begin():
                    subscription = await session.scalar(
                        select(Subscription).where(
                            Subscription.user_id == user_id
                        )
                    )
                    subscription.ends_at = (
                        datetime.now(timezone.utc) - timedelta(seconds=1)
                    )
            return True

    adapter = ExpiringAdapter(
        HHSubmissionEvidence(
            evidence_type="success_marker",
            marker="vacancy-response-success",
        )
    )
    ctx = {
        "submission_service": service,
        "submission_hh_sessions": HHSessions(
            submission_database, public_base_url="https://service.example"
        ),
        "submission_browser": FakeBrowser(),
        "submission_adapter_factory": lambda context: adapter,
        "submission_claim_seconds": 60,
    }

    assert await run_approved_submission(ctx, user_id, vacancy_id) is False
    assert adapter.submit_calls == 0


@pytest.mark.asyncio
async def test_refund_wins_before_submit_and_worker_performs_no_hh_action(
    submission_database,
):
    user_id, vacancy_id = await _seed_delivered(submission_database, 41)
    billing, service = await _seed_paid_submission(
        submission_database,
        user_id,
        vacancy_id,
        "refund-wins-submit",
    )

    class PausingRefundBot:
        def __init__(self):
            self.entered = asyncio.Event()
            self.release = asyncio.Event()

        async def refund_star_payment(self, **kwargs):
            self.entered.set()
            await self.release.wait()
            return True

    adapter = FakeHHSubmission(
        HHSubmissionEvidence(
            evidence_type="success_marker",
            marker="vacancy-response-success",
        )
    )
    refund_bot = PausingRefundBot()
    refund = asyncio.create_task(
        StarsBillingController(billing).refund_stars_payment(
            user_id,
            "refund-wins-submit",
            refund_bot,
        )
    )
    await asyncio.wait_for(refund_bot.entered.wait(), timeout=2)
    worker = asyncio.create_task(
        run_approved_submission(
            {
                "submission_service": service,
                "submission_hh_sessions": HHSessions(
                    submission_database,
                    public_base_url="https://service.example",
                ),
                "submission_browser": FakeBrowser(),
                "submission_adapter_factory": lambda context: adapter,
                "submission_claim_seconds": 60,
            },
            user_id,
            vacancy_id,
        )
    )
    await asyncio.sleep(0.1)
    observed_before_release = adapter.submit_calls
    refund_bot.release.set()

    await asyncio.wait_for(refund, timeout=2)
    assert await asyncio.wait_for(worker, timeout=2) is False
    assert observed_before_release == 0
    assert adapter.submit_calls == 0


@pytest.mark.asyncio
async def test_submit_once_wins_and_refund_waits_for_hh_action(
    submission_database,
):
    user_id, vacancy_id = await _seed_delivered(submission_database, 42)
    billing, service = await _seed_paid_submission(
        submission_database,
        user_id,
        vacancy_id,
        "submit-wins-refund",
    )

    class PausingSubmission(FakeHHSubmission):
        def __init__(self):
            super().__init__(
                HHSubmissionEvidence(
                    evidence_type="success_marker",
                    marker="vacancy-response-success",
                )
            )
            self.entered = asyncio.Event()
            self.release = asyncio.Event()

        async def submit_once(self, material):
            self.entered.set()
            await self.release.wait()
            return await super().submit_once(material)

    class ObservingRefundBot:
        def __init__(self):
            self.entered = asyncio.Event()

        async def refund_star_payment(self, **kwargs):
            self.entered.set()
            return True

    adapter = PausingSubmission()
    worker = asyncio.create_task(
        run_approved_submission(
            {
                "submission_service": service,
                "submission_hh_sessions": HHSessions(
                    submission_database,
                    public_base_url="https://service.example",
                ),
                "submission_browser": FakeBrowser(),
                "submission_adapter_factory": lambda context: adapter,
                "submission_claim_seconds": 60,
            },
            user_id,
            vacancy_id,
        )
    )
    await asyncio.wait_for(adapter.entered.wait(), timeout=2)
    refund_bot = ObservingRefundBot()
    refund = asyncio.create_task(
        StarsBillingController(billing).refund_stars_payment(
            user_id,
            "submit-wins-refund",
            refund_bot,
        )
    )
    await asyncio.sleep(0.1)
    provider_entered_before_submit = refund_bot.entered.is_set()
    adapter.release.set()

    assert await asyncio.wait_for(worker, timeout=2) is True
    await asyncio.wait_for(refund, timeout=2)
    assert provider_entered_before_submit is False
    assert adapter.submit_calls == 1


@pytest.mark.asyncio
async def test_cancelled_submit_once_releases_shared_external_boundary(
    submission_database,
):
    user_id, vacancy_id = await _seed_delivered(submission_database, 43)
    _, service = await _seed_paid_submission(
        submission_database,
        user_id,
        vacancy_id,
        "cancelled-submit-boundary",
    )

    class PausingSubmission(FakeHHSubmission):
        def __init__(self):
            super().__init__()
            self.entered = asyncio.Event()

        async def submit_once(self, material):
            self.entered.set()
            await asyncio.Event().wait()

    adapter = PausingSubmission()
    worker = asyncio.create_task(
        run_approved_submission(
            {
                "submission_service": service,
                "submission_hh_sessions": HHSessions(
                    submission_database,
                    public_base_url="https://service.example",
                ),
                "submission_browser": FakeBrowser(),
                "submission_adapter_factory": lambda context: adapter,
                "submission_claim_seconds": 60,
            },
            user_id,
            vacancy_id,
        )
    )
    await asyncio.wait_for(adapter.entered.wait(), timeout=2)
    contender_entered = asyncio.Event()

    async def contend():
        async with hold_user_external_boundary(
            submission_database, user_id
        ):
            contender_entered.set()

    contender = asyncio.create_task(contend())
    await asyncio.sleep(0.1)
    entered_before_cancel = contender_entered.is_set()
    worker.cancel()
    with pytest.raises(asyncio.CancelledError):
        await worker
    await asyncio.wait_for(contender, timeout=2)

    assert entered_before_cancel is False
    assert contender_entered.is_set()


@pytest.mark.asyncio
async def test_tiny_pool_refund_finishes_with_two_same_user_waiters(
    tiny_pool_submission_database,
):
    factory = tiny_pool_submission_database
    user_id, vacancy_id = await _seed_delivered(factory, 44)
    billing, _ = await _seed_paid_submission(
        factory,
        user_id,
        vacancy_id,
        "tiny-pool-refund",
    )

    class PausingRefundBot:
        def __init__(self):
            self.provider_finished = asyncio.Event()
            self.allow_completion = asyncio.Event()

        async def refund_star_payment(self, **kwargs):
            self.provider_finished.set()
            await self.allow_completion.wait()
            return True

    bot = PausingRefundBot()
    refund = asyncio.create_task(
        StarsBillingController(billing).refund_stars_payment(
            user_id,
            "tiny-pool-refund",
            bot,
        )
    )
    await asyncio.wait_for(bot.provider_finished.wait(), timeout=2)

    contenders_release = asyncio.Event()
    contender_entered = (asyncio.Event(), asyncio.Event())
    contenders = [
        asyncio.create_task(
            _same_user_contender(
                factory,
                user_id,
                contender_entered[index],
                contenders_release,
            )
        )
        for index in range(2)
    ]
    await _wait_for_checked_out(factory, 2)
    bot.allow_completion.set()
    done, _ = await asyncio.wait({refund}, timeout=0.5)
    completed_without_pool_starvation = refund in done

    if not completed_without_pool_starvation:
        refund.cancel()
        await asyncio.gather(refund, return_exceptions=True)
    contenders_release.set()
    await asyncio.wait_for(asyncio.gather(*contenders), timeout=2)

    assert completed_without_pool_starvation is True
    async with factory() as session:
        payment = await session.scalar(
            select(Payment).where(
                Payment.provider_charge_id == "tiny-pool-refund"
            )
        )
        subscription = await session.get(
            Subscription, payment.subscription_id
        )
    assert payment.status == PaymentState.REFUNDED
    assert subscription.state == SubscriptionState.REFUNDED
    assert factory.kw["bind"].pool.checkedout() == 0


@pytest.mark.asyncio
async def test_tiny_pool_submission_persists_evidence_before_waiters_enter(
    tiny_pool_submission_database,
):
    factory = tiny_pool_submission_database
    user_id, vacancy_id = await _seed_delivered(factory, 45)
    _, service = await _seed_paid_submission(
        factory,
        user_id,
        vacancy_id,
        "tiny-pool-submission",
    )

    class PausingSubmission(FakeHHSubmission):
        def __init__(self):
            super().__init__(
                HHSubmissionEvidence(
                    evidence_type="success_marker",
                    marker="vacancy-response-success",
                    response_id="tiny-pool-response",
                )
            )
            self.hh_finished = asyncio.Event()
            self.allow_completion = asyncio.Event()

        async def submit_once(self, material):
            evidence = await super().submit_once(material)
            self.hh_finished.set()
            await self.allow_completion.wait()
            return evidence

    adapter = PausingSubmission()
    worker = asyncio.create_task(
        run_approved_submission(
            {
                "submission_service": service,
                "submission_hh_sessions": HHSessions(
                    factory,
                    public_base_url="https://service.example",
                ),
                "submission_browser": FakeBrowser(),
                "submission_adapter_factory": lambda context: adapter,
                "submission_claim_seconds": 60,
            },
            user_id,
            vacancy_id,
        )
    )
    await asyncio.wait_for(adapter.hh_finished.wait(), timeout=2)

    contenders_release = asyncio.Event()
    contender_entered = (asyncio.Event(), asyncio.Event())
    contenders = [
        asyncio.create_task(
            _same_user_contender(
                factory,
                user_id,
                contender_entered[index],
                contenders_release,
            )
        )
        for index in range(2)
    ]
    await _wait_for_checked_out(factory, 2)
    adapter.allow_completion.set()
    done, _ = await asyncio.wait({worker}, timeout=0.5)
    completed_without_pool_starvation = worker in done

    if not completed_without_pool_starvation:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
    contenders_release.set()
    await asyncio.wait_for(asyncio.gather(*contenders), timeout=2)

    assert completed_without_pool_starvation is True
    assert await worker is True
    async with factory() as session:
        attempt = await session.scalar(
            select(SubmissionAttempt).where(
                SubmissionAttempt.vacancy_id == vacancy_id
            )
        )
        vacancy = await session.get(Vacancy, vacancy_id)
    assert attempt.state == SubmissionState.SUBMITTED
    assert attempt.hh_evidence["response_id"] == "tiny-pool-response"
    assert vacancy.state == VacancyState.SUBMITTED
    assert factory.kw["bind"].pool.checkedout() == 0


@pytest.mark.asyncio
async def test_tiny_pool_cancelled_holder_releases_lock_and_connections(
    tiny_pool_submission_database,
):
    factory = tiny_pool_submission_database
    user_id, vacancy_id = await _seed_delivered(factory, 46)
    _, service = await _seed_paid_submission(
        factory,
        user_id,
        vacancy_id,
        "tiny-pool-cancel",
    )

    class CancelledSubmission(FakeHHSubmission):
        def __init__(self):
            super().__init__()
            self.entered = asyncio.Event()

        async def submit_once(self, material):
            self.entered.set()
            await asyncio.Event().wait()

    adapter = CancelledSubmission()
    worker = asyncio.create_task(
        run_approved_submission(
            {
                "submission_service": service,
                "submission_hh_sessions": HHSessions(
                    factory,
                    public_base_url="https://service.example",
                ),
                "submission_browser": FakeBrowser(),
                "submission_adapter_factory": lambda context: adapter,
                "submission_claim_seconds": 60,
            },
            user_id,
            vacancy_id,
        )
    )
    await asyncio.wait_for(adapter.entered.wait(), timeout=2)

    contenders_release = asyncio.Event()
    contender_entered = (asyncio.Event(), asyncio.Event())
    contenders = [
        asyncio.create_task(
            _same_user_contender(
                factory,
                user_id,
                contender_entered[index],
                contenders_release,
            )
        )
        for index in range(2)
    ]
    await _wait_for_checked_out(factory, 2)
    worker.cancel()
    with pytest.raises(asyncio.CancelledError):
        await worker

    contenders_release.set()
    await asyncio.wait_for(asyncio.gather(*contenders), timeout=2)
    assert all(event.is_set() for event in contender_entered)
    assert factory.kw["bind"].pool.checkedout() == 0


@pytest.mark.asyncio
async def test_stale_captcha_after_reconnect_defers_without_terminal_failure(
    submission_database,
):
    user_id, vacancy_id = await _seed_delivered(submission_database, 19)
    service = SubmissionService(submission_database)
    await service.approve_vacancy(user_id, vacancy_id)

    class StaleHHSessions:
        async def load_storage_snapshot(self, owner_id):
            assert owner_id == user_id
            return HHStorageSnapshot(
                storage_state=VALID_STATE,
                session_generation=7,
                session_ciphertext_hash="old-session-hash",
            )

        async def pause_owner(self, *args, **kwargs):
            return False

    class CaptchaAdapter(FakeHHSubmission):
        async def recheck_available(self, material):
            raise HHSubmissionAuthRequired("captcha")

    ctx = {
        "submission_service": service,
        "submission_hh_sessions": StaleHHSessions(),
        "submission_browser": FakeBrowser(),
        "submission_adapter_factory": lambda context: CaptchaAdapter(),
        "submission_claim_seconds": 60,
    }

    assert await run_approved_submission(ctx, user_id, vacancy_id) is False

    async with submission_database() as session:
        attempt = await session.scalar(
            select(SubmissionAttempt).where(
                SubmissionAttempt.vacancy_id == vacancy_id
            )
        )
        vacancy = await session.get(Vacancy, vacancy_id)
        error_notice = await session.scalar(
            select(Notification.id).where(
                Notification.vacancy_id == vacancy_id,
                Notification.kind == "submission_error",
            )
        )
    assert attempt.state == SubmissionState.APPROVED
    assert attempt.retry_classification == "safe_retry"
    assert attempt.terminal_failure_at is None
    assert vacancy.state == VacancyState.APPROVED
    assert error_notice is None


@pytest.mark.asyncio
async def test_notification_scanner_moves_prepared_card_to_real_delivery(
    submission_database,
):
    user_id, vacancy_id = await _seed_delivered(submission_database, 17)
    async with submission_database() as session:
        async with session.begin():
            vacancy = await session.get(Vacancy, vacancy_id)
            vacancy.state = VacancyState.PREPARED
            vacancy.delivered_at = None
            vacancy.telegram_message_id = None
            vacancy.delivery_entitlement_kind = None
            user = await session.get(User, user_id)
            user.trial_cards_delivered = 0
    telegram = RecordingTelegram()
    notifications = NotificationService(
        submission_database,
        EntitlementService(submission_database),
        telegram,
    )

    class Redis:
        def __init__(self):
            self.calls = []

        async def enqueue_job(self, *args, **kwargs):
            self.calls.append((args, kwargs))
            return object()

    redis = Redis()
    ctx = {
        "submission_session_factory": submission_database,
        "notification_service": notifications,
        "redis": redis,
    }
    assert await enqueue_due_notifications(ctx) == 1
    _, notification_id = redis.calls[0][0][1:]

    assert (
        await run_notification_delivery(ctx, user_id, notification_id)
        is True
    )
    async with submission_database() as session:
        vacancy = await session.get(Vacancy, vacancy_id)
    assert vacancy.state == VacancyState.DELIVERED
    assert vacancy.telegram_message_id == 811
    assert len(telegram.cards) == 1


@pytest.mark.asyncio
async def test_expired_claim_restart_reconciles_evidence_without_second_submit(
    submission_database,
):
    user_id, vacancy_id = await _seed_delivered(submission_database, 6)
    service = SubmissionService(submission_database)
    await service.approve_vacancy(user_id, vacancy_id)
    original = await service.claim_approved_submission(
        user_id, vacancy_id, lease_seconds=60
    )
    assert original is not None
    async with submission_database() as session:
        async with session.begin():
            await session.execute(
                update(SubmissionAttempt)
                .where(SubmissionAttempt.vacancy_id == vacancy_id)
                .values(claim_expires_at=func.clock_timestamp() - text("interval '1 second'"))
            )
    class CapturingRedis:
        def __init__(self):
            self.calls = []

        async def enqueue_job(self, *args, **kwargs):
            self.calls.append((args, kwargs))
            return object()

    redis = CapturingRedis()
    assert (
        await enqueue_approved_submissions(
            {
                "submission_session_factory": submission_database,
                "redis": redis,
            }
        )
        == 1
    )
    assert redis.calls[0][0][1:] == (str(user_id), str(vacancy_id))
    adapter = FakeHHSubmission(
        HHSubmissionEvidence(
            evidence_type="success_marker",
            marker="vacancy-response-success",
            response_id="synthetic-recovered-response",
        )
    )
    ctx = {
        "submission_service": service,
        "submission_hh_sessions": HHSessions(
            submission_database, public_base_url="https://service.example"
        ),
        "submission_browser": FakeBrowser(),
        "submission_adapter_factory": lambda context: adapter,
        "submission_claim_seconds": 60,
    }

    assert await run_approved_submission(ctx, user_id, vacancy_id) is True

    assert adapter.evidence_checks == 1
    assert adapter.submit_calls == 0


class FlakyTelegram:
    def __init__(self):
        self.calls = 0
        self.cards = []

    async def send_vacancy_card(self, telegram_id, card):
        self.calls += 1
        self.cards.append((telegram_id, card))
        assert isinstance(card.letter, TelegramHTMLLetter)
        if self.calls == 1:
            raise RuntimeError("synthetic Telegram outage")
        return 999


class PausingTelegram(RecordingTelegram):
    def __init__(self):
        super().__init__()
        self.calls = 0
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def send_vacancy_card(self, telegram_id, card):
        self.calls += 1
        self.entered.set()
        await self.release.wait()
        return await super().send_vacancy_card(telegram_id, card)


@pytest.mark.asyncio
async def test_identity_quarantine_after_reservation_blocks_external_card_send(
    submission_database,
):
    user_id, vacancy_id = await _seed_delivered(submission_database, 34)
    async with submission_database() as session:
        async with session.begin():
            vacancy = await session.get(Vacancy, vacancy_id)
            vacancy.state = VacancyState.PREPARED
            vacancy.delivered_at = None
            vacancy.telegram_message_id = None
            vacancy.delivery_entitlement_kind = None
            user = await session.get(User, user_id)
            user.trial_cards_delivered = 0

    class PausingEntitlements(EntitlementService):
        def __init__(self, session_factory):
            super().__init__(session_factory)
            self.reserved = asyncio.Event()
            self.release = asyncio.Event()
            self.reserve_calls = 0

        async def reserve_trial_card(self, user_id, vacancy_id):
            result = await super().reserve_trial_card(user_id, vacancy_id)
            self.reserve_calls += 1
            if self.reserve_calls == 1:
                self.reserved.set()
                await self.release.wait()
            return result

    entitlements = PausingEntitlements(submission_database)
    telegram = RecordingTelegram()
    notifications = NotificationService(
        submission_database,
        entitlements,
        telegram,
    )
    await notifications.queue_vacancy_card(user_id, vacancy_id)

    delivery = asyncio.create_task(
        notifications.deliver_vacancy_card(user_id, vacancy_id)
    )
    await entitlements.reserved.wait()
    async with submission_database() as session:
        async with session.begin():
            user = await session.get(User, user_id)
            account = await session.scalar(
                select(HHAccount).where(HHAccount.user_id == user_id)
            )
            now = datetime.now(timezone.utc)
            user.identity_conflicted_at = now
            account.identity_conflicted_at = now
            account.state = HHAccountState.REAUTH_REQUIRED
            account.last_error_code = "identity_conflict"
    entitlements.release.set()

    assert await delivery is False
    assert telegram.cards == []


@pytest.mark.asyncio
async def test_quarantine_wins_gap_after_second_check_before_external_boundary(
    submission_database,
):
    user_id, vacancy_id = await _seed_delivered(submission_database, 35)
    async with submission_database() as session:
        async with session.begin():
            vacancy = await session.get(Vacancy, vacancy_id)
            vacancy.state = VacancyState.PREPARED
            vacancy.delivered_at = None
            vacancy.telegram_message_id = None
            vacancy.delivery_entitlement_kind = None
            user = await session.get(User, user_id)
            user.trial_cards_delivered = 0

    class PauseAfterSecondCheck(EntitlementService):
        def __init__(self, session_factory):
            super().__init__(session_factory)
            self.calls = 0
            self.second_check_committed = asyncio.Event()
            self.release = asyncio.Event()

        async def reserve_trial_card(self, owner_id, owner_vacancy_id):
            result = await super().reserve_trial_card(
                owner_id,
                owner_vacancy_id,
            )
            self.calls += 1
            if self.calls == 2:
                self.second_check_committed.set()
                await self.release.wait()
            return result

    entitlements = PauseAfterSecondCheck(submission_database)
    telegram = RecordingTelegram()
    notifications = NotificationService(
        submission_database,
        entitlements,
        telegram,
    )
    await notifications.queue_vacancy_card(user_id, vacancy_id)

    delivery = asyncio.create_task(
        notifications.deliver_vacancy_card(user_id, vacancy_id)
    )
    await asyncio.wait_for(
        entitlements.second_check_committed.wait(),
        timeout=2,
    )
    assert await asyncio.wait_for(
        _quarantine_seeded_user(submission_database, user_id),
        timeout=2,
    ) == (user_id,)
    entitlements.release.set()

    assert await asyncio.wait_for(delivery, timeout=2) is False
    assert telegram.cards == []
    async with submission_database() as session:
        user = await session.get(User, user_id)
        vacancy = await session.get(Vacancy, vacancy_id)
        notice = await session.scalar(
            select(Notification).where(
                Notification.vacancy_id == vacancy_id,
                Notification.kind == "vacancy_card",
            )
        )
    assert user.identity_conflicted_at is not None
    assert vacancy.delivery_reserved_at is None
    assert notice.status == NotificationState.DEAD


@pytest.mark.asyncio
async def test_external_send_wins_before_quarantine_without_duplicate(
    submission_database,
):
    user_id, vacancy_id = await _seed_delivered(submission_database, 36)
    async with submission_database() as session:
        async with session.begin():
            vacancy = await session.get(Vacancy, vacancy_id)
            vacancy.state = VacancyState.PREPARED
            vacancy.delivered_at = None
            vacancy.telegram_message_id = None
            vacancy.delivery_entitlement_kind = None
            user = await session.get(User, user_id)
            user.trial_cards_delivered = 0

    telegram = PausingTelegram()
    notifications = NotificationService(
        submission_database,
        EntitlementService(submission_database),
        telegram,
    )
    await notifications.queue_vacancy_card(user_id, vacancy_id)
    delivery = asyncio.create_task(
        notifications.deliver_vacancy_card(user_id, vacancy_id)
    )
    await asyncio.wait_for(telegram.entered.wait(), timeout=2)

    quarantine = asyncio.create_task(
        _quarantine_seeded_user(submission_database, user_id)
    )
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(asyncio.shield(quarantine), timeout=0.1)

    telegram.release.set()
    assert await asyncio.wait_for(delivery, timeout=2) is True
    assert await asyncio.wait_for(quarantine, timeout=2) == (user_id,)
    assert telegram.calls == 1

    async with submission_database() as session:
        user = await session.get(User, user_id)
        vacancy = await session.get(Vacancy, vacancy_id)
        notice = await session.scalar(
            select(Notification).where(
                Notification.vacancy_id == vacancy_id,
                Notification.kind == "vacancy_card",
            )
        )
    assert user.identity_conflicted_at is not None
    assert vacancy.state == VacancyState.DELIVERED
    assert vacancy.telegram_message_id == 811
    assert notice.status == NotificationState.SENT
    assert await notifications.deliver_vacancy_card(user_id, vacancy_id) is False
    assert telegram.calls == 1


@pytest.mark.asyncio
async def test_cancelled_external_send_releases_user_lock_and_stays_uncertain(
    submission_database,
):
    user_id, vacancy_id = await _seed_delivered(submission_database, 37)
    async with submission_database() as session:
        async with session.begin():
            vacancy = await session.get(Vacancy, vacancy_id)
            vacancy.state = VacancyState.PREPARED
            vacancy.delivered_at = None
            vacancy.telegram_message_id = None
            vacancy.delivery_entitlement_kind = None
            user = await session.get(User, user_id)
            user.trial_cards_delivered = 0

    telegram = PausingTelegram()
    notifications = NotificationService(
        submission_database,
        EntitlementService(submission_database),
        telegram,
    )
    await notifications.queue_vacancy_card(user_id, vacancy_id)
    delivery = asyncio.create_task(
        notifications.deliver_vacancy_card(user_id, vacancy_id)
    )
    await asyncio.wait_for(telegram.entered.wait(), timeout=2)
    delivery.cancel()
    with pytest.raises(asyncio.CancelledError):
        await delivery

    assert await asyncio.wait_for(
        _quarantine_seeded_user(submission_database, user_id),
        timeout=2,
    ) == (user_id,)
    assert await notifications.deliver_vacancy_card(user_id, vacancy_id) is False
    assert telegram.calls == 1
    async with submission_database() as session:
        notice = await session.scalar(
            select(Notification).where(
                Notification.vacancy_id == vacancy_id,
                Notification.kind == "vacancy_card",
            )
        )
    assert notice.status == NotificationState.DELIVERY_UNCERTAIN


@pytest.mark.asyncio
async def test_ambiguous_telegram_failure_is_never_automatically_resent(
    submission_database,
):
    user_id, delivered_id = await _seed_delivered(submission_database, 7)
    async with submission_database() as session:
        async with session.begin():
            delivered = await session.get(Vacancy, delivered_id)
            delivered.state = VacancyState.PREPARED
            delivered.delivered_at = None
            delivered.telegram_message_id = None
            delivered.delivery_entitlement_kind = None
            user = await session.get(User, user_id)
            user.trial_cards_delivered = 0
    entitlements = EntitlementService(submission_database, trial_card_limit=3)
    telegram = FlakyTelegram()
    notifications = NotificationService(
        submission_database, entitlements, telegram
    )

    await notifications.queue_vacancy_card(user_id, delivered_id)
    assert await notifications.deliver_vacancy_card(user_id, delivered_id) is False
    assert await entitlements.remaining_trial_cards(user_id) == 2
    async with submission_database() as session:
        async with session.begin():
            notice = await session.scalar(
                select(Notification).where(
                    Notification.vacancy_id == delivered_id
                )
            )
            notice.next_attempt_at = (
                datetime.now(timezone.utc) - timedelta(seconds=1)
            )
    class Redis:
        async def enqueue_job(self, *args, **kwargs):
            return object()

    assert (
        await enqueue_due_notifications(
            {
                "submission_session_factory": submission_database,
                "notification_service": notifications,
                "redis": Redis(),
            }
        )
        == 0
    )
    assert await notifications.deliver_vacancy_card(user_id, delivered_id) is False
    assert telegram.calls == 1
    assert await entitlements.remaining_trial_cards(user_id) == 2
    async with submission_database() as session:
        vacancy = await session.get(Vacancy, delivered_id)
        user = await session.get(User, user_id)
        notice = await session.scalar(
            select(Notification).where(Notification.vacancy_id == delivered_id)
        )
    assert vacancy.telegram_message_id is None
    assert vacancy.delivery_reserved_at is not None
    assert notice.telegram_message_id is None
    assert notice.status == NotificationState.DELIVERY_UNCERTAIN
    assert notice.last_error_code == "delivery_uncertain"
    assert user.trial_cards_delivered == 0


@pytest.mark.asyncio
async def test_reclaimed_notification_rejects_stale_worker_evidence(
    submission_database,
):
    user_id, vacancy_id = await _seed_delivered(submission_database, 20)
    async with submission_database() as session:
        async with session.begin():
            vacancy = await session.get(Vacancy, vacancy_id)
            vacancy.state = VacancyState.PREPARED
            vacancy.delivered_at = None
            vacancy.telegram_message_id = None
            vacancy.delivery_entitlement_kind = None
            user = await session.get(User, user_id)
            user.trial_cards_delivered = 0

    class RacingTelegram:
        def __init__(self):
            self.calls = 0
            self.started = [asyncio.Event(), asyncio.Event()]
            self.release = [asyncio.Event(), asyncio.Event()]

        async def send_vacancy_card(self, telegram_id, card):
            index = self.calls
            self.calls += 1
            self.started[index].set()
            await self.release[index].wait()
            return type(
                "Message",
                (),
                {
                    "message_id": 1001 + index,
                    "chat": type("Chat", (), {"id": telegram_id})(),
                },
            )()

    telegram = RacingTelegram()
    notifications = NotificationService(
        submission_database,
        EntitlementService(submission_database),
        telegram,
    )
    await notifications.queue_vacancy_card(user_id, vacancy_id)

    stale = asyncio.create_task(
        notifications.deliver_vacancy_card(user_id, vacancy_id)
    )
    await telegram.started[0].wait()
    async with submission_database() as session:
        async with session.begin():
            notice = await session.scalar(
                select(Notification).where(Notification.vacancy_id == vacancy_id)
            )
            notice.next_attempt_at = (
                datetime.now(timezone.utc) - timedelta(seconds=1)
            )
    current = asyncio.create_task(
        notifications.deliver_vacancy_card(user_id, vacancy_id)
    )
    await asyncio.sleep(0.05)
    assert current.done()
    assert await current is False
    assert telegram.calls == 1
    telegram.release[0].set()
    assert await stale is True
    async with submission_database() as session:
        vacancy = await session.get(Vacancy, vacancy_id)
        notice = await session.scalar(
            select(Notification).where(Notification.vacancy_id == vacancy_id)
        )
    assert vacancy.telegram_message_id == 1001
    assert notice.telegram_message_id == 1001
    assert notice.status == NotificationState.SENT


@pytest.mark.asyncio
async def test_transient_entitlement_failure_is_bounded_retry_not_dead(
    submission_database,
):
    user_id, vacancy_id = await _seed_delivered(submission_database, 22)
    async with submission_database() as session:
        async with session.begin():
            vacancy = await session.get(Vacancy, vacancy_id)
            vacancy.state = VacancyState.PREPARED
            vacancy.delivered_at = None
            vacancy.telegram_message_id = None
            vacancy.delivery_entitlement_kind = None

    class UnavailableEntitlements:
        async def reserve_trial_card(self, *args):
            raise ConnectionError("synthetic database pool outage")

    notifications = NotificationService(
        submission_database,
        UnavailableEntitlements(),
        RecordingTelegram(),
    )
    await notifications.queue_vacancy_card(user_id, vacancy_id)

    assert await notifications.deliver_vacancy_card(user_id, vacancy_id) is False

    async with submission_database() as session:
        notice = await session.scalar(
            select(Notification).where(
                Notification.vacancy_id == vacancy_id,
                Notification.kind == "vacancy_card",
            )
        )
        visible_error = await session.scalar(
            select(Notification.id).where(
                Notification.vacancy_id == vacancy_id,
                Notification.kind == "delivery_error",
            )
        )
    assert notice.status == NotificationState.PENDING
    assert notice.last_error_code == "entitlement_check_failed"
    assert notice.attempt_count == 1
    assert visible_error is None


@pytest.mark.asyncio
async def test_transient_card_storage_failure_is_bounded_retry_not_dead(
    submission_database,
):
    user_id, vacancy_id = await _seed_delivered(submission_database, 23)
    async with submission_database() as session:
        async with session.begin():
            vacancy = await session.get(Vacancy, vacancy_id)
            vacancy.state = VacancyState.PREPARED
            vacancy.delivered_at = None
            vacancy.telegram_message_id = None
            vacancy.delivery_entitlement_kind = None
            user = await session.get(User, user_id)
            user.trial_cards_delivered = 0
    notifications = NotificationService(
        submission_database,
        EntitlementService(submission_database),
        RecordingTelegram(),
    )
    await notifications.queue_vacancy_card(user_id, vacancy_id)

    async def unavailable_card(*args):
        raise ConnectionError("synthetic storage outage")

    notifications._load_card = unavailable_card
    assert await notifications.deliver_vacancy_card(user_id, vacancy_id) is False

    async with submission_database() as session:
        notice = await session.scalar(
            select(Notification).where(
                Notification.vacancy_id == vacancy_id,
                Notification.kind == "vacancy_card",
            )
        )
    assert notice.status == NotificationState.PENDING
    assert notice.last_error_code == "notification_material_load_failed"
    assert notice.attempt_count == 1


@pytest.mark.asyncio
async def test_corrupt_card_material_becomes_dead_and_queues_visible_error(
    submission_database,
):
    user_id, vacancy_id = await _seed_delivered(submission_database, 21)
    async with submission_database() as session:
        async with session.begin():
            vacancy = await session.get(Vacancy, vacancy_id)
            vacancy.state = VacancyState.PREPARED
            vacancy.delivered_at = None
            vacancy.telegram_message_id = None
            vacancy.delivery_entitlement_kind = None
            vacancy.letter_text_encrypted = "corrupt-ciphertext"
            user = await session.get(User, user_id)
            user.trial_cards_delivered = 0
    telegram = RecordingTelegram()
    notifications = NotificationService(
        submission_database,
        EntitlementService(submission_database),
        telegram,
    )
    await notifications.queue_vacancy_card(user_id, vacancy_id)

    assert await notifications.deliver_vacancy_card(user_id, vacancy_id) is False

    async with submission_database() as session:
        original = await session.scalar(
            select(Notification).where(
                Notification.vacancy_id == vacancy_id,
                Notification.kind == "vacancy_card",
            )
        )
        visible_error = await session.scalar(
            select(Notification).where(
                Notification.vacancy_id == vacancy_id,
                Notification.kind == "delivery_error",
            )
        )
        dead_event = await session.scalar(
            select(AuditEvent.id).where(
                AuditEvent.user_id == user_id,
                AuditEvent.event_type == "notification_dead",
            )
        )
    assert original.status == NotificationState.DEAD
    assert original.last_error_code == "notification_material_invalid"
    assert visible_error.status == NotificationState.PENDING
    assert dead_event is not None
    assert telegram.cards == []


@pytest.mark.asyncio
async def test_missing_card_material_is_known_permanent_not_retried(
    submission_database,
):
    user_id, vacancy_id = await _seed_delivered(submission_database, 24)
    async with submission_database() as session:
        async with session.begin():
            vacancy = await session.get(Vacancy, vacancy_id)
            vacancy.state = VacancyState.PREPARED
            vacancy.delivered_at = None
            vacancy.telegram_message_id = None
            vacancy.delivery_entitlement_kind = None
            user = await session.get(User, user_id)
            user.trial_cards_delivered = 0
    notifications = NotificationService(
        submission_database,
        EntitlementService(submission_database),
        RecordingTelegram(),
    )
    await notifications.queue_vacancy_card(user_id, vacancy_id)
    async with submission_database() as session:
        async with session.begin():
            vacancy = await session.get(Vacancy, vacancy_id)
            vacancy.letter_text_encrypted = None

    assert await notifications.deliver_vacancy_card(user_id, vacancy_id) is False

    async with submission_database() as session:
        notice = await session.scalar(
            select(Notification).where(
                Notification.vacancy_id == vacancy_id,
                Notification.kind == "vacancy_card",
            )
        )
    assert notice.status == NotificationState.DEAD
    assert notice.last_error_code == "notification_material_invalid"
    assert notice.attempt_count == 1


class CrashAfterTelegramEvidence:
    def __init__(self, real):
        self.real = real
        self.failed = False

    async def reserve_trial_card(self, *args):
        return await self.real.reserve_trial_card(*args)

    async def release_failed_delivery(self, *args, **kwargs):
        return await self.real.release_failed_delivery(*args, **kwargs)

    async def record_card_delivery(self, *args, **kwargs):
        if not self.failed:
            self.failed = True
            raise RuntimeError("synthetic crash after Telegram evidence")
        return await self.real.record_card_delivery(*args, **kwargs)


@pytest.mark.asyncio
async def test_retry_reconciles_stored_telegram_evidence_without_duplicate_message(
    submission_database,
):
    user_id, vacancy_id = await _seed_delivered(submission_database, 8)
    async with submission_database() as session:
        async with session.begin():
            vacancy = await session.get(Vacancy, vacancy_id)
            vacancy.state = VacancyState.PREPARED
            vacancy.delivered_at = None
            vacancy.telegram_message_id = None
            vacancy.delivery_entitlement_kind = None
            user = await session.get(User, user_id)
            user.trial_cards_delivered = 0
    real = EntitlementService(submission_database, trial_card_limit=3)
    crash_once = CrashAfterTelegramEvidence(real)
    telegram = FlakyTelegram()
    telegram.calls = 1  # The next call succeeds and returns message id 999.
    notifications = NotificationService(
        submission_database, crash_once, telegram
    )
    await notifications.queue_vacancy_card(user_id, vacancy_id)

    assert await notifications.deliver_vacancy_card(user_id, vacancy_id) is False
    assert telegram.calls == 2
    assert await notifications.deliver_vacancy_card(user_id, vacancy_id) is True

    assert telegram.calls == 2
    async with submission_database() as session:
        vacancy = await session.get(Vacancy, vacancy_id)
        user = await session.get(User, user_id)
    assert vacancy.telegram_message_id == 999
    assert user.trial_cards_delivered == 1


@pytest.mark.asyncio
async def test_positive_telegram_evidence_keeps_trial_reservation_until_reconciled(
    submission_database,
):
    user_id, vacancy_id = await _seed_delivered(submission_database, 9)
    async with submission_database() as session:
        async with session.begin():
            vacancy = await session.get(Vacancy, vacancy_id)
            vacancy.state = VacancyState.PREPARED
            vacancy.delivered_at = None
            vacancy.telegram_message_id = None
            vacancy.delivery_entitlement_kind = None
            user = await session.get(User, user_id)
            user.trial_cards_delivered = 0
    real = EntitlementService(submission_database, trial_card_limit=3)
    notifications = NotificationService(
        submission_database,
        CrashAfterTelegramEvidence(real),
        FlakyTelegram(),
    )
    notifications._telegram.calls = 1
    await notifications.queue_vacancy_card(user_id, vacancy_id)

    assert await notifications.deliver_vacancy_card(user_id, vacancy_id) is False

    async with submission_database() as session:
        vacancy = await session.get(Vacancy, vacancy_id)
        notice = await session.scalar(
            select(Notification).where(Notification.vacancy_id == vacancy_id)
        )
    assert notice.telegram_message_id == 999
    assert vacancy.delivery_reserved_at is not None
