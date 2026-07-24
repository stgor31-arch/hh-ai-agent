import hashlib
import io
import json
import os
import uuid
import zlib
from dataclasses import fields
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from pypdf import PdfWriter
from pypdf.generic import DictionaryObject, NameObject, StreamObject
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.security as security
import app.services.pdf_worker as pdf_worker_module
import app.services.resumes as resumes_module
from app.enums import HHAccountState
from app.models import Base, HHAccount, PDFDecodeLease, Resume, User
from app.services.hh_sessions import HHSessions, HHSessionStateInvalid
from app.services.resumes import (
    CandidateClaim,
    CandidateSummary,
    EvidenceFragment,
    PDFInvalid,
    PDFDecodeBusy,
    PDFTooLarge,
    ProposalAlreadyClaimed,
    ProposalClaimLost,
    ResumeNotOwned,
    ResumeService,
    SummaryNotConfirmed,
    parse_pdf,
)


def _synthetic_pdf(text_value="Sales Director 2020-2024 40%"):
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {
            NameObject("/Font"): DictionaryObject(
                {NameObject("/F1"): writer._add_object(font)}
            )
        }
    )
    stream = StreamObject()
    escaped = text_value.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream.set_data(
        ("BT /F1 12 Tf 72 720 Td (%s) Tj ET" % escaped).encode("ascii")
    )
    page[NameObject("/Contents")] = writer._add_object(stream)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def _many_page_pdf(count):
    writer = PdfWriter()
    for _ in range(count):
        writer.add_blank_page(width=612, height=792)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def _encrypted_pdf():
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    writer.encrypt("synthetic-password")
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def _flate_bomb_pdf(line_ending=b"\n"):
    inflated = b"A" * (2 * 1024 * 1024)
    compressed = zlib.compress(inflated, 9)
    return (
        b"%PDF-1.4\n"
        b"1 0 obj<</Length "
        + str(len(compressed)).encode("ascii")
        + b"/Filter/FlateDecode>>stream"
        + line_ending
        + compressed
        + line_ending
        + b"endstream\nendobj\n%%EOF"
    )


def _writer_flate_expansion_pdf(*, indirect_filter=False, abbreviated=False):
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    compressor = zlib.compressobj(level=9)
    chunks = []
    for _ in range(512):
        chunks.append(compressor.compress(b"q " * 32_768))
    chunks.append(compressor.flush())
    stream = StreamObject()
    stream._data = b"".join(chunks)
    filter_name = NameObject("/Fl" if abbreviated else "/FlateDecode")
    stream[NameObject("/Filter")] = (
        writer._add_object(filter_name) if indirect_filter else filter_name
    )
    page[NameObject("/Contents")] = writer._add_object(stream)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def _summary():
    evidence = (
        EvidenceFragment(
            evidence_id="ev-role",
            text="Руководитель продаж",
            source="hh",
            page=None,
        ),
        EvidenceFragment(
            evidence_id="ev-skill",
            text="Переговоры с ключевыми клиентами",
            source="hh",
            page=None,
        ),
        EvidenceFragment(
            evidence_id="ev-1",
            text="Увеличил продажи на 40% в 2023-2024 годах.",
            source="pdf",
            page=2,
        ),
    )
    return CandidateSummary(
        roles=(CandidateClaim("Руководитель продаж", ("ev-role",)),),
        employers=(),
        skills=(
            CandidateClaim(
                "Переговоры с ключевыми клиентами",
                ("ev-skill",),
            ),
        ),
        achievements=(
            CandidateClaim("Увеличил продажи на 40% в 2023-2024 годах.", ("ev-1",)),
        ),
        languages=(),
        preferences=(),
        evidence_fragments=evidence,
    )


async def _complete_claimed_proposal(service, user_id, resume_id, summary):
    claim = await service.begin_proposal(
        user_id,
        resume_id,
        idempotency_key="fixture:%s" % uuid.uuid4(),
        model_provider="fixture",
        model_name="fixture",
    )
    return await service.complete_proposal(
        user_id, resume_id, claim, summary
    )


def _test_database_url():
    value = os.environ.get("TEST_DATABASE_URL")
    if not value:
        pytest.skip("TEST_DATABASE_URL is required for resume PostgreSQL tests")
    return value


@pytest_asyncio.fixture
async def resume_database(monkeypatch):
    schema = "task7_resume_%s" % uuid.uuid4().hex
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
    key = b"k" * 32
    monkeypatch.setattr(security, "_load_keys", lambda: ("v1", {"v1": key}))
    try:
        yield factory
    finally:
        await engine.dispose()
        async with bootstrap.begin() as connection:
            await connection.execute(text('DROP SCHEMA "%s" CASCADE' % schema))
        await bootstrap.dispose()


class RecordingHHAdapter:
    def __init__(self):
        self.states = []
        self.fetches = []

    async def list_resumes(self, storage_state):
        self.states.append(storage_state)
        return [
            {
                "id": "hh-synthetic-1",
                "title": "Synthetic resume",
                "url": "https://hh.ru/resume/hh-synthetic-1",
            }
        ]

    async def get_resume_text(self, storage_state, hh_resume_id):
        self.fetches.append((storage_state, hh_resume_id))
        return "Руководитель продаж 2020-2024, рост 40%"


@pytest.mark.asyncio
async def test_hh_resume_listing_uses_only_owners_valid_encrypted_session(
    resume_database,
):
    factory = resume_database
    owner_id, other_id = uuid.uuid4(), uuid.uuid4()
    owner_state = {
        "cookies": [
            {
                "name": "hhtoken",
                "value": "owner-cookie",
                "domain": ".hh.ru",
                "path": "/",
                "expires": 2_000_000_000,
                "httpOnly": True,
                "secure": True,
                "sameSite": "Lax",
            }
        ],
        "origins": [],
    }
    serialized = json.dumps(
        owner_state, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    envelope = security.encrypt_bytes(
        owner_id, serialized, purpose="hh-storage-state-v1"
    )
    async with factory() as session:
        async with session.begin():
            session.add_all(
                [
                    User(id=owner_id, telegram_id=7001),
                    User(id=other_id, telegram_id=7002),
                ]
            )
        async with session.begin():
            session.add(
                HHAccount(
                    user_id=owner_id,
                    state=HHAccountState.CONNECTED,
                    encrypted_session=envelope,
                    session_expires_at=datetime.now(timezone.utc)
                    + timedelta(hours=1),
                    auth_generation=1,
                    session_generation=1,
                    session_ciphertext_hash=security.hash_token(envelope),
                )
            )
    adapter = RecordingHHAdapter()
    service = ResumeService(
        factory,
        hh_sessions=HHSessions(factory, public_base_url="https://app.example"),
        hh_adapter=adapter,
    )

    resumes = await service.list_hh_resumes(owner_id)

    assert [item.hh_resume_id for item in resumes] == ["hh-synthetic-1"]
    assert adapter.states == [owner_state]
    async with factory() as session:
        stored = await session.scalar(
            select(Resume).where(
                Resume.user_id == owner_id,
                Resume.hh_resume_id == "hh-synthetic-1",
            )
        )
        leaked = await session.scalar(
            select(Resume).where(Resume.user_id == other_id)
        )
    assert stored is not None
    assert leaked is None

    await service.import_hh_resume(owner_id, stored.id)

    artifact = await service.load_artifact(owner_id, stored.id)
    assert artifact["pdf"] is None
    assert "рост 40%" in artifact["hh"]["text"]
    assert adapter.fetches == [(owner_state, "hh-synthetic-1")]


@pytest.mark.asyncio
async def test_hh_adapter_is_not_called_without_a_valid_owner_session(
    resume_database,
):
    factory = resume_database
    owner_id = uuid.uuid4()
    async with factory() as session:
        async with session.begin():
            session.add(User(id=owner_id, telegram_id=7010))
    adapter = RecordingHHAdapter()
    service = ResumeService(
        factory,
        hh_sessions=HHSessions(factory, public_base_url="https://app.example"),
        hh_adapter=adapter,
    )

    with pytest.raises(HHSessionStateInvalid):
        await service.list_hh_resumes(owner_id)

    assert adapter.states == []


@pytest.mark.asyncio
async def test_user_cannot_select_another_users_resume(resume_database):
    factory = resume_database
    owner_id, other_id = uuid.uuid4(), uuid.uuid4()
    async with factory() as session:
        async with session.begin():
            session.add_all(
                [
                    User(id=owner_id, telegram_id=7101),
                    User(id=other_id, telegram_id=7102),
                ]
            )
        async with session.begin():
            session.add(
                Resume(
                    user_id=other_id,
                    hh_resume_id="other-resume",
                    title="Other resume",
                )
            )
        other_resume_id = (
            await session.scalar(
                select(Resume.id).where(Resume.user_id == other_id)
            )
        )
    service = ResumeService(factory)

    with pytest.raises(ResumeNotOwned):
        await service.select_resume(owner_id, other_resume_id)

    with pytest.raises(ValueError, match="internal UUID"):
        await service.select_resume(7101, other_resume_id)


def test_candidate_summary_has_exact_required_fields():
    assert [field.name for field in fields(CandidateSummary)] == [
        "roles",
        "employers",
        "skills",
        "achievements",
        "languages",
        "preferences",
        "evidence_fragments",
    ]


def test_parse_pdf_preserves_page_provenance_dates_units_and_percentages():
    extracted = parse_pdf(_synthetic_pdf())

    assert extracted.startswith("[page:1]\n")
    assert "Sales Director 2020-2024 40%" in extracted


@pytest.mark.parametrize(
    "payload",
    [
        b"not a pdf",
        b"%PDF-1.7\nmalformed",
        _encrypted_pdf(),
        _flate_bomb_pdf(),
    ],
)
def test_parse_pdf_rejects_malformed_encrypted_and_decompression_payloads(payload):
    with pytest.raises(PDFInvalid):
        parse_pdf(payload)


def test_parse_pdf_rejects_page_and_byte_limits_before_extraction():
    with pytest.raises(PDFInvalid, match="30"):
        parse_pdf(_many_page_pdf(31))

    with pytest.raises(PDFTooLarge):
        parse_pdf(b"%PDF-" + b"x" * (10 * 1024 * 1024))


@pytest.mark.parametrize(
    "payload",
    [
        _writer_flate_expansion_pdf(abbreviated=True),
        _writer_flate_expansion_pdf(indirect_filter=True),
        _writer_flate_expansion_pdf(),
    ],
    ids=["filter-alias", "indirect-filter", "high-expansion"],
)
def test_pdf_worker_contains_filter_alias_indirection_and_high_expansion(payload):
    with pytest.raises(PDFInvalid):
        resumes_module.parse_pdf_pages(payload)


def _write_worker(tmp_path, source):
    path = tmp_path / "synthetic_pdf_worker.py"
    path.write_text(source, encoding="utf-8")
    return str(path)


def test_pdf_worker_timeout_and_crash_fail_closed(tmp_path, monkeypatch):
    timeout_worker = _write_worker(
        tmp_path,
        "import time\ntime.sleep(5)\n",
    )
    monkeypatch.setattr(resumes_module, "PDF_WORKER_PATH", timeout_worker)
    monkeypatch.setattr(resumes_module, "PDF_WORKER_WALL_SECONDS", 0.1)
    with pytest.raises(PDFInvalid, match="timed out"):
        resumes_module.parse_pdf_pages(_synthetic_pdf())


@pytest.mark.parametrize(
    "failed_limit",
    [
        pdf_worker_module.resource.RLIMIT_CPU,
        pdf_worker_module.resource.RLIMIT_AS,
        pdf_worker_module.resource.RLIMIT_DATA,
    ],
    ids=["cpu", "address-space", "data"],
)
def test_pdf_worker_each_mandatory_limit_failure_is_fatal(
    monkeypatch, failed_limit
):
    calls = []

    def fail_selected(kind, limits):
        calls.append((kind, limits))
        if kind == failed_limit:
            raise OSError("rlimit unavailable")

    monkeypatch.setattr(
        pdf_worker_module.resource,
        "getrlimit",
        lambda _kind: (0, pdf_worker_module.resource.RLIM_INFINITY),
    )
    monkeypatch.setattr(pdf_worker_module.resource, "setrlimit", fail_selected)
    assert pdf_worker_module._limit_resources() is False
    assert failed_limit in [item[0] for item in calls]


def test_pdf_worker_limit_failure_precedes_decoder_import(monkeypatch):

    imported = []
    real_import = __import__("builtins").__import__

    def recording_import(name, *args, **kwargs):
        imported.append(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(pdf_worker_module, "_limit_resources", lambda: False)
    monkeypatch.setattr(__import__("builtins"), "__import__", recording_import)
    assert pdf_worker_module.main() == 78
    assert "pypdf" not in imported


def test_pdf_worker_crash_fails_closed(tmp_path, monkeypatch):
    crash_worker = _write_worker(
        tmp_path,
        "import os\nos._exit(17)\n",
    )
    monkeypatch.setattr(resumes_module, "PDF_WORKER_PATH", crash_worker)
    with pytest.raises(PDFInvalid, match="failed safely"):
        resumes_module.parse_pdf_pages(_synthetic_pdf())


@pytest.mark.asyncio
async def test_pdf_ownership_is_checked_before_worker_and_event_loop_stays_live(
    resume_database, monkeypatch, tmp_path
):
    factory = resume_database
    owner_id, other_id = uuid.uuid4(), uuid.uuid4()
    async with factory() as session:
        async with session.begin():
            session.add_all(
                [
                    User(id=owner_id, telegram_id=7211),
                    User(id=other_id, telegram_id=7212),
                ]
            )
        async with session.begin():
            resume = Resume(
                user_id=owner_id,
                hh_resume_id="worker-owner",
                title="Synthetic",
            )
            session.add(resume)
        resume_id = resume.id
    called = False

    def must_not_parse(_payload):
        nonlocal called
        called = True
        raise AssertionError("ownership must be checked first")

    monkeypatch.setattr(resumes_module, "parse_pdf", must_not_parse)
    with pytest.raises(ResumeNotOwned):
        await ResumeService(factory).attach_pdf(
            other_id, resume_id, _synthetic_pdf(), "application/pdf"
        )
    assert called is False

    slow_worker = _write_worker(
        tmp_path,
        "import sys,time\ntime.sleep(.25)\n"
        "sys.stdout.write('{\"error\":\"invalid\"}')\n",
    )
    monkeypatch.setattr(resumes_module, "PDF_WORKER_PATH", slow_worker)
    monkeypatch.setattr(resumes_module, "PDF_WORKER_WALL_SECONDS", 1.0)
    task = __import__("asyncio").create_task(
        ResumeService(factory).attach_pdf(
            owner_id, resume_id, _synthetic_pdf(), "application/pdf"
        )
    )
    await __import__("asyncio").sleep(0.03)
    assert task.done() is False
    with pytest.raises(PDFInvalid):
        await task


@pytest.mark.asyncio
async def test_pdf_decode_slots_are_global_per_user_durable_and_expiry_cleaned(
    resume_database, monkeypatch, tmp_path
):
    factory = resume_database
    users = [uuid.uuid4() for _ in range(3)]
    resume_ids = []
    async with factory() as session:
        async with session.begin():
            session.add_all(
                User(id=user_id, telegram_id=7250 + index)
                for index, user_id in enumerate(users)
            )
        async with session.begin():
            for index, user_id in enumerate(users):
                resume = Resume(
                    user_id=user_id,
                    hh_resume_id="slot-%d" % index,
                    title="Slot",
                )
                session.add(resume)
                await session.flush()
                resume_ids.append(resume.id)
        async with session.begin():
            session.add(
                PDFDecodeLease(
                    user_id=users[2],
                    lease_token_hash="a" * 64,
                    created_at=datetime.now(timezone.utc) - timedelta(seconds=30),
                    expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
                )
            )
    slow_worker = _write_worker(
        tmp_path,
        "import sys,time\nsys.stdin.buffer.read()\ntime.sleep(.35)\n"
        "sys.stdout.write('{\"error\":\"invalid\"}')\n",
    )
    monkeypatch.setattr(resumes_module, "PDF_WORKER_PATH", slow_worker)
    services = [ResumeService(factory) for _ in range(4)]
    first = __import__("asyncio").create_task(
        services[0].attach_pdf(users[0], resume_ids[0], _synthetic_pdf())
    )
    await __import__("asyncio").sleep(0.05)
    with pytest.raises(PDFDecodeBusy):
        await services[1].attach_pdf(
            users[0], resume_ids[0], _synthetic_pdf()
        )
    second = __import__("asyncio").create_task(
        services[2].attach_pdf(users[1], resume_ids[1], _synthetic_pdf())
    )
    await __import__("asyncio").sleep(0.05)
    with pytest.raises(PDFDecodeBusy):
        await services[3].attach_pdf(
            users[2], resume_ids[2], _synthetic_pdf()
        )
    results = await __import__("asyncio").gather(
        first, second, return_exceptions=True
    )
    assert all(isinstance(item, PDFInvalid) for item in results)
    async with factory() as session:
        leases = list((await session.scalars(select(PDFDecodeLease))).all())
    assert leases == []

    with pytest.raises(PDFInvalid):
        await services[3].attach_pdf(
            users[2], resume_ids[2], _synthetic_pdf()
        )


@pytest.mark.asyncio
async def test_pdf_content_type_and_encrypted_artifact_digest_are_enforced(
    resume_database,
):
    factory = resume_database
    owner_id = uuid.uuid4()
    pdf = _synthetic_pdf()
    async with factory() as session:
        async with session.begin():
            session.add(User(id=owner_id, telegram_id=7201))
        async with session.begin():
            resume = Resume(
                user_id=owner_id,
                hh_resume_id="pdf-owner",
                title="Synthetic",
            )
            session.add(resume)
        resume_id = resume.id
    service = ResumeService(factory)

    with pytest.raises(PDFInvalid, match="content type"):
        await service.attach_pdf(owner_id, resume_id, pdf, "text/plain")
    await service.attach_pdf(owner_id, resume_id, pdf, "application/pdf")

    async with factory() as session:
        stored = await session.scalar(
            select(Resume).where(Resume.id == resume_id, Resume.user_id == owner_id)
        )
    assert "Sales Director" not in stored.encrypted_artifact
    artifact = json.loads(
        security.decrypt_bytes(
            owner_id,
            stored.encrypted_artifact,
            purpose="resume-artifact-v1",
        )
    )
    assert set(artifact) == {"format", "hh", "pdf"}
    assert artifact["hh"] is None
    assert artifact["pdf"]["sha256"] == hashlib.sha256(pdf).hexdigest()
    assert artifact["pdf"]["pages"][0]["page"] == 1
    assert artifact["pdf"]["pages"][0]["text"].startswith("Sales Director")
    with pytest.raises(Exception):
        security.decrypt_bytes(
            uuid.uuid4(),
            stored.encrypted_artifact,
            purpose="resume-artifact-v1",
        )
    with pytest.raises(Exception):
        security.decrypt_bytes(
            owner_id,
            stored.encrypted_artifact,
            purpose="resume-confirmed-summary-v1",
        )


@pytest.mark.asyncio
async def test_only_immutable_user_confirmed_summary_can_be_loaded(
    resume_database,
):
    factory = resume_database
    owner_id = uuid.uuid4()
    async with factory() as session:
        async with session.begin():
            session.add(User(id=owner_id, telegram_id=7301))
        async with session.begin():
            resume = Resume(
                user_id=owner_id,
                hh_resume_id="confirmed-owner",
                title="Synthetic",
            )
            session.add(resume)
        resume_id = resume.id
    service = ResumeService(factory)
    await service.store_hh_text(owner_id, resume_id, "Fixture source")
    proposal_id = await _complete_claimed_proposal(
        service, owner_id, resume_id, _summary()
    )

    with pytest.raises(SummaryNotConfirmed):
        await service.load_confirmed_summary(owner_id, resume_id)

    confirmed = await service.confirm_summary(owner_id, resume_id, proposal_id)
    loaded = await service.load_confirmed_summary(owner_id, resume_id)

    assert loaded.version == 1
    assert loaded.summary == _summary()
    assert confirmed == loaded
    repeated = await service.confirm_summary(owner_id, resume_id, proposal_id)
    assert repeated == confirmed


@pytest.mark.asyncio
async def test_summary_reproposal_preserves_history_and_confirmation_idempotency(
    resume_database,
):
    factory = resume_database
    owner_id = uuid.uuid4()
    async with factory() as session:
        async with session.begin():
            session.add(User(id=owner_id, telegram_id=7302))
        async with session.begin():
            resume = Resume(
                user_id=owner_id,
                hh_resume_id="history-owner",
                title="History",
            )
            session.add(resume)
        resume_id = resume.id
    service = ResumeService(factory)
    await service.store_hh_text(owner_id, resume_id, "Первый источник")
    first_proposal = await _complete_claimed_proposal(
        service, owner_id, resume_id, _summary()
    )
    first = await service.confirm_summary(
        owner_id, resume_id, first_proposal, "confirm-first"
    )

    await service.store_hh_text(owner_id, resume_id, "Второй источник")
    second_proposal = await _complete_claimed_proposal(
        service, owner_id, resume_id, _summary()
    )
    second = await service.confirm_summary(
        owner_id, resume_id, second_proposal, "confirm-second"
    )

    assert first.version == 1
    assert second.version == 2
    assert (await service.load_confirmed_summary(owner_id, resume_id)).id == second.id
    assert (
        await service.load_confirmed_summary(
            owner_id, resume_id, version_id=first.id
        )
    ) == first
    assert (
        await service.confirm_summary(
            owner_id, resume_id, second_proposal, "confirm-second"
        )
    ) == second


@pytest.mark.asyncio
async def test_expired_proposal_claim_recovers_and_stale_worker_loses(
    resume_database,
):
    factory = resume_database
    owner_id = uuid.uuid4()
    async with factory() as session:
        async with session.begin():
            session.add(User(id=owner_id, telegram_id=7303))
        async with session.begin():
            resume = Resume(
                user_id=owner_id,
                hh_resume_id="claim-owner",
                title="Claim",
            )
            session.add(resume)
        resume_id = resume.id
    service = ResumeService(factory)
    await service.store_hh_text(owner_id, resume_id, "Руководитель продаж")
    first = await service.begin_proposal(
        owner_id,
        resume_id,
        idempotency_key="same-request",
        model_provider="test",
        model_name="test",
    )
    with pytest.raises(ProposalAlreadyClaimed):
        await service.begin_proposal(
            owner_id,
            resume_id,
            idempotency_key="same-request",
            model_provider="test",
            model_name="test",
        )
    async with factory() as session:
        async with session.begin():
            from app.models import ResumeSummaryProposal

            row = await session.scalar(
                select(ResumeSummaryProposal)
                .where(ResumeSummaryProposal.id == first.proposal_id)
                .with_for_update()
            )
            row.claim_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    with pytest.raises(ProposalClaimLost):
        await service.complete_proposal(owner_id, resume_id, first, _summary())
    with pytest.raises(ProposalClaimLost):
        await service.fail_proposal(
            owner_id, resume_id, first, "ai_timeout"
        )
    recovered = await service.begin_proposal(
        owner_id,
        resume_id,
        idempotency_key="same-request",
        model_provider="test",
        model_name="test",
    )
    assert recovered.claim_id != first.claim_id
    with pytest.raises(ProposalClaimLost):
        await service.complete_proposal(owner_id, resume_id, first, _summary())
    assert (
        await service.complete_proposal(owner_id, resume_id, recovered, _summary())
    ) == recovered.proposal_id
