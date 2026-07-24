import hashlib
import json
import os
import socket
import uuid
from datetime import datetime

import pytest
import pytest_asyncio
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.security as security
from app.enums import ResumeProposalState, VacancyState
from app.models import Base, Resume, ResumeSummaryProposal, User, Vacancy
from app.services.resumes import (
    CandidateClaim,
    CandidateSummary,
    ConfirmedCandidateSummary,
    EvidenceFragment,
    ResumeService,
)
from app.workers.ai_jobs import (
    AIJobClaimLost,
    AIJobService,
    AIModelInvalid,
    AIModelTimeout,
    AIModelUnavailable,
    CrossTenantAIJob,
    OllamaAdapter,
    RelevanceResult,
    UngroundedLetter,
    _validate_summary_against_source,
    TelegramHTMLLetter,
    render_letter_for_telegram_html,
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


class CallbackModel:
    def __init__(self, callback, response):
        self.callback = callback
        self.response = response
        self.calls = 0

    async def generate(self, prompt):
        self.calls += 1
        await self.callback()
        return self.response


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
        id=uuid.uuid4(),
        user_id=user_id,
        resume_id=resume_id,
        version=1,
        confirmed_at=datetime(2026, 7, 24),
        summary=summary or _summary(),
    )


async def _persist_confirmed(factory, user_id, resume_id, summary=None):
    service = ResumeService(factory)
    await service.store_hh_text(user_id, resume_id, "Synthetic fixture source")
    claim = await service.begin_proposal(
        user_id,
        resume_id,
        idempotency_key="fixture-proposal:%s" % uuid.uuid4(),
        model_provider="fixture",
        model_name="fixture",
    )
    proposal_id = await service.complete_proposal(
        user_id, resume_id, claim, summary or _summary()
    )
    confirmed = await service.confirm_summary(user_id, resume_id, proposal_id)
    async with factory() as session:
        async with session.begin():
            await session.execute(
                update(Vacancy)
                .where(
                    Vacancy.user_id == user_id,
                    Vacancy.resume_id == resume_id,
                    Vacancy.confirmed_summary_version_id.is_(None),
                )
                .values(confirmed_summary_version_id=confirmed.id)
            )
    return confirmed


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
                artifact = {
                    "format": 1,
                    "hh": None,
                    "pdf": {
                        "sha256": hashlib.sha256(
                            artifact_texts[user_id].encode()
                        ).hexdigest(),
                        "pages": [
                            {
                                "page": 1,
                                "text": artifact_texts[user_id].split("\n", 1)[1],
                            }
                        ],
                    },
                }
                artifact_bytes = json.dumps(
                    artifact,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode()
                resume = Resume(
                    user_id=user_id,
                    hh_resume_id="resume-%s" % user_id,
                    title="Synthetic",
                    encrypted_artifact=security.encrypt_bytes(
                        user_id,
                        artifact_bytes,
                        purpose="resume-artifact-v1",
                    ),
                    artifact_digest=hashlib.sha256(artifact_bytes).hexdigest(),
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

    first = await service.propose_summary(
        first_id, resume_ids[first_id], idempotency_key="first-request"
    )
    second = await service.propose_summary(
        second_id, resume_ids[second_id], idempotency_key="second-request"
    )
    repeated = await service.propose_summary(
        first_id, resume_ids[first_id], idempotency_key="first-request"
    )

    assert first.roles[0].evidence_ids == ("ev-1",)
    assert second.roles[0].evidence_ids == ("ev-1",)
    assert repeated == first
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
            artifact = {
                "format": 1,
                "hh": {
                    "sha256": hashlib.sha256(b"Synthetic").hexdigest(),
                    "text": "Synthetic",
                },
                "pdf": None,
            }
            artifact_bytes = json.dumps(
                artifact, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode()
            resume = Resume(
                user_id=owner_id,
                hh_resume_id="resume-invalid",
                title="Synthetic",
                encrypted_artifact=security.encrypt_bytes(
                    owner_id,
                    artifact_bytes,
                    purpose="resume-artifact-v1",
                ),
                artifact_digest=hashlib.sha256(artifact_bytes).hexdigest(),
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

    async with factory() as session:
        proposal = await session.scalar(
            select(ResumeSummaryProposal).where(
                ResumeSummaryProposal.resume_id == resume_id
            )
        )
    assert proposal.state == ResumeProposalState.FAILED
    assert proposal.failure_code == "ai_invalid"
    artifact = await resume_service.load_artifact(owner_id, resume_id)
    assert "Руководитель" not in json.dumps(artifact)


def test_evidence_provenance_cannot_be_forged_with_page_marker_text():
    artifact = {
        "format": 1,
        "hh": {
            "sha256": "0" * 64,
            "text": (
                "Руководитель по работе с ключевыми клиентами. "
                "[page:2] Увеличил продажи на 40% в 2023-2024 годах."
            ),
        },
        "pdf": None,
    }

    with pytest.raises(AIModelInvalid, match="PDF"):
        _validate_summary_against_source(_summary(), artifact)

    artifact["pdf"] = {
        "sha256": "1" * 64,
        "pages": [
            {"page": 1, "text": "Увеличил продажи на 40% в 2023-2024 годах."},
            {"page": 2, "text": "Другой текст"},
        ],
    }
    with pytest.raises(AIModelInvalid, match="declared PDF page"):
        _validate_summary_against_source(_summary(), artifact)


def test_telegram_html_contract_escapes_vacancy_and_employer_text():
    rendered = render_letter_for_telegram_html(
        'Вакансия <b>CEO</b> в "A&B" > команда'
    )

    assert isinstance(rendered, TelegramHTMLLetter)
    assert rendered.html == (
        "Вакансия &lt;b&gt;CEO&lt;/b&gt; в &quot;A&amp;B&quot; "
        "&gt; команда"
    )
    assert "<b>" not in rendered.html


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/api/generate",
        "http://user:password@localhost/api/generate",
        "http://localhost/other",
        "http://localhost/api/generate?next=http://evil.test",
        "ftp://localhost/api/generate",
        "http://169.254.169.254/api/generate",
        "http://0.0.0.0/api/generate",
        "http://10.10.0.8/api/generate",
    ],
)
def test_ollama_endpoint_rejects_ssrf_shapes(url):
    with pytest.raises(ValueError):
        OllamaAdapter(url=url, model="safe-model")


def test_ollama_forbidden_addresses_ignore_exact_or_cidr_allowlist():
    with pytest.raises(ValueError, match="forbidden"):
        OllamaAdapter(
            url="http://169.254.169.254/api/generate",
            model="safe-model",
            allowed_hosts={"169.254.169.254"},
            allowed_cidrs={"169.254.0.0/16"},
        )
    with pytest.raises(ValueError, match="forbidden"):
        OllamaAdapter(
            url="http://0.0.0.0/api/generate",
            model="safe-model",
            allowed_hosts={"0.0.0.0"},
            allowed_cidrs={"0.0.0.0/32"},
        )
    assert OllamaAdapter(
        url="http://10.10.0.8/api/generate",
        model="safe-model",
        allowed_hosts={"10.10.0.8"},
    )
    assert OllamaAdapter(
        url="http://10.20.0.8/api/generate",
        model="safe-model",
        allowed_cidrs={"10.20.0.0/24"},
    )


@pytest.mark.asyncio
async def test_ollama_dns_rebinding_to_public_address_fails_before_request(
    monkeypatch,
):
    def public_dns(*_args, **_kwargs):
        return [
            (
                socket.AF_INET,
                socket.SOCK_STREAM,
                6,
                "",
                ("8.8.8.8", 11434),
            )
        ]

    monkeypatch.setattr(socket, "getaddrinfo", public_dns)
    adapter = OllamaAdapter(
        url="http://localhost:11434/api/generate",
        model="safe-model",
    )

    with pytest.raises(AIModelUnavailable, match="DNS target"):
        await adapter.generate("bounded prompt")


@pytest.mark.asyncio
async def test_ollama_explicit_private_cidr_is_pinned_and_permitted(monkeypatch):
    def private_dns(*_args, **_kwargs):
        return [
            (
                socket.AF_INET,
                socket.SOCK_STREAM,
                6,
                "",
                ("10.20.30.40", 11434),
            )
        ]

    monkeypatch.setattr(socket, "getaddrinfo", private_dns)
    adapter = OllamaAdapter(
        url="http://ollama.internal:11434/api/generate",
        model="safe-model",
        allowed_hosts={"ollama.internal"},
        allowed_cidrs={"10.20.30.0/24"},
    )

    connector = await adapter._pinned_connector()
    await connector.close()


@pytest.mark.asyncio
async def test_ollama_allowlisted_hostname_rejects_metadata_resolution(monkeypatch):
    def metadata_dns(*_args, **_kwargs):
        return [
            (
                socket.AF_INET,
                socket.SOCK_STREAM,
                6,
                "",
                ("169.254.169.254", 11434),
            )
        ]

    monkeypatch.setattr(socket, "getaddrinfo", metadata_dns)
    adapter = OllamaAdapter(
        url="http://ollama.internal:11434/api/generate",
        model="safe-model",
        allowed_hosts={"ollama.internal"},
        allowed_cidrs={"169.254.0.0/16"},
    )
    with pytest.raises(AIModelUnavailable, match="forbidden"):
        await adapter.generate("bounded prompt")


@pytest.mark.asyncio
async def test_ollama_redirect_is_disabled_and_not_followed(monkeypatch):
    captured = {}

    class RedirectResponse:
        status = 302

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def post(self, _url, **kwargs):
            captured.update(kwargs)
            return RedirectResponse()

    def session_factory(**kwargs):
        captured["session"] = kwargs
        return FakeSession()

    adapter = OllamaAdapter(
        url="http://127.0.0.1:11434/api/generate",
        model="safe-model",
        session_factory=session_factory,
    )

    async def connector():
        return object()

    monkeypatch.setattr(adapter, "_pinned_connector", connector)
    with pytest.raises(AIModelUnavailable, match="redirects"):
        await adapter.generate("bounded prompt")
    assert captured["allow_redirects"] is False


@pytest.mark.asyncio
async def test_delayed_vacancy_worker_cannot_overwrite_newer_claim(vacancy_record):
    factory, owner_id, _, resume_id, vacancy_id = vacancy_record
    confirmed = await _persist_confirmed(factory, owner_id, resume_id)

    async def supersede_claim():
        async with factory() as session:
            async with session.begin():
                vacancy = await session.scalar(
                    select(Vacancy)
                    .where(Vacancy.id == vacancy_id)
                    .with_for_update()
                )
                vacancy.ai_claim_id = uuid.uuid4()

    exact_claim = "Руководитель по работе с ключевыми клиентами."
    response = json.dumps(
        {
            "suitable": True,
            "claims": [{"text": exact_claim, "evidence_ids": ["ev-role"]}],
        },
        ensure_ascii=False,
    )
    model = CallbackModel(supersede_claim, response)

    with pytest.raises(AIJobClaimLost):
        await AIJobService(factory, model).evaluate_relevance(
            confirmed, vacancy_id
        )

    async with factory() as session:
        vacancy = await session.scalar(select(Vacancy).where(Vacancy.id == vacancy_id))
    assert vacancy.evaluation_encrypted is None
    assert vacancy.state == VacancyState.FOUND
    assert model.calls == 1


@pytest.mark.asyncio
async def test_expired_vacancy_claim_cannot_complete_or_fail_before_replacement(
    vacancy_record,
):
    factory, owner_id, _, resume_id, vacancy_id = vacancy_record
    confirmed = await _persist_confirmed(factory, owner_id, resume_id)
    service = AIJobService(factory, StubModel([]))
    claim = await service._claim_vacancy(
        owner_id, vacancy_id, "relevance", confirmed
    )
    async with factory() as session:
        async with session.begin():
            await session.execute(
                update(Vacancy)
                .where(Vacancy.id == vacancy_id)
                .values(
                    ai_claim_expires_at=text(
                        "clock_timestamp() - INTERVAL '1 second'"
                    )
                )
            )

    with pytest.raises(AIJobClaimLost):
        await service._complete_vacancy(
            owner_id,
            claim,
            state=VacancyState.FOUND,
            evaluation="must-not-persist",
        )
    with pytest.raises(AIJobClaimLost):
        await service._fail_vacancy(owner_id, claim, "ai_timeout")

    async with factory() as session:
        vacancy = await session.scalar(select(Vacancy).where(Vacancy.id == vacancy_id))
    assert vacancy.state == VacancyState.FOUND
    assert vacancy.evaluation_encrypted is None
    assert vacancy.failure_code is None


@pytest.mark.asyncio
async def test_failed_letter_keeps_preexisting_evaluation(vacancy_record):
    factory, owner_id, _, resume_id, vacancy_id = vacancy_record
    confirmed = await _persist_confirmed(factory, owner_id, resume_id)
    async with factory() as session:
        async with session.begin():
            vacancy = await session.scalar(select(Vacancy).where(Vacancy.id == vacancy_id))
            vacancy.evaluation_encrypted = "preexisting-ciphertext"

    with pytest.raises(AIModelInvalid):
        await AIJobService(factory, StubModel(["not-json"])).generate_letter(
            confirmed, vacancy_id
        )

    async with factory() as session:
        vacancy = await session.scalar(select(Vacancy).where(Vacancy.id == vacancy_id))
    assert vacancy.state == VacancyState.FAILED
    assert vacancy.evaluation_encrypted == "preexisting-ciphertext"


@pytest.mark.asyncio
async def test_source_refresh_during_model_call_prevents_proposal_commit(ai_database):
    factory = ai_database
    owner_id = uuid.uuid4()
    async with factory() as session:
        async with session.begin():
            session.add(User(id=owner_id, telegram_id=8401))
        async with session.begin():
            resume = Resume(
                user_id=owner_id,
                hh_resume_id="source-race",
                title="Source race",
            )
            session.add(resume)
        resume_id = resume.id
    resumes = ResumeService(factory)
    await resumes.store_hh_text(owner_id, resume_id, "Руководитель продаж")

    async def refresh_source():
        await resumes.store_hh_text(owner_id, resume_id, "Полностью новый источник")

    payload = {
        "roles": [
            {"text": "Руководитель продаж", "evidence_ids": ["ev-role"]}
        ],
        "employers": [],
        "skills": [],
        "achievements": [],
        "languages": [],
        "preferences": [],
        "evidence_fragments": [
            {
                "evidence_id": "ev-role",
                "text": "Руководитель продаж",
                "source": "hh",
                "page": None,
            }
        ],
    }
    model = CallbackModel(
        refresh_source, json.dumps(payload, ensure_ascii=False)
    )

    with pytest.raises(AIJobClaimLost):
        await AIJobService(factory, model, resume_service=resumes).propose_summary(
            owner_id, resume_id, idempotency_key="source-race"
        )

    async with factory() as session:
        proposal = await session.scalar(
            select(ResumeSummaryProposal).where(
                ResumeSummaryProposal.resume_id == resume_id
            )
        )
    assert proposal.state == ResumeProposalState.PENDING
    assert proposal.summary_encrypted is None
    OllamaAdapter,
