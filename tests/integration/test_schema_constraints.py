import asyncio
import base64
import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from cryptography.fernet import InvalidToken
from sqlalchemy import delete, func, inspect, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.security as security
import app.models as models
from app.models import (
    Base,
    BillingQuote,
    HHAccount,
    Notification,
    Payment,
    PaymentEventRecord,
    HHLoginToken,
    HHAuthorizationSession,
    Resume,
    SearchProfile,
    SearchProfileVersion,
    SearchJob,
    Subscription,
    User,
    Vacancy,
    VacancyEvent,
    SubmissionAttempt,
    TrialIdentity,
)
from app.services.entitlements import EntitlementService
from app.services.hh_sessions import HHSessions


EXPECTED_TABLES = {
    "users",
    "invitations",
    "hh_accounts",
    "trial_identities",
    "account_deletion_requests",
    "resumes",
    "search_profiles",
    "search_profile_versions",
    "search_profile_drafts",
    "vacancies",
    "submission_attempts",
    "subscriptions",
    "billing_quotes",
    "account_login_tokens",
    "account_checkout_tokens",
    "robokassa_orders",
    "payments",
    "payment_event_records",
    "audit_events",
    "notifications",
    "hh_login_tokens",
    "hh_authorization_sessions",
    "resume_summary_proposals",
    "resume_summary_versions",
    "pdf_decode_leases",
    "search_jobs",
    "vacancy_events",
}


def _test_database_url():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.fail(
            "TEST_DATABASE_URL is required for PostgreSQL schema integration tests",
            pytrace=False,
        )
    if not url.startswith("postgresql"):
        pytest.fail(
            "TEST_DATABASE_URL must target PostgreSQL; SQLite is not supported",
            pytrace=False,
        )
    if not (make_url(url).database or "").endswith("_test"):
        pytest.fail(
            "TEST_DATABASE_URL must name a dedicated database ending in _test",
            pytrace=False,
        )
    return url


def _alembic_config(database_url, schema):
    config = Config(str(Path(__file__).parents[2] / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", database_url)
    config.attributes["schema"] = schema
    return config


async def _schema_tables(database_url, schema):
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection:
            return await connection.run_sync(
                lambda sync_connection: set(
                    inspect(sync_connection).get_table_names(schema=schema)
                )
            )
    finally:
        await engine.dispose()


async def _create_schema(database_url, schema):
    engine = create_async_engine(database_url)
    try:
        async with engine.begin() as connection:
            await connection.execute(text('CREATE SCHEMA "%s"' % schema))
    finally:
        await engine.dispose()


async def _drop_schema(database_url, schema):
    engine = create_async_engine(database_url)
    try:
        async with engine.begin() as connection:
            await connection.execute(text('DROP SCHEMA "%s" CASCADE' % schema))
    finally:
        await engine.dispose()


@pytest.fixture(scope="module")
def migrated_schema():
    database_url = _test_database_url()
    schema = "task2_%s" % uuid.uuid4().hex
    config = _alembic_config(database_url, schema)
    lifecycle = {}

    asyncio.run(_create_schema(database_url, schema))
    try:
        command.upgrade(config, "head")
        lifecycle["first_upgrade"] = asyncio.run(
            _schema_tables(database_url, schema)
        )
        command.downgrade(config, "base")
        lifecycle["downgrade"] = asyncio.run(_schema_tables(database_url, schema))
        command.upgrade(config, "head")
        lifecycle["second_upgrade"] = asyncio.run(
            _schema_tables(database_url, schema)
        )
        command.check(config)
        yield database_url, schema, lifecycle
    finally:
        if asyncio.run(_schema_tables(database_url, schema)):
            command.downgrade(config, "base")
        asyncio.run(_drop_schema(database_url, schema))


@pytest_asyncio.fixture
async def migrated_engine(migrated_schema):
    database_url, schema, _ = migrated_schema
    engine = create_async_engine(
        database_url,
        connect_args={"server_settings": {"search_path": schema}},
    )
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def db_session(migrated_engine):
    connection = await migrated_engine.connect()
    transaction = await connection.begin()
    factory = async_sessionmaker(connection, expire_on_commit=False)
    session = factory()
    try:
        yield session
    finally:
        await session.close()
        if transaction.is_active:
            await transaction.rollback()
        await connection.close()


@pytest.fixture
def encryption_keys(monkeypatch):
    key = base64.urlsafe_b64encode(b"a" * 32).decode().rstrip("=")
    settings = SimpleNamespace(
        session_encryption_keys="v1:%s" % key,
        session_encryption_active_version="v1",
    )
    monkeypatch.setattr(security, "get_settings", lambda: settings)


def test_orm_sensitive_columns_are_encrypted_envelope_contracts():
    assert "candidate_summary_encrypted" in Resume.__table__.columns
    assert "candidate_summary" not in Resume.__table__.columns
    assert "extracted_data_encrypted" in Vacancy.__table__.columns
    assert "evaluation_encrypted" in Vacancy.__table__.columns
    assert "letter_text_encrypted" in Vacancy.__table__.columns
    assert "extracted_data" not in Vacancy.__table__.columns
    assert "evaluation" not in Vacancy.__table__.columns
    assert "letter_text" not in Vacancy.__table__.columns
    assert "payload_encrypted" in Notification.__table__.columns
    assert "payload" not in Notification.__table__.columns
    assert "terminal_failure_at" in Vacancy.__table__.columns
    assert "terminal_failure_at" in SubmissionAttempt.__table__.columns
    assert set(HHLoginToken.__table__.columns.keys()) == {
        "id",
        "user_id",
        "token_hash",
        "expires_at",
        "consumed_at",
        "created_at",
    }
    assert {
        "id",
        "user_id",
        "generation",
        "nonce_hash",
        "runtime_id",
        "status",
        "expires_at",
        "completed_at",
        "revoked_at",
        "destroy_pending",
        "destroy_attempts",
        "destroy_last_error",
        "destroyed_at",
        "created_at",
        "updated_at",
    } == set(HHAuthorizationSession.__table__.columns.keys())
    assert {
        "auth_generation",
        "session_generation",
        "session_ciphertext_hash",
        "hh_identity_version",
    } <= set(HHAccount.__table__.columns.keys())
    proposal = getattr(models, "ResumeSummaryProposal", None)
    version = getattr(models, "ResumeSummaryVersion", None)
    pdf_lease = getattr(models, "PDFDecodeLease", None)
    assert proposal is not None
    assert version is not None
    assert pdf_lease is not None
    assert set(pdf_lease.__table__.columns.keys()) == {
        "id",
        "user_id",
        "lease_token_hash",
        "expires_at",
        "created_at",
    }
    assert {
        "id",
        "user_id",
        "resume_id",
        "source_digest",
        "state",
        "summary_encrypted",
        "model_provider",
        "model_name",
        "requested_by_user_id",
        "idempotency_key_hash",
        "claim_id",
        "claim_expires_at",
        "failure_code",
        "created_at",
        "updated_at",
    } == set(proposal.__table__.columns.keys())
    assert {
        "id",
        "user_id",
        "resume_id",
        "proposal_id",
        "version",
        "source_digest",
        "summary_encrypted",
        "confirmed_by_user_id",
        "confirmation_idempotency_hash",
        "confirmed_at",
        "created_at",
    } == set(version.__table__.columns.keys())
    assert "candidate_summary" not in set(version.__table__.columns.keys())
    assert {
        "artifact_digest",
        "current_summary_version_id",
    } <= set(Resume.__table__.columns.keys())
    assert {
        "confirmed_summary_version_id",
        "ai_claim_id",
        "ai_claim_kind",
        "ai_claim_source_state",
        "ai_claim_expires_at",
        "ai_claim_summary_version_id",
        "ai_claim_profile_version_id",
    } <= set(Vacancy.__table__.columns.keys())
    assert "filtered_at" in Vacancy.__table__.columns
    assert {
        "id",
        "user_id",
        "profile_id",
        "profile_version_id",
        "scheduled_slot",
        "state",
        "enqueued_at",
        "claim_id",
        "claimed_at",
        "lease_expires_at",
        "completed_at",
        "failure_code",
        "attempt_count",
        "created_at",
        "updated_at",
    } == set(SearchJob.__table__.columns.keys())
    assert {
        "id",
        "user_id",
        "vacancy_id",
        "profile_version_id",
        "event_type",
        "occurred_at",
        "failure_code",
        "created_at",
    } == set(VacancyEvent.__table__.columns.keys())


def test_orm_notification_target_is_derived_from_user():
    assert "telegram_chat_id" not in Notification.__table__.columns


def test_orm_invoice_payload_is_a_constrained_hash():
    assert "invoice_payload_hash" in Payment.__table__.columns
    assert "invoice_payload" not in Payment.__table__.columns
    assert any(
        constraint.name == "ck_payments_invoice_payload_sha256"
        for constraint in Payment.__table__.constraints
    )


def test_orm_billing_quotes_and_events_store_no_raw_invoice_secret():
    assert "invoice_payload_hash" in BillingQuote.__table__.columns
    assert "invoice_payload" not in BillingQuote.__table__.columns
    assert {
        "quote_id",
        "provider_payment_charge_id",
    } <= set(Payment.__table__.columns.keys())
    assert {
        "pre_checkout_query_id",
        "pre_checkout_accepted_at",
    } <= set(BillingQuote.__table__.columns.keys())
    assert all(
        constraint.name != "uq_payment_quote"
        for constraint in Payment.__table__.constraints
    )
    assert "details" in PaymentEventRecord.__table__.columns


def test_orm_current_version_relationship_is_deferred_and_deletion_safe():
    constraint = next(
        constraint
        for constraint in SearchProfile.__table__.foreign_key_constraints
        if constraint.name == "fk_search_profiles_current_version_user"
    )
    assert constraint.deferrable is True
    assert constraint.initially == "DEFERRED"
    assert constraint.ondelete is None
    resume_constraint = next(
        constraint
        for constraint in Resume.__table__.foreign_key_constraints
        if constraint.name == "fk_resumes_current_summary_version_user"
    )
    assert resume_constraint.deferrable is True
    assert resume_constraint.initially == "DEFERRED"
    assert resume_constraint.ondelete is None


@pytest.mark.asyncio
async def test_migration_upgrade_downgrade_reupgrade_and_metadata_parity(
    migrated_engine, migrated_schema
):
    _, schema, lifecycle = migrated_schema
    async with migrated_engine.connect() as connection:
        table_names = await connection.run_sync(
            lambda sync_connection: set(
                inspect(sync_connection).get_table_names(schema=schema)
            )
        )

    assert lifecycle["first_upgrade"] == EXPECTED_TABLES | {"alembic_version"}
    assert lifecycle["downgrade"] == {"alembic_version"}
    assert lifecycle["second_upgrade"] == EXPECTED_TABLES | {"alembic_version"}
    assert table_names == EXPECTED_TABLES | {"alembic_version"}
    assert set(Base.metadata.tables) == EXPECTED_TABLES


@pytest.mark.asyncio
async def test_migration_columns_indexes_checks_and_composite_foreign_keys(
    migrated_engine, migrated_schema
):
    _, schema, _ = migrated_schema

    def inspect_contract(connection):
        inspector = inspect(connection)
        columns = {
            table: {column["name"] for column in inspector.get_columns(table, schema)}
            for table in (
                "resumes",
                "resume_summary_proposals",
                "resume_summary_versions",
                "pdf_decode_leases",
                "vacancies",
                "submission_attempts",
                "payments",
                "notifications",
                "hh_accounts",
                "hh_authorization_sessions",
                "search_jobs",
                "vacancy_events",
                "billing_quotes",
                "account_deletion_requests",
            )
        }
        indexes = {
            index["name"]
            for index in inspector.get_indexes("notifications", schema=schema)
        }
        checks = {
            check["name"]: check["sqltext"]
            for check in inspector.get_check_constraints("payments", schema=schema)
        }
        deletion_checks = {
            check["name"]: check["sqltext"]
            for check in inspector.get_check_constraints(
                "account_deletion_requests", schema=schema
            )
        }
        foreign_keys = {
            foreign_key["name"]: foreign_key
            for table in (
                "notifications",
                "payments",
                "search_profiles",
                "resumes",
                "resume_summary_proposals",
                "resume_summary_versions",
                "vacancies",
                "search_jobs",
                "vacancy_events",
            )
            for foreign_key in inspector.get_foreign_keys(table, schema=schema)
        }
        return columns, indexes, checks, deletion_checks, foreign_keys

    async with migrated_engine.connect() as connection:
        (
            columns,
            indexes,
            checks,
            deletion_checks,
            foreign_keys,
        ) = await connection.run_sync(
            inspect_contract
        )

    assert "candidate_summary_encrypted" in columns["resumes"]
    assert "candidate_summary" not in columns["resumes"]
    assert {
        "artifact_digest",
        "current_summary_version_id",
    } <= columns["resumes"]
    assert {
        "source_digest",
        "summary_encrypted",
        "model_provider",
        "model_name",
        "requested_by_user_id",
        "idempotency_key_hash",
        "claim_id",
        "claim_expires_at",
        "failure_code",
    } <= columns["resume_summary_proposals"]
    assert {
        "proposal_id",
        "version",
        "source_digest",
        "summary_encrypted",
        "confirmed_by_user_id",
        "confirmation_idempotency_hash",
        "confirmed_at",
    } <= columns["resume_summary_versions"]
    assert {
        "user_id",
        "lease_token_hash",
        "expires_at",
        "created_at",
    } <= columns["pdf_decode_leases"]
    assert {
        "extracted_data_encrypted",
        "evaluation_encrypted",
        "letter_text_encrypted",
        "terminal_failure_at",
        "confirmed_summary_version_id",
        "ai_claim_id",
        "ai_claim_kind",
        "ai_claim_source_state",
        "ai_claim_expires_at",
        "ai_claim_summary_version_id",
        "ai_claim_profile_version_id",
    } <= columns["vacancies"]
    assert "terminal_failure_at" in columns["submission_attempts"]
    assert {"extracted_data", "evaluation", "letter_text"}.isdisjoint(
        columns["vacancies"]
    )
    assert "invoice_payload_hash" in columns["payments"]
    assert "invoice_payload" not in columns["payments"]
    assert "payload_encrypted" in columns["notifications"]
    assert {
        "pre_checkout_query_id",
        "pre_checkout_accepted_at",
    } <= columns["billing_quotes"]
    assert "claim_id" in columns["notifications"]
    assert {"payload", "telegram_chat_id"}.isdisjoint(columns["notifications"])
    assert "ix_notifications_delivery_queue" in indexes
    assert "ck_payments_invoice_payload_sha256" in checks
    assert "ck_account_deletion_requests_trial_digest_pair" in deletion_checks
    assert {
        "stopped_at",
        "external_destroyed_at",
        "trial_identity_digest",
        "trial_digest_expires_at",
    } <= columns["account_deletion_requests"]
    assert {
        "auth_generation",
        "session_generation",
        "session_ciphertext_hash",
        "hh_identity_version",
    } <= columns["hh_accounts"]
    assert {
        "generation",
        "nonce_hash",
        "runtime_id",
        "status",
        "expires_at",
        "destroy_pending",
        "destroy_attempts",
        "destroy_last_error",
        "destroyed_at",
    } <= columns["hh_authorization_sessions"]
    assert {
        "profile_id",
        "profile_version_id",
        "scheduled_slot",
        "state",
        "claim_id",
        "lease_expires_at",
        "attempt_count",
    } <= columns["search_jobs"]
    assert {
        "vacancy_id",
        "profile_version_id",
        "event_type",
        "occurred_at",
    } <= columns["vacancy_events"]
    assert "filtered_at" in columns["vacancies"]
    assert foreign_keys["fk_notifications_vacancy_user"]["constrained_columns"] == [
        "vacancy_id",
        "user_id",
    ]
    assert foreign_keys["fk_payments_subscription_user"]["constrained_columns"] == [
        "subscription_id",
        "user_id",
    ]
    assert foreign_keys["fk_payments_quote_user"]["constrained_columns"] == [
        "quote_id",
        "user_id",
    ]
    assert foreign_keys["fk_search_profiles_current_version_user"]["options"] == {
        "initially": "DEFERRED",
        "deferrable": True,
    }
    assert foreign_keys["fk_resumes_current_summary_version_user"]["options"] == {
        "initially": "DEFERRED",
        "deferrable": True,
    }
    assert foreign_keys[
        "fk_resume_summary_versions_proposal_user_resume"
    ]["constrained_columns"] == ["proposal_id", "user_id", "resume_id"]
    assert foreign_keys[
        "fk_vacancies_confirmed_summary_user_resume"
    ]["constrained_columns"] == [
        "confirmed_summary_version_id",
        "user_id",
        "resume_id",
    ]
    assert foreign_keys["fk_search_jobs_profile_version_user"][
        "constrained_columns"
    ] == ["profile_version_id", "user_id"]
    assert foreign_keys["fk_vacancy_events_vacancy_user"][
        "constrained_columns"
    ] == ["vacancy_id", "user_id"]


def test_legacy_trial_migration_rebinds_stable_identity_without_reset(
    monkeypatch,
):
    database_url = _test_database_url()
    schema = "task9_legacy_%s" % uuid.uuid4().hex
    config = _alembic_config(database_url, schema)
    user_id = uuid.uuid4()
    second_user_id = uuid.uuid4()
    identity_key = base64.urlsafe_b64encode(b"i" * 32).decode().rstrip("=")
    encryption_key = base64.urlsafe_b64encode(b"e" * 32).decode().rstrip("=")
    monkeypatch.setattr(
        security,
        "get_settings",
        lambda: SimpleNamespace(
            session_encryption_keys="v1:%s" % encryption_key,
            session_encryption_active_version="v1",
            hh_identity_hmac_keys="v1:%s" % identity_key,
            hh_identity_hmac_active_version="v1",
        ),
    )

    async def seed_legacy():
        engine = create_async_engine(
            database_url,
            connect_args={"server_settings": {"search_path": schema}},
        )
        try:
            async with engine.begin() as connection:
                await connection.execute(
                    text(
                        "INSERT INTO users "
                        "(id, telegram_id, state, trial_cards_delivered, "
                        "trial_responses_submitted) "
                        "VALUES (:id, 991901, 'ready', 3, 2), "
                        "(:second_id, 991902, 'ready', 0, 0)"
                    ),
                    {"id": user_id, "second_id": second_user_id},
                )
                await connection.execute(
                    text(
                        "INSERT INTO hh_accounts "
                        "(id, user_id, state, hh_identity_hash) "
                        "VALUES (:id, :user_id, 'pending', :legacy_hash)"
                    ),
                    {
                        "id": uuid.uuid4(),
                        "user_id": user_id,
                        "legacy_hash": "a" * 64,
                    },
                )
        finally:
            await engine.dispose()

    async def reconnect_and_verify():
        engine = create_async_engine(
            database_url,
            connect_args={"server_settings": {"search_path": schema}},
        )
        factory = async_sessionmaker(engine, expire_on_commit=False)
        state = {
            "cookies": [
                {
                    "name": "hhtoken",
                    "value": "legacy-session",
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
        try:
            async with factory() as session:
                legacy = await session.scalar(
                    select(TrialIdentity).where(
                        TrialIdentity.telegram_id == 991901
                    )
                )
                account = await session.scalar(
                    select(HHAccount).where(HHAccount.user_id == user_id)
                )
            assert legacy.cards_delivered == 3
            assert legacy.responses_submitted == 2
            assert legacy.hh_identity_hash is None
            assert legacy.hh_identity_version is None
            assert account.hh_identity_hash is None
            assert account.hh_identity_version is None

            sessions = HHSessions(
                factory, public_base_url="https://service.example"
            )
            await sessions.save_verified_storage_state(
                user_id,
                state,
                account_identity="stable-applicant-legacy",
            )
            first_status = await EntitlementService(factory).trial_status(
                user_id
            )
            assert first_status.remaining_cards == 0

            await sessions.save_verified_storage_state(
                second_user_id,
                state,
                account_identity="stable-applicant-legacy",
            )
            second_status = await EntitlementService(factory).trial_status(
                second_user_id
            )
            assert second_status.remaining_cards == 0

            async with factory() as session:
                rebound = await session.scalar(
                    select(TrialIdentity).where(
                        TrialIdentity.telegram_id == 991901
                    )
                )
            assert rebound.cards_delivered == 3
            assert rebound.responses_submitted == 2
            assert rebound.hh_identity_hash is not None
            assert rebound.hh_identity_version == "v1"
        finally:
            await engine.dispose()

    asyncio.run(_create_schema(database_url, schema))
    try:
        command.upgrade(config, "0008_search_discovery")
        asyncio.run(seed_legacy())
        command.upgrade(config, "head")
        asyncio.run(reconnect_and_verify())
    finally:
        if asyncio.run(_schema_tables(database_url, schema)):
            command.downgrade(config, "base")
        asyncio.run(_drop_schema(database_url, schema))


def test_0010_preserves_legacy_launch_eligibility_round_trip():
    database_url = _test_database_url()
    schema = "task10_legacy_launch_%s" % uuid.uuid4().hex
    config = _alembic_config(database_url, schema)

    async def seed_legacy():
        engine = create_async_engine(
            database_url,
            connect_args={"server_settings": {"search_path": schema}},
        )
        try:
            async with engine.begin() as connection:
                await connection.execute(
                    text(
                        "INSERT INTO users "
                        "(id, telegram_id, state, launch_eligible) "
                        "VALUES (:true_id, 992101, 'ready', true), "
                        "(:false_id, 992102, 'ready', false)"
                    ),
                    {
                        "true_id": uuid.uuid4(),
                        "false_id": uuid.uuid4(),
                    },
                )
        finally:
            await engine.dispose()

    async def read_values():
        engine = create_async_engine(
            database_url,
            connect_args={"server_settings": {"search_path": schema}},
        )
        try:
            async with engine.connect() as connection:
                return list(
                    (
                        await connection.execute(
                            text(
                                "SELECT telegram_id, launch_eligible "
                                "FROM users ORDER BY telegram_id"
                            )
                        )
                    ).all()
                )
        finally:
            await engine.dispose()

    asyncio.run(_create_schema(database_url, schema))
    try:
        command.upgrade(config, "0009_trial_approval")
        asyncio.run(seed_legacy())
        assert asyncio.run(read_values()) == [
            (992101, True),
            (992102, False),
        ]
        command.upgrade(config, "0010_subscriptions_stars")
        assert asyncio.run(read_values()) == [
            (992101, True),
            (992102, False),
        ]
        command.downgrade(config, "0009_trial_approval")
        assert asyncio.run(read_values()) == [
            (992101, True),
            (992102, False),
        ]
    finally:
        if asyncio.run(_schema_tables(database_url, schema)):
            command.downgrade(config, "base")
        asyncio.run(_drop_schema(database_url, schema))


@pytest.mark.asyncio
async def test_terminal_failure_timestamp_is_set_once_and_survives_retry(db_session):
    user = User(telegram_id=991001)
    db_session.add(user)
    await db_session.flush()
    resume = Resume(user_id=user.id, hh_resume_id="failure-resume", title="Failure")
    db_session.add(resume)
    await db_session.flush()
    vacancy = Vacancy(
        user_id=user.id,
        hh_vacancy_id="failure-vacancy",
        resume_id=resume.id,
        state="failed",
    )
    db_session.add(vacancy)
    await db_session.flush()
    vacancy_failure_at = vacancy.terminal_failure_at
    vacancy.state = "found"
    await db_session.flush()
    assert vacancy.terminal_failure_at == vacancy_failure_at

    attempt = SubmissionAttempt(
        user_id=user.id,
        vacancy_id=vacancy.id,
        state="failed",
        approved_at=datetime.now(timezone.utc),
    )
    db_session.add(attempt)
    await db_session.flush()
    attempt_failure_at = attempt.terminal_failure_at
    attempt.state = "claimed"
    attempt.attempt_count = 2
    await db_session.flush()
    assert attempt.terminal_failure_at == attempt_failure_at


@pytest.mark.asyncio
async def test_resume_summary_history_is_tenant_bound_versioned_and_immutable(
    db_session,
):
    proposal_type = getattr(models, "ResumeSummaryProposal", None)
    version_type = getattr(models, "ResumeSummaryVersion", None)
    assert proposal_type is not None
    assert version_type is not None
    owner = User(telegram_id=991101)
    other = User(telegram_id=991102)
    db_session.add_all([owner, other])
    await db_session.flush()
    resume = Resume(
        user_id=owner.id,
        hh_resume_id="summary-history",
        title="Synthetic",
        artifact_digest="a" * 64,
    )
    db_session.add(resume)
    await db_session.flush()
    proposal = proposal_type(
        user_id=owner.id,
        resume_id=resume.id,
        source_digest="a" * 64,
        state="succeeded",
        summary_encrypted="v1.synthetic-proposal",
        model_provider="ollama",
        model_name="synthetic-model",
        requested_by_user_id=owner.id,
        idempotency_key_hash="b" * 64,
    )
    db_session.add(proposal)
    await db_session.flush()
    version = version_type(
        user_id=owner.id,
        resume_id=resume.id,
        proposal_id=proposal.id,
        version=1,
        source_digest="a" * 64,
        summary_encrypted="v1.synthetic-confirmed",
        confirmed_by_user_id=owner.id,
        confirmation_idempotency_hash="c" * 64,
        confirmed_at=datetime.now(timezone.utc),
    )
    db_session.add(version)
    await db_session.flush()
    resume.current_summary_version_id = version.id
    await db_session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
    vacancy = Vacancy(
        user_id=owner.id,
        hh_vacancy_id="summary-history-vacancy",
        resume_id=resume.id,
        confirmed_summary_version_id=version.id,
        state="found",
    )
    db_session.add(vacancy)
    await db_session.flush()

    duplicate = version_type(
        user_id=owner.id,
        resume_id=resume.id,
        proposal_id=uuid.uuid4(),
        version=1,
        source_digest="a" * 64,
        summary_encrypted="v1.duplicate",
        confirmed_by_user_id=owner.id,
        confirmation_idempotency_hash="d" * 64,
        confirmed_at=datetime.now(timezone.utc),
    )
    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            db_session.add(duplicate)
            await db_session.flush()

    wrong_confirmer = version_type(
        user_id=owner.id,
        resume_id=resume.id,
        proposal_id=proposal.id,
        version=2,
        source_digest="a" * 64,
        summary_encrypted="v1.wrong-confirmer",
        confirmed_by_user_id=other.id,
        confirmation_idempotency_hash="e" * 64,
        confirmed_at=datetime.now(timezone.utc),
    )
    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            db_session.add(wrong_confirmer)
            await db_session.flush()

    with pytest.raises(DBAPIError, match="immutable"):
        async with db_session.begin_nested():
            await db_session.execute(
                text(
                    "UPDATE resume_summary_versions "
                    "SET summary_encrypted = 'tampered' WHERE id = :id"
                ),
                {"id": version.id},
            )

    await db_session.delete(owner)
    await db_session.flush()
    assert (
        await db_session.scalar(
            select(func.count())
            .select_from(version_type)
            .where(version_type.resume_id == resume.id)
        )
        == 0
    )
    assert (
        await db_session.scalar(
            select(func.count())
            .select_from(Vacancy)
            .where(Vacancy.id == vacancy.id)
        )
        == 0
    )


@pytest.mark.asyncio
async def test_vacancy_rejects_cross_tenant_confirmed_summary_version(db_session):
    proposal_type = getattr(models, "ResumeSummaryProposal", None)
    version_type = getattr(models, "ResumeSummaryVersion", None)
    assert proposal_type is not None
    assert version_type is not None
    owner = User(telegram_id=991111)
    other = User(telegram_id=991112)
    db_session.add_all([owner, other])
    await db_session.flush()
    owner_resume = Resume(
        user_id=owner.id,
        hh_resume_id="owner-summary",
        title="Owner",
        artifact_digest="1" * 64,
    )
    other_resume = Resume(
        user_id=other.id,
        hh_resume_id="other-summary",
        title="Other",
        artifact_digest="2" * 64,
    )
    db_session.add_all([owner_resume, other_resume])
    await db_session.flush()
    proposal = proposal_type(
        user_id=owner.id,
        resume_id=owner_resume.id,
        source_digest="1" * 64,
        state="succeeded",
        summary_encrypted="v1.owner-proposal",
        model_provider="ollama",
        model_name="synthetic",
        requested_by_user_id=owner.id,
        idempotency_key_hash="3" * 64,
    )
    db_session.add(proposal)
    await db_session.flush()
    version = version_type(
        user_id=owner.id,
        resume_id=owner_resume.id,
        proposal_id=proposal.id,
        version=1,
        source_digest="1" * 64,
        summary_encrypted="v1.owner-version",
        confirmed_by_user_id=owner.id,
        confirmation_idempotency_hash="4" * 64,
        confirmed_at=datetime.now(timezone.utc),
    )
    db_session.add(version)
    await db_session.flush()

    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            db_session.add(
                Vacancy(
                    user_id=other.id,
                    hh_vacancy_id="cross-summary",
                    resume_id=other_resume.id,
                    confirmed_summary_version_id=version.id,
                )
            )
            await db_session.flush()


@pytest.mark.asyncio
async def test_profile_requires_owner(db_session):
    db_session.add(SearchProfile(user_id=uuid.uuid4(), name="Sales"))

    with pytest.raises(IntegrityError):
        await db_session.commit()


@pytest.mark.asyncio
async def test_user_telegram_id_is_unique(db_session):
    db_session.add_all([User(telegram_id=100), User(telegram_id=100)])

    with pytest.raises(IntegrityError):
        await db_session.commit()


@pytest.mark.asyncio
async def test_provider_charge_is_unique(db_session):
    user = User(telegram_id=101)
    db_session.add(user)
    await db_session.flush()
    db_session.add_all(
        [
            Payment(
                user_id=user.id,
                provider="telegram_stars",
                provider_charge_id="charge-1",
                currency="XTR",
                gross_amount=290,
            ),
            Payment(
                user_id=user.id,
                provider="telegram_stars",
                provider_charge_id="charge-1",
                currency="XTR",
                gross_amount=290,
            ),
        ]
    )

    with pytest.raises(IntegrityError):
        await db_session.commit()


@pytest.mark.asyncio
async def test_invoice_payload_accepts_only_sha256_digest(db_session):
    user = User(telegram_id=110)
    db_session.add(user)
    await db_session.flush()
    db_session.add(
        Payment(
            user_id=user.id,
            provider="telegram_stars",
            currency="XTR",
            gross_amount=290,
            invoice_payload_hash="raw-invoice-token",
        )
    )

    with pytest.raises(IntegrityError):
        await db_session.commit()


@pytest.mark.asyncio
async def test_invoice_payload_stores_digest_without_raw_token(db_session):
    raw_token = "single-use-invoice-token"
    user = User(telegram_id=113)
    db_session.add(user)
    await db_session.flush()
    payment = Payment(
        user_id=user.id,
        provider="telegram_stars",
        currency="XTR",
        gross_amount=290,
        invoice_payload_hash=security.hash_token(raw_token),
    )
    db_session.add(payment)
    await db_session.flush()

    stored = await db_session.scalar(
        select(Payment.invoice_payload_hash).where(Payment.id == payment.id)
    )

    assert stored == security.hash_token(raw_token)
    assert raw_token not in stored


@pytest.mark.asyncio
async def test_vacancy_is_unique_per_user_hh_id_and_resume(db_session):
    user = User(telegram_id=102)
    db_session.add(user)
    await db_session.flush()
    resume = Resume(user_id=user.id, hh_resume_id="resume-1", title="Primary")
    db_session.add(resume)
    await db_session.flush()
    db_session.add_all(
        [
            Vacancy(
                user_id=user.id,
                hh_vacancy_id="vacancy-1",
                resume_id=resume.id,
            ),
            Vacancy(
                user_id=user.id,
                hh_vacancy_id="vacancy-1",
                resume_id=resume.id,
            ),
        ]
    )

    with pytest.raises(IntegrityError):
        await db_session.commit()


@pytest.mark.asyncio
async def test_notification_cannot_reference_another_users_vacancy(db_session):
    owner = User(telegram_id=103)
    other_user = User(telegram_id=104)
    db_session.add_all([owner, other_user])
    await db_session.flush()
    resume = Resume(user_id=owner.id, hh_resume_id="resume-2", title="Primary")
    db_session.add(resume)
    await db_session.flush()
    vacancy = Vacancy(
        user_id=owner.id,
        hh_vacancy_id="vacancy-2",
        resume_id=resume.id,
    )
    db_session.add(vacancy)
    await db_session.flush()
    db_session.add(
        Notification(
            user_id=other_user.id,
            vacancy_id=vacancy.id,
            kind="vacancy_card",
            deduplication_key="cross-tenant-notification",
            payload_encrypted="v1.encrypted",
        )
    )

    with pytest.raises(IntegrityError):
        await db_session.commit()


@pytest.mark.asyncio
async def test_notification_chat_target_is_derived_from_owning_user_in_postgresql(
    db_session,
):
    owner = User(telegram_id=107)
    other_user = User(telegram_id=108)
    db_session.add_all([owner, other_user])
    await db_session.flush()
    notification = Notification(
        user_id=owner.id,
        kind="subscription_reminder",
        deduplication_key="derived-telegram-target",
        payload_encrypted="v1.encrypted",
    )
    db_session.add(notification)
    await db_session.flush()

    target = await db_session.scalar(
        select(User.telegram_id)
        .join(Notification, Notification.user_id == User.id)
        .where(Notification.id == notification.id)
    )

    assert target == owner.telegram_id
    assert target != other_user.telegram_id


@pytest.mark.asyncio
async def test_sensitive_plaintext_is_absent_and_envelopes_are_tenant_bound(
    db_session, encryption_keys
):
    owner = User(telegram_id=109)
    other_user = User(telegram_id=111)
    db_session.add_all([owner, other_user])
    await db_session.flush()
    secrets = {
        "summary": b'{"full_name":"Candidate Secret"}',
        "extracted": b'{"description":"Private Vacancy Content"}',
        "evaluation": b'{"reason":"Candidate Match Secret"}',
        "letter": b"Dear Employer, Candidate Secret Letter",
        "notification": b'{"text":"Candidate Secret Notification"}',
    }
    resume = Resume(
        user_id=owner.id,
        hh_resume_id="resume-encrypted",
        title="Primary",
        candidate_summary_encrypted=security.encrypt_bytes(
            owner.id, secrets["summary"]
        ),
    )
    db_session.add(resume)
    await db_session.flush()
    vacancy = Vacancy(
        user_id=owner.id,
        hh_vacancy_id="vacancy-encrypted",
        resume_id=resume.id,
        extracted_data_encrypted=security.encrypt_bytes(
            owner.id, secrets["extracted"]
        ),
        evaluation_encrypted=security.encrypt_bytes(
            owner.id, secrets["evaluation"]
        ),
        letter_text_encrypted=security.encrypt_bytes(owner.id, secrets["letter"]),
    )
    db_session.add(vacancy)
    await db_session.flush()
    notification = Notification(
        user_id=owner.id,
        vacancy_id=vacancy.id,
        kind="vacancy_card",
        deduplication_key="encrypted-notification",
        payload_encrypted=security.encrypt_bytes(owner.id, secrets["notification"]),
    )
    db_session.add(notification)
    await db_session.flush()

    stored = (
        await db_session.execute(
            text(
                """
                SELECT r.candidate_summary_encrypted,
                       v.extracted_data_encrypted,
                       v.evaluation_encrypted,
                       v.letter_text_encrypted,
                       n.payload_encrypted
                FROM resumes AS r
                JOIN vacancies AS v ON v.resume_id = r.id
                JOIN notifications AS n ON n.vacancy_id = v.id
                WHERE r.id = :resume_id
                """
            ),
            {"resume_id": resume.id},
        )
    ).one()

    assert all(
        secret.decode() not in json.dumps(list(stored))
        for secret in secrets.values()
    )
    for envelope, plaintext in zip(stored, secrets.values()):
        assert security.decrypt_bytes(owner.id, envelope) == plaintext
        with pytest.raises(InvalidToken):
            security.decrypt_bytes(other_user.id, envelope)


@pytest.mark.asyncio
async def test_user_and_profile_deletion_resolve_current_version_cycle(db_session):
    user = User(telegram_id=112)
    db_session.add(user)
    await db_session.flush()
    resume = Resume(user_id=user.id, hh_resume_id="resume-delete", title="Primary")
    profile = SearchProfile(user_id=user.id, name="Delete me")
    db_session.add_all([resume, profile])
    await db_session.flush()
    version = SearchProfileVersion(
        user_id=user.id,
        profile_id=profile.id,
        version=1,
        queries=["python"],
        target_titles=["Developer"],
        hh_area_id="1",
        hh_area_name="Moscow",
        work_formats=["remote"],
        resume_id=resume.id,
    )
    db_session.add(version)
    await db_session.flush()
    profile.current_version_id = version.id
    await db_session.flush()

    await db_session.delete(profile)
    await db_session.flush()
    assert await db_session.scalar(
        select(SearchProfileVersion.id).where(
            SearchProfileVersion.id == version.id
        )
    ) is None

    second_profile = SearchProfile(user_id=user.id, name="Delete through user")
    db_session.add(second_profile)
    await db_session.flush()
    second_version = SearchProfileVersion(
        user_id=user.id,
        profile_id=second_profile.id,
        version=1,
        queries=["python"],
        target_titles=["Developer"],
        hh_area_id="1",
        hh_area_name="Moscow",
        work_formats=["remote"],
        resume_id=resume.id,
    )
    db_session.add(second_version)
    await db_session.flush()
    second_profile.current_version_id = second_version.id
    await db_session.flush()

    await db_session.execute(delete(User).where(User.id == user.id))
    await db_session.flush()
    assert await db_session.scalar(
        select(SearchProfile.id).where(SearchProfile.id == second_profile.id)
    ) is None


@pytest.mark.asyncio
async def test_payment_cannot_reference_another_users_subscription(db_session):
    owner = User(telegram_id=105)
    other_user = User(telegram_id=106)
    db_session.add_all([owner, other_user])
    await db_session.flush()
    now = datetime.now(timezone.utc)
    subscription = Subscription(
        user_id=owner.id,
        kind="paid",
        starts_at=now,
        ends_at=now + timedelta(days=30),
    )
    db_session.add(subscription)
    await db_session.flush()
    db_session.add(
        Payment(
            user_id=other_user.id,
            subscription_id=subscription.id,
            provider="telegram_stars",
            provider_charge_id="cross-tenant-payment",
            currency="XTR",
            gross_amount=290,
        )
    )

    with pytest.raises(IntegrityError):
        await db_session.commit()


@pytest.mark.asyncio
async def test_payment_cannot_reference_another_users_billing_quote(db_session):
    owner = User(telegram_id=1_205)
    other_user = User(telegram_id=1_206)
    db_session.add_all([owner, other_user])
    await db_session.flush()
    now = datetime.now(timezone.utc)
    quote = BillingQuote(
        user_id=owner.id,
        provider="telegram_stars",
        currency="XTR",
        gross_amount=41,
        quoted_starts_at=now,
        quoted_ends_at=now + timedelta(days=30),
        promotional_price=True,
        regular_reference_rub=700,
        launch_reference_rub=290,
        subscription_price_stars=41,
        regular_price_stars=83,
        invoice_payload_hash="d" * 64,
        expected_telegram_id=owner.telegram_id,
        expected_bot_id=1,
        expires_at=now + timedelta(minutes=10),
    )
    db_session.add(quote)
    await db_session.flush()
    db_session.add(
        Payment(
            user_id=other_user.id,
            quote_id=quote.id,
            provider="telegram_stars",
            provider_charge_id="cross-tenant-quote",
            currency="XTR",
            gross_amount=41,
        )
    )

    with pytest.raises(IntegrityError):
        await db_session.commit()


@pytest.mark.asyncio
async def test_outstanding_billing_quote_prevents_hard_owner_deletion(db_session):
    owner = User(telegram_id=1_207, state="deleted")
    db_session.add(owner)
    await db_session.flush()
    now = datetime.now(timezone.utc)
    db_session.add(
        BillingQuote(
            user_id=owner.id,
            provider="telegram_stars",
            currency="XTR",
            gross_amount=41,
            quoted_starts_at=now,
            quoted_ends_at=now + timedelta(days=30),
            promotional_price=True,
            regular_reference_rub=700,
            launch_reference_rub=290,
            subscription_price_stars=41,
            regular_price_stars=83,
            invoice_payload_hash="e" * 64,
            expected_telegram_id=owner.telegram_id,
            expected_bot_id=1,
            expires_at=now + timedelta(minutes=10),
        )
    )
    await db_session.flush()

    with pytest.raises(IntegrityError):
        await db_session.execute(delete(User).where(User.id == owner.id))
        await db_session.commit()
