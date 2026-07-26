import asyncio
import base64
import os
import uuid
from datetime import datetime, timezone

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.security as security
from app.enums import HHAccountState, UserState, VacancyState
from app.models import (
    Base,
    HHAccount,
    Resume,
    SearchProfile,
    SearchProfileVersion,
    User,
    Vacancy,
)
from app.services.entitlements import CardLimitReached, EntitlementService


def _test_database_url():
    value = os.environ.get("TEST_DATABASE_URL")
    if not value:
        pytest.skip("TEST_DATABASE_URL is required for trial entitlement tests")
    return value


@pytest_asyncio.fixture
async def entitlement_database(monkeypatch):
    schema = "task9_entitlements_%s" % uuid.uuid4().hex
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
    identity_key = base64.urlsafe_b64encode(b"i" * 32).decode().rstrip("=")
    monkeypatch.setattr(
        security,
        "get_settings",
        lambda: type(
            "Settings",
            (),
            {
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


async def _seed_prepared_vacancies(factory, count=4):
    user_id = uuid.uuid4()
    async with factory() as session:
        async with session.begin():
            user = User(
                id=user_id,
                telegram_id=910_000 + int(user_id.hex[:5], 16),
                state=UserState.READY,
            )
            session.add(user)
            await session.flush()
            resume = Resume(
                id=uuid.uuid4(),
                user_id=user_id,
                hh_resume_id="resume-%s" % user_id.hex,
                title="Synthetic resume",
            )
            session.add(resume)
            await session.flush()
            profile = SearchProfile(
                id=uuid.uuid4(),
                user_id=user_id,
                name="Synthetic profile",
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
                    hh_identity_hash=("a" + user_id.hex)[:64].ljust(64, "0"),
                    hh_identity_version="v1",
                    encrypted_session="synthetic",
                    session_expires_at=datetime(2030, 1, 1, tzinfo=timezone.utc),
                    session_generation=1,
                    session_ciphertext_hash="b" * 64,
                )
            )
            vacancies = []
            for index in range(count):
                vacancy = Vacancy(
                    id=uuid.uuid4(),
                    user_id=user_id,
                    hh_vacancy_id=str(990_000 + index),
                    resume_id=resume.id,
                    profile_version_id=version.id,
                    state=VacancyState.PREPARED,
                    title="Synthetic vacancy %s" % index,
                )
                session.add(vacancy)
                vacancies.append(vacancy)
    return user_id, vacancies


@pytest.mark.asyncio
async def test_failed_delivery_does_not_consume_trial(entitlement_database):
    user_id, vacancies = await _seed_prepared_vacancies(entitlement_database, 1)
    service = EntitlementService(entitlement_database, trial_card_limit=3)

    await service.reserve_trial_card(user_id, vacancies[0].id)
    await service.release_failed_delivery(user_id, vacancies[0].id)

    assert await service.remaining_trial_cards(user_id) == 3
    async with entitlement_database() as session:
        vacancy = await session.get(Vacancy, vacancies[0].id)
        user = await session.get(User, user_id)
    assert vacancy.delivery_reserved_at is None
    assert vacancy.telegram_message_id is None
    assert user.trial_cards_delivered == 0


@pytest.mark.asyncio
async def test_four_concurrent_reservations_expose_exactly_three_trial_cards(
    entitlement_database,
):
    user_id, vacancies = await _seed_prepared_vacancies(entitlement_database, 4)
    service = EntitlementService(entitlement_database, trial_card_limit=3)

    results = await asyncio.gather(
        *(
            service.reserve_trial_card(user_id, vacancy.id)
            for vacancy in vacancies
        ),
        return_exceptions=True,
    )

    assert sum(result is True for result in results) == 3
    assert sum(isinstance(result, CardLimitReached) for result in results) == 1
    assert await service.remaining_trial_cards(user_id) == 0


@pytest.mark.asyncio
async def test_positive_delivery_evidence_consumes_one_card_exactly_once(
    entitlement_database,
):
    user_id, vacancies = await _seed_prepared_vacancies(entitlement_database, 1)
    service = EntitlementService(entitlement_database, trial_card_limit=3)
    vacancy_id = vacancies[0].id

    await service.reserve_trial_card(user_id, vacancy_id)
    assert await service.record_card_delivery(user_id, vacancy_id, 777) is True
    assert await service.record_card_delivery(user_id, vacancy_id, 777) is False

    async with entitlement_database() as session:
        vacancy = await session.get(Vacancy, vacancy_id)
        user = await session.get(User, user_id)
    assert vacancy.state == VacancyState.DELIVERED
    assert vacancy.telegram_message_id == 777
    assert vacancy.delivered_at is not None
    assert user.trial_cards_delivered == 1
    assert await service.remaining_trial_cards(user_id) == 2


@pytest.mark.asyncio
async def test_reconnecting_same_hh_identity_does_not_reset_delivery_count(
    entitlement_database,
):
    user_id, vacancies = await _seed_prepared_vacancies(entitlement_database, 2)
    service = EntitlementService(entitlement_database, trial_card_limit=3)

    await service.reserve_trial_card(user_id, vacancies[0].id)
    await service.record_card_delivery(user_id, vacancies[0].id, 501)
    async with entitlement_database() as session:
        async with session.begin():
            account = await session.scalar(
                select(HHAccount).where(HHAccount.user_id == user_id).with_for_update()
            )
            identity_hash = account.hh_identity_hash
            account.state = HHAccountState.REAUTH_REQUIRED
            account.state = HHAccountState.CONNECTED
            account.hh_identity_hash = identity_hash

    assert await service.remaining_trial_cards(user_id) == 2


@pytest.mark.asyncio
async def test_same_hh_identity_on_another_telegram_cannot_reset_trial(
    entitlement_database,
):
    first_user_id, first_vacancies = await _seed_prepared_vacancies(
        entitlement_database, 1
    )
    second_user_id, second_vacancies = await _seed_prepared_vacancies(
        entitlement_database, 1
    )
    service = EntitlementService(entitlement_database, trial_card_limit=3)

    await service.reserve_trial_card(first_user_id, first_vacancies[0].id)
    await service.record_card_delivery(first_user_id, first_vacancies[0].id, 601)
    async with entitlement_database() as session:
        async with session.begin():
            first = await session.scalar(
                select(HHAccount).where(HHAccount.user_id == first_user_id)
            )
            second = await session.scalar(
                select(HHAccount).where(HHAccount.user_id == second_user_id)
            )
            second.hh_identity_hash = first.hh_identity_hash

    assert await service.remaining_trial_cards(second_user_id) == 0
    with pytest.raises(CardLimitReached):
        await service.reserve_trial_card(
            second_user_id, second_vacancies[0].id
        )


@pytest.mark.asyncio
async def test_unknown_identity_key_version_fails_closed_only_for_affected_user(
    entitlement_database,
):
    unknown_user_id, _ = await _seed_prepared_vacancies(
        entitlement_database, 1
    )
    configured_user_id, _ = await _seed_prepared_vacancies(
        entitlement_database, 1
    )
    async with entitlement_database() as session:
        async with session.begin():
            unknown_account = await session.scalar(
                select(HHAccount)
                .where(HHAccount.user_id == unknown_user_id)
                .with_for_update()
            )
            unknown_account.hh_identity_version = "v2"

    service = EntitlementService(entitlement_database, trial_card_limit=3)
    assert await service.remaining_trial_cards(unknown_user_id) == 0
    assert await service.remaining_trial_cards(configured_user_id) == 3
