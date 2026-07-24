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
import app.services.resumes as resumes_module
from app.enums import HHAccountState
from app.models import Base, HHAccount, Resume, User
from app.services.hh_sessions import HHSessions, HHSessionStateInvalid
from app.services.resumes import (
    CandidateClaim,
    CandidateSummary,
    EvidenceFragment,
    PDFInvalid,
    PDFTooLarge,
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
    assert artifact["source"] == "hh"
    assert "рост 40%" in artifact["text"]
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


def test_flate_bomb_with_cr_line_endings_is_rejected_before_pdf_reader(
    monkeypatch,
):
    reader_called = False

    def reader_must_not_run(*_args, **_kwargs):
        nonlocal reader_called
        reader_called = True
        raise AssertionError("preflight must reject before PdfReader")

    monkeypatch.setattr(resumes_module, "PdfReader", reader_must_not_run)

    with pytest.raises(PDFInvalid):
        parse_pdf(_flate_bomb_pdf(b"\r"))

    assert reader_called is False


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
    assert artifact["sha256"] == hashlib.sha256(pdf).hexdigest()
    assert artifact["text"].startswith("[page:1]")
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
    proposal_id = await service.store_proposal(owner_id, resume_id, _summary())

    with pytest.raises(SummaryNotConfirmed):
        await service.load_confirmed_summary(owner_id, resume_id)

    confirmed = await service.confirm_summary(owner_id, resume_id, proposal_id)
    loaded = await service.load_confirmed_summary(owner_id, resume_id)

    assert loaded.version == 1
    assert loaded.summary == _summary()
    assert confirmed == loaded
    with pytest.raises(SummaryNotConfirmed, match="immutable"):
        await service.confirm_summary(owner_id, resume_id, proposal_id)
