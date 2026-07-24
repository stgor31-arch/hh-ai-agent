import json
import os
import uuid
from datetime import datetime

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.security as security
from app.enums import VacancyState
from app.models import Base, Resume, User, Vacancy
from app.services.resumes import (
    CandidateClaim,
    CandidateSummary,
    ConfirmedCandidateSummary,
    EvidenceFragment,
    ResumeService,
)
from app.workers.ai_jobs import (
    AIJobService,
    AIModelInvalid,
    AIModelTimeout,
    CrossTenantAIJob,
    RelevanceResult,
    UngroundedLetter,
)


class StubModel:
    def __init__(self, responses):
        self.responses = list(responses)
        self.prompts = []

    async def generate(self, prompt):
        self.prompts.append(prompt)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def _summary(metric=True):
    fragments = [
        EvidenceFragment(
            evidence_id="ev-role",
            text="Руководитель по работе с ключевыми клиентами.",
            source="hh",
            page=None,
        )
    ]
    achievements = []
    if metric:
        fragments.append(
            EvidenceFragment(
                evidence_id="ev-growth",
                text="Увеличил продажи на 40% в 2023-2024 годах.",
                source="pdf",
                page=2,
            )
        )
        achievements.append(
            CandidateClaim(
                "Увеличил продажи на 40% в 2023-2024 годах.",
                ("ev-growth",),
            )
        )
    return CandidateSummary(
        roles=(
            CandidateClaim(
                "Руководитель по работе с ключевыми клиентами.",
                ("ev-role",),
            ),
        ),
        employers=(),
        skills=(),
        achievements=tuple(achievements),
        languages=(),
        preferences=(),
        evidence_fragments=tuple(fragments),
    )


def _confirmed(user_id, resume_id, summary=None):
    return ConfirmedCandidateSummary(
        user_id=user_id,
        resume_id=resume_id,
        version=1,
        confirmed_at=datetime(2026, 7, 24),
        summary=summary or _summary(),
    )


async def _persist_confirmed(factory, user_id, resume_id, summary=None):
    service = ResumeService(factory)
    proposal_id = await service.store_proposal(
        user_id, resume_id, summary or _summary()
    )
    return await service.confirm_summary(user_id, resume_id, proposal_id)


def _test_database_url():
    value = os.environ.get("TEST_DATABASE_URL")
    if not value:
        pytest.skip("TEST_DATABASE_URL is required for AI PostgreSQL tests")
    return value


@pytest_asyncio.fixture
async def ai_database(monkeypatch):
    schema = "task7_ai_%s" % uuid.uuid4().hex
    bootstrap = create_async_engine(_test_database_url())
    async with bootstrap.begin() as connection:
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
    monkeypatch.setattr(security, "_load_keys", lambda: ("v1", {"v1": b"a" * 32}))
    try:
        yield factory
    finally:
        await engine.dispose()
        async with bootstrap.begin() as connection:
            await connection.execute(text('DROP SCHEMA "%s" CASCADE' % schema))
        await bootstrap.dispose()


@pytest_asyncio.fixture
async def vacancy_record(ai_database):
    factory = ai_database
    owner_id, other_id = uuid.uuid4(), uuid.uuid4()
    async with factory() as session:
        async with session.begin():
            session.add_all(
                [
                    User(id=owner_id, telegram_id=8101),
                    User(id=other_id, telegram_id=8102),
                ]
            )
        async with session.begin():
            resume = Resume(
                user_id=owner_id, hh_resume_id="synthetic", title="Synthetic"
            )
            session.add(resume)
        resume_id = resume.id
        async with session.begin():
            vacancy = Vacancy(
                user_id=owner_id,
                hh_vacancy_id="vacancy-synthetic",
                resume_id=resume_id,
                title="Руководитель отдела продаж",
                employer_name="ООО Пример",
                state=VacancyState.FOUND,
            )
            session.add(vacancy)
        vacancy_id = vacancy.id
    return factory, owner_id, other_id, resume_id, vacancy_id


@pytest.mark.asyncio
async def test_letter_rejects_fact_not_in_confirmed_summary_and_fails_job(
    vacancy_record,
):
    factory, owner_id, _, resume_id, vacancy_id = vacancy_record
    model = StubModel(
        [
            json.dumps(
                {
                    "claims": [
                        {
                            "text": "Увеличил продажи на 40%.",
                            "evidence_ids": ["ev-growth"],
                        }
                    ]
                },
                ensure_ascii=False,
            )
        ]
    )
    service = AIJobService(factory, model)
    summary_without_metric = await _persist_confirmed(
        factory,
        owner_id,
        resume_id,
        summary=_summary(metric=False),
    )

    with pytest.raises(UngroundedLetter):
        await service.generate_letter(summary_without_metric, vacancy_id)

    async with factory() as session:
        vacancy = await session.scalar(
            select(Vacancy).where(
                Vacancy.id == vacancy_id, Vacancy.user_id == owner_id
            )
        )
    assert vacancy.state == VacancyState.FAILED
    assert vacancy.failure_code == "ai_ungrounded"
    assert vacancy.terminal_failure_at is not None
    assert vacancy.letter_text_encrypted is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "error_type", "failure_code"),
    [
        ("not-json", AIModelInvalid, "ai_invalid"),
        (
            '{"claims":[],"extra":"not allowed"}',
            AIModelInvalid,
            "ai_invalid",
        ),
        (AIModelTimeout("timeout"), AIModelTimeout, "ai_timeout"),
    ],
)
async def test_model_failures_are_durable_and_never_create_fallback(
    vacancy_record, response, error_type, failure_code
):
    factory, owner_id, _, resume_id, vacancy_id = vacancy_record
    service = AIJobService(factory, StubModel([response]))
    confirmed = await _persist_confirmed(factory, owner_id, resume_id)

    with pytest.raises(error_type):
        await service.generate_letter(
            confirmed,
            vacancy_id,
        )

    async with factory() as session:
        vacancy = await session.scalar(
            select(Vacancy).where(Vacancy.id == vacancy_id)
        )
    assert vacancy.state == VacancyState.FAILED
    assert vacancy.failure_code == failure_code
    assert vacancy.letter_text_encrypted is None


@pytest.mark.asyncio
async def test_generate_letter_requires_matching_internal_tenant(
    vacancy_record,
):
    factory, _, other_id, resume_id, vacancy_id = vacancy_record
    service = AIJobService(factory, StubModel([]))

    with pytest.raises(CrossTenantAIJob):
        await service.generate_letter(
            _confirmed(other_id, resume_id),
            vacancy_id,
        )


@pytest.mark.asyncio
async def test_grounded_letter_uses_only_exact_confirmed_russian_claims(
    vacancy_record,
):
    factory, owner_id, _, resume_id, vacancy_id = vacancy_record
    exact_claim = "Увеличил продажи на 40% в 2023-2024 годах."
    service = AIJobService(
        factory,
        StubModel(
            [
                json.dumps(
                    {
                        "claims": [
                            {
                                "text": exact_claim,
                                "evidence_ids": ["ev-growth"],
                            }
                        ]
                    },
                    ensure_ascii=False,
                )
            ]
        ),
    )
    confirmed = await _persist_confirmed(factory, owner_id, resume_id)

    letter = await service.generate_letter(
        confirmed,
        vacancy_id,
    )

    assert exact_claim in letter
    assert "ООО Пример" in letter
    assert "Станислав Городилов" not in letter
    async with factory() as session:
        vacancy = await session.scalar(
            select(Vacancy).where(Vacancy.id == vacancy_id)
        )
    assert vacancy.state == VacancyState.PREPARED
    assert exact_claim not in vacancy.letter_text_encrypted
    decrypted = security.decrypt_bytes(
        owner_id,
        vacancy.letter_text_encrypted,
        purpose="vacancy-letter-v1",
    ).decode("utf-8")
    assert decrypted == letter


@pytest.mark.asyncio
async def test_raw_or_other_users_summary_cannot_drive_letter(
    vacancy_record,
):
    factory, owner_id, _, _, vacancy_id = vacancy_record
    service = AIJobService(factory, StubModel([]))

    with pytest.raises(TypeError, match="confirmed"):
        await service.generate_letter(_summary(), vacancy_id)

    with pytest.raises(ValueError, match="internal UUID"):
        await service.generate_letter(
            _confirmed(8101, uuid.uuid4()),
            vacancy_id,
        )


@pytest.mark.asyncio
async def test_matching_requires_durable_confirmed_summary_and_exact_evidence(
    vacancy_record,
):
    factory, owner_id, _, resume_id, vacancy_id = vacancy_record
    exact_claim = "Руководитель по работе с ключевыми клиентами."
    model = StubModel(
        [
            json.dumps(
                {
                    "suitable": True,
                    "claims": [
                        {
                            "text": exact_claim,
                            "evidence_ids": ["ev-role"],
                        }
                    ],
                },
                ensure_ascii=False,
            )
        ]
    )
    service = AIJobService(factory, model)
    confirmed = await _persist_confirmed(factory, owner_id, resume_id)

    with pytest.raises(TypeError, match="confirmed"):
        await service.evaluate_relevance(_summary(), vacancy_id)

    result = await service.evaluate_relevance(confirmed, vacancy_id)

    assert result == RelevanceResult(
        suitable=True,
        evidence_claims=(exact_claim,),
    )
    async with factory() as session:
        vacancy = await session.scalar(
            select(Vacancy).where(Vacancy.id == vacancy_id)
        )
    assert exact_claim not in vacancy.evaluation_encrypted
    decrypted = json.loads(
        security.decrypt_bytes(
            owner_id,
            vacancy.evaluation_encrypted,
            purpose="vacancy-evaluation-v1",
        )
    )
    assert decrypted == {
        "evidence_claims": [exact_claim],
        "suitable": True,
        "summary_version": 1,
    }


@pytest.mark.asyncio
async def test_proposal_strict_schema_evidence_and_no_cross_user_cache(
    ai_database,
):
    factory = ai_database
    first_id, second_id = uuid.uuid4(), uuid.uuid4()
    artifact_texts = {
        first_id: "[page:1]\nSynthetic A Руководитель продаж",
        second_id: "[page:1]\nSynthetic B Руководитель продаж",
    }
    resume_ids = {}
    resume_service = ResumeService(factory)
    async with factory() as session:
        async with session.begin():
            session.add_all(
                [
                    User(id=first_id, telegram_id=8201),
                    User(id=second_id, telegram_id=8202),
                ]
            )
        async with session.begin():
            for user_id in (first_id, second_id):
                resume = Resume(
                    user_id=user_id,
                    hh_resume_id="resume-%s" % user_id,
                    title="Synthetic",
                    encrypted_artifact=security.encrypt_bytes(
                        user_id,
                        json.dumps(
                            {
                                "sha256": "0" * 64,
                                "source": "pdf",
                                "text": artifact_texts[user_id],
                            }
                        ).encode("utf-8"),
                        purpose="resume-artifact-v1",
                    ),
                )
                session.add(resume)
                await session.flush()
                resume_ids[user_id] = resume.id
    payload = {
        "roles": [
            {
                "text": "Руководитель продаж",
                "evidence_ids": ["ev-1"],
            }
        ],
        "employers": [],
        "skills": [],
        "achievements": [],
        "languages": [],
        "preferences": [],
        "evidence_fragments": [
            {
                "evidence_id": "ev-1",
                "text": "Руководитель продаж",
                "source": "pdf",
                "page": 1,
            }
        ],
    }
    model = StubModel(
        [
            json.dumps(payload, ensure_ascii=False),
            json.dumps(payload, ensure_ascii=False),
        ]
    )
    service = AIJobService(factory, model, resume_service=resume_service)

    first = await service.propose_summary(first_id, resume_ids[first_id])
    second = await service.propose_summary(second_id, resume_ids[second_id])

    assert first.roles[0].evidence_ids == ("ev-1",)
    assert second.roles[0].evidence_ids == ("ev-1",)
    assert len(model.prompts) == 2
    assert "Synthetic A" in model.prompts[0]
    assert "Synthetic B" not in model.prompts[0]
    assert "Synthetic B" in model.prompts[1]
    assert "Synthetic A" not in model.prompts[1]


@pytest.mark.asyncio
async def test_proposal_rejects_unknown_evidence_and_records_failure(
    ai_database,
):
    factory = ai_database
    owner_id = uuid.uuid4()
    resume_service = ResumeService(factory)
    async with factory() as session:
        async with session.begin():
            session.add(User(id=owner_id, telegram_id=8301))
        async with session.begin():
            resume = Resume(
                user_id=owner_id,
                hh_resume_id="resume-invalid",
                title="Synthetic",
                encrypted_artifact=security.encrypt_bytes(
                    owner_id,
                    json.dumps(
                        {
                            "sha256": "0" * 64,
                            "source": "hh",
                            "text": "[page:1]\nSynthetic",
                        }
                    ).encode("utf-8"),
                    purpose="resume-artifact-v1",
                ),
            )
            session.add(resume)
        resume_id = resume.id
    payload = {
        "roles": [{"text": "Руководитель", "evidence_ids": ["missing"]}],
        "employers": [],
        "skills": [],
        "achievements": [],
        "languages": [],
        "preferences": [],
        "evidence_fragments": [
            {
                "evidence_id": "ev-1",
                "text": "Synthetic",
                "source": "hh",
                "page": None,
            }
        ],
    }
    service = AIJobService(
        factory,
        StubModel([json.dumps(payload, ensure_ascii=False)]),
        resume_service=resume_service,
    )

    with pytest.raises(AIModelInvalid):
        await service.propose_summary(owner_id, resume_id)

    artifact = await resume_service.load_artifact(owner_id, resume_id)
    assert artifact["proposal_job"]["state"] == "failed"
    assert artifact["proposal_job"]["failure_code"] == "ai_invalid"
    assert "Руководитель" not in json.dumps(artifact)
