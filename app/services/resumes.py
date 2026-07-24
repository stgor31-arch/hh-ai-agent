"""Tenant-owned resume ingestion and immutable confirmed summary contracts.

Plain resume text exists only in bounded process memory.  Durable artifacts,
model proposals, and confirmed summaries are stored in tenant-bound encrypted
envelopes with distinct AAD purposes.
"""

import asyncio
import hashlib
import json
import os
import re
import selectors
import signal
import subprocess
import sys
import time
import unicodedata
import uuid
from pathlib import Path
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Protocol, Tuple
from urllib.parse import urlsplit

from sqlalchemy import func, select

from app.enums import ResumeProposalState
from app.models import Resume, ResumeSummaryProposal, ResumeSummaryVersion
from app.security import decrypt_bytes, encrypt_bytes, hash_token


MAX_PDF_BYTES = 10 * 1024 * 1024
MAX_PDF_PAGES = 30
MAX_EXTRACTED_TEXT_CHARS = 250_000
MAX_DECODED_STREAM_BYTES = 1024 * 1024
MAX_HH_RESUMES = 100
MAX_RESUME_TITLE_CHARS = 255
MAX_HH_RESUME_TEXT_CHARS = MAX_EXTRACTED_TEXT_CHARS
MAX_ARTIFACT_PLAINTEXT_BYTES = 600_000
MAX_PDF_WORKER_OUTPUT_BYTES = 1024 * 1024
MAX_PDF_WORKER_STDERR_BYTES = 4 * 1024
PDF_WORKER_WALL_SECONDS = 4.0
PDF_WORKER_PATH = str(Path(__file__).with_name("pdf_worker.py"))
RESUME_ARTIFACT_PURPOSE = "resume-artifact-v1"
CONFIRMED_SUMMARY_PURPOSE = "resume-confirmed-summary-v1"
PROPOSED_SUMMARY_PURPOSE = "resume-summary-proposal-v1"
_SUMMARY_FIELDS = (
    "roles",
    "employers",
    "skills",
    "achievements",
    "languages",
    "preferences",
    "evidence_fragments",
)
_CLAIM_FIELDS = _SUMMARY_FIELDS[:-1]
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


class ResumeNotOwned(LookupError):
    """The requested resume is absent from the caller's tenant."""


class PDFInvalid(ValueError):
    """The upload is not a safely parseable PDF."""


class PDFTooLarge(PDFInvalid):
    """The PDF exceeds the byte or extracted-content budget."""


@dataclass(frozen=True)
class PDFPage:
    page: int
    text: str


class SummaryNotConfirmed(ValueError):
    """A confirmed summary is absent or an immutable one would be changed."""


class ProposalClaimLost(RuntimeError):
    """A stale proposal worker no longer owns the durable claim."""


class ProposalAlreadyClaimed(RuntimeError):
    """A non-expired proposal worker already owns this idempotent request."""


class HHResumeAdapter(Protocol):
    async def list_resumes(self, storage_state: Dict[str, Any]):
        ...

    async def get_resume_text(
        self, storage_state: Dict[str, Any], hh_resume_id: str
    ) -> str:
        ...


@dataclass(frozen=True)
class EvidenceFragment:
    evidence_id: str
    text: str
    source: str
    page: Optional[int]


@dataclass(frozen=True)
class CandidateClaim:
    text: str
    evidence_ids: Tuple[str, ...]


@dataclass(frozen=True)
class CandidateSummary:
    roles: Tuple[CandidateClaim, ...]
    employers: Tuple[CandidateClaim, ...]
    skills: Tuple[CandidateClaim, ...]
    achievements: Tuple[CandidateClaim, ...]
    languages: Tuple[CandidateClaim, ...]
    preferences: Tuple[CandidateClaim, ...]
    evidence_fragments: Tuple[EvidenceFragment, ...]


@dataclass(frozen=True)
class ConfirmedCandidateSummary:
    id: uuid.UUID
    user_id: uuid.UUID
    resume_id: uuid.UUID
    version: int
    confirmed_at: datetime
    summary: CandidateSummary


@dataclass(frozen=True)
class ProposalClaim:
    proposal_id: uuid.UUID
    claim_id: uuid.UUID
    source_digest: str
    artifact: Dict[str, Any]


def internal_user_id(user_id) -> uuid.UUID:
    """Require the immutable internal UUID, never a Telegram identifier."""

    try:
        return user_id if isinstance(user_id, uuid.UUID) else uuid.UUID(user_id)
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError("user_id must be a valid internal UUID") from exc


def _internal_resume_id(resume_id) -> uuid.UUID:
    try:
        return resume_id if isinstance(resume_id, uuid.UUID) else uuid.UUID(resume_id)
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError("resume_id must be a valid internal UUID") from exc


def _normalize_text(value: str, *, maximum: int) -> str:
    if not isinstance(value, str):
        raise ValueError("text must be a string")
    normalized = unicodedata.normalize("NFKC", value)
    characters = []
    for character in normalized:
        if character in "\n\t":
            characters.append(character)
            continue
        if unicodedata.category(character) in ("Cc", "Cf", "Cs"):
            continue
        characters.append(character)
    normalized = "".join(characters).replace("\r", "\n").replace("\t", " ")
    normalized = "\n".join(
        re.sub(r"[^\S\n]+", " ", line).strip() for line in normalized.splitlines()
    )
    normalized = re.sub(r"\n{3,}", "\n\n", normalized).strip()
    if len(normalized) > maximum:
        raise PDFTooLarge("extracted PDF text exceeds the safe limit")
    return normalized


def _validate_pdf_payload(file_bytes):
    if not isinstance(file_bytes, bytes):
        raise PDFInvalid("PDF payload must be bytes")
    if len(file_bytes) > MAX_PDF_BYTES:
        raise PDFTooLarge("PDF exceeds the 10 MiB limit")
    if not file_bytes.startswith(b"%PDF-"):
        raise PDFInvalid("PDF signature is missing")


def _terminate_worker(process):
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try:
            process.kill()
        except ProcessLookupError:
            pass
    process.wait()


def _communicate_bounded(process, payload):
    selector = selectors.DefaultSelector()
    streams = {}
    for name, stream, events in (
        ("stdin", process.stdin, selectors.EVENT_WRITE),
        ("stdout", process.stdout, selectors.EVENT_READ),
        ("stderr", process.stderr, selectors.EVENT_READ),
    ):
        os.set_blocking(stream.fileno(), False)
        selector.register(stream, events, name)
        streams[name] = stream
    sent = 0
    stdout = bytearray()
    stderr = bytearray()
    deadline = time.monotonic() + PDF_WORKER_WALL_SECONDS
    try:
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            events = selector.select(min(remaining, 0.1))
            if not events and process.poll() is not None:
                for name in ("stdout", "stderr"):
                    stream = streams[name]
                    if stream.closed:
                        continue
                    try:
                        chunk = os.read(stream.fileno(), 64 * 1024)
                    except BlockingIOError:
                        chunk = b""
                    if chunk:
                        (stdout if name == "stdout" else stderr).extend(chunk)
                    selector.unregister(stream)
                    stream.close()
                continue
            for key, _mask in events:
                stream = key.fileobj
                name = key.data
                if name == "stdin":
                    try:
                        written = os.write(stream.fileno(), payload[sent : sent + 64 * 1024])
                        sent += written
                    except BrokenPipeError:
                        sent = len(payload)
                    if sent >= len(payload):
                        selector.unregister(stream)
                        stream.close()
                else:
                    try:
                        chunk = os.read(stream.fileno(), 64 * 1024)
                    except BlockingIOError:
                        continue
                    if not chunk:
                        selector.unregister(stream)
                        stream.close()
                        continue
                    target = stdout if name == "stdout" else stderr
                    target.extend(chunk)
                    limit = (
                        MAX_PDF_WORKER_OUTPUT_BYTES
                        if name == "stdout"
                        else MAX_PDF_WORKER_STDERR_BYTES
                    )
                    if len(target) > limit:
                        raise OverflowError
        return bytes(stdout), bytes(stderr)
    finally:
        selector.close()


def parse_pdf_pages(file_bytes) -> List[PDFPage]:
    """Decode a PDF only inside a resource-limited, bounded subprocess."""

    _validate_pdf_payload(file_bytes)
    process = subprocess.Popen(
        [sys.executable, "-I", PDF_WORKER_PATH],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={"PATH": os.environ.get("PATH", ""), "PYTHONUTF8": "1"},
        start_new_session=True,
        close_fds=True,
    )
    try:
        stdout, _stderr = _communicate_bounded(process, file_bytes)
    except TimeoutError as exc:
        _terminate_worker(process)
        raise PDFInvalid("PDF worker timed out safely") from exc
    except (OSError, OverflowError) as exc:
        _terminate_worker(process)
        raise PDFInvalid("PDF worker failed safely") from exc
    return_code = process.wait()
    if return_code != 0:
        raise PDFInvalid("PDF worker failed safely")
    try:
        payload = json.loads(stdout)
        if payload == {"error": "page_limit"}:
            raise PDFInvalid("PDF exceeds the 30 page limit")
        if not isinstance(payload, dict) or set(payload) != {"pages"}:
            raise ValueError
        if not isinstance(payload["pages"], list) or not 1 <= len(payload["pages"]) <= MAX_PDF_PAGES:
            raise ValueError
        pages = []
        total = 0
        for expected, item in enumerate(payload["pages"], 1):
            if not isinstance(item, dict) or set(item) != {"page", "text"}:
                raise ValueError
            if item["page"] != expected:
                raise ValueError
            text_value = _normalize_text(item["text"], maximum=MAX_EXTRACTED_TEXT_CHARS)
            total += len(text_value)
            if total > MAX_EXTRACTED_TEXT_CHARS:
                raise PDFTooLarge("extracted PDF text exceeds the safe limit")
            pages.append(PDFPage(expected, text_value))
        return pages
    except (PDFInvalid, PDFTooLarge):
        raise
    except Exception as exc:
        raise PDFInvalid("PDF is malformed or cannot be parsed safely") from exc


def parse_pdf(file_bytes) -> str:
    """Compatibility view retaining explicit, machine-readable page markers."""

    return "\n\n".join(
        "[page:%d]\n%s" % (item.page, item.text) for item in parse_pdf_pages(file_bytes)
    )


def _json_bytes(payload: Dict[str, Any]) -> bytes:
    return json.dumps(
        payload,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def _claim_to_payload(claim: CandidateClaim) -> Dict[str, Any]:
    return {"text": claim.text, "evidence_ids": list(claim.evidence_ids)}


def summary_to_payload(summary: CandidateSummary) -> Dict[str, Any]:
    validate_candidate_summary(summary)
    payload = {
        name: [_claim_to_payload(claim) for claim in getattr(summary, name)]
        for name in _CLAIM_FIELDS
    }
    payload["evidence_fragments"] = [
        {
            "evidence_id": fragment.evidence_id,
            "text": fragment.text,
            "source": fragment.source,
            "page": fragment.page,
        }
        for fragment in summary.evidence_fragments
    ]
    return payload


def _bounded_string(value, label, maximum):
    if not isinstance(value, str):
        raise ValueError("%s must be a string" % label)
    normalized = _normalize_text(value, maximum=maximum)
    if not normalized:
        raise ValueError("%s cannot be empty" % label)
    return normalized


def summary_from_payload(payload: Any) -> CandidateSummary:
    if not isinstance(payload, dict) or set(payload) != set(_SUMMARY_FIELDS):
        raise ValueError("candidate summary has an invalid schema")
    fragments = []
    for item in payload["evidence_fragments"]:
        if not isinstance(item, dict) or set(item) != {
            "evidence_id",
            "text",
            "source",
            "page",
        }:
            raise ValueError("evidence fragment has an invalid schema")
        evidence_id = _bounded_string(item["evidence_id"], "evidence_id", 80)
        source = _bounded_string(item["source"], "source", 20)
        if source not in ("hh", "pdf"):
            raise ValueError("evidence source is invalid")
        page = item["page"]
        if page is not None and (
            isinstance(page, bool)
            or not isinstance(page, int)
            or not 1 <= page <= MAX_PDF_PAGES
        ):
            raise ValueError("evidence page is invalid")
        if source == "pdf" and page is None:
            raise ValueError("PDF evidence requires page provenance")
        if source == "hh" and page is not None:
            raise ValueError("HH evidence cannot have page provenance")
        fragments.append(
            EvidenceFragment(
                evidence_id=evidence_id,
                text=_bounded_string(item["text"], "evidence text", 4_000),
                source=source,
                page=page,
            )
        )
    if not fragments or len(fragments) > 500:
        raise ValueError("candidate summary has an invalid evidence count")
    evidence_by_id = {item.evidence_id: item for item in fragments}
    if len(evidence_by_id) != len(fragments):
        raise ValueError("evidence IDs must be unique")
    claim_groups = {}
    claim_count = 0
    for name in _CLAIM_FIELDS:
        raw_claims = payload[name]
        if not isinstance(raw_claims, list) or len(raw_claims) > 100:
            raise ValueError("%s has an invalid claim list" % name)
        parsed_claims = []
        for raw_claim in raw_claims:
            if not isinstance(raw_claim, dict) or set(raw_claim) != {
                "text",
                "evidence_ids",
            }:
                raise ValueError("candidate claim has an invalid schema")
            evidence_ids = raw_claim["evidence_ids"]
            if (
                not isinstance(evidence_ids, list)
                or not evidence_ids
                or len(evidence_ids) > 10
                or len(evidence_ids) != len(set(evidence_ids))
                or any(
                    not isinstance(item, str) or item not in evidence_by_id
                    for item in evidence_ids
                )
            ):
                raise ValueError("candidate claim has invalid evidence IDs")
            claim_text = _bounded_string(raw_claim["text"], "claim", 1_000)
            normalized_claim = claim_text.casefold()
            if not any(
                normalized_claim in evidence_by_id[evidence_id].text.casefold()
                for evidence_id in evidence_ids
            ):
                raise ValueError("candidate claim is not present in its evidence")
            parsed_claims.append(CandidateClaim(claim_text, tuple(evidence_ids)))
            claim_count += 1
        claim_groups[name] = tuple(parsed_claims)
    if claim_count == 0:
        raise ValueError("candidate summary must contain at least one claim")
    return CandidateSummary(
        roles=claim_groups["roles"],
        employers=claim_groups["employers"],
        skills=claim_groups["skills"],
        achievements=claim_groups["achievements"],
        languages=claim_groups["languages"],
        preferences=claim_groups["preferences"],
        evidence_fragments=tuple(fragments),
    )


def validate_candidate_summary(summary: CandidateSummary) -> None:
    if not isinstance(summary, CandidateSummary):
        raise TypeError("summary must be a CandidateSummary")
    summary_from_payload(
        {
            name: [_claim_to_payload(claim) for claim in getattr(summary, name)]
            for name in _CLAIM_FIELDS
        }
        | {
            "evidence_fragments": [
                {
                    "evidence_id": fragment.evidence_id,
                    "text": fragment.text,
                    "source": fragment.source,
                    "page": fragment.page,
                }
                for fragment in summary.evidence_fragments
            ]
        }
    )


def _empty_artifact() -> Dict[str, Any]:
    return {"format": 1, "hh": None, "pdf": None}


def _validate_artifact(payload: Any) -> Dict[str, Any]:
    if (
        not isinstance(payload, dict)
        or set(payload) != {"format", "hh", "pdf"}
        or payload["format"] != 1
    ):
        raise ValueError("resume artifact has an invalid schema")
    hh = payload["hh"]
    if hh is not None:
        if not isinstance(hh, dict) or set(hh) != {"sha256", "text"}:
            raise ValueError("HH artifact has an invalid schema")
        if not _SHA256.fullmatch(str(hh["sha256"])):
            raise ValueError("HH artifact digest is invalid")
        text_value = _normalize_text(hh["text"], maximum=MAX_HH_RESUME_TEXT_CHARS)
        if text_value != hh["text"]:
            raise ValueError("HH artifact text is not canonical")
        if hashlib.sha256(text_value.encode("utf-8")).hexdigest() != hh["sha256"]:
            raise ValueError("HH artifact digest does not match its text")
    pdf = payload["pdf"]
    if pdf is not None:
        if not isinstance(pdf, dict) or set(pdf) != {"sha256", "pages"}:
            raise ValueError("PDF artifact has an invalid schema")
        if not _SHA256.fullmatch(str(pdf["sha256"])):
            raise ValueError("PDF artifact digest is invalid")
        if not isinstance(pdf["pages"], list) or not 1 <= len(pdf["pages"]) <= MAX_PDF_PAGES:
            raise ValueError("PDF artifact pages are invalid")
        total = 0
        for expected, page in enumerate(pdf["pages"], 1):
            if (
                not isinstance(page, dict)
                or set(page) != {"page", "text"}
                or page["page"] != expected
            ):
                raise ValueError("PDF artifact page is invalid")
            normalized = _normalize_text(
                page["text"], maximum=MAX_EXTRACTED_TEXT_CHARS
            )
            if normalized != page["text"]:
                raise ValueError("PDF artifact text is not canonical")
            total += len(normalized)
            if total > MAX_EXTRACTED_TEXT_CHARS:
                raise ValueError("PDF artifact text is too large")
    if len(_json_bytes(payload)) > MAX_ARTIFACT_PLAINTEXT_BYTES:
        raise ValueError("resume artifact exceeds the safe limit")
    return payload


class ResumeService:
    """Persist every resume operation under an internal tenant UUID."""

    def __init__(
        self,
        session_factory,
        *,
        hh_sessions=None,
        hh_adapter: HHResumeAdapter = None,
    ):
        self._session_factory = session_factory
        self._hh_sessions = hh_sessions
        self._hh_adapter = hh_adapter

    async def list_hh_resumes(self, user_id):
        user_id = internal_user_id(user_id)
        if self._hh_sessions is None or self._hh_adapter is None:
            raise RuntimeError("HH resume listing is not configured")
        storage_state = await self._hh_sessions.load_storage_state(user_id)
        listing = await self._hh_adapter.list_resumes(storage_state)
        if not isinstance(listing, list) or len(listing) > MAX_HH_RESUMES:
            raise ValueError("HH resume listing is invalid")
        normalized = []
        for item in listing:
            if not isinstance(item, dict) or not {"id", "title"} <= set(item):
                raise ValueError("HH resume metadata is invalid")
            hh_resume_id = _bounded_string(item["id"], "HH resume id", 128)
            title = _bounded_string(item["title"], "resume title", 255)
            hh_url = item.get("url")
            if hh_url is not None:
                parts = urlsplit(hh_url) if isinstance(hh_url, str) else None
                if (
                    parts is None
                    or parts.scheme != "https"
                    or parts.hostname not in ("hh.ru", "www.hh.ru")
                    or parts.username is not None
                    or parts.password is not None
                    or len(hh_url) > 2_000
                ):
                    raise ValueError("HH resume URL is invalid")
            normalized.append((hh_resume_id, title, hh_url))
        result = []
        async with self._session_factory() as session:
            async with session.begin():
                for hh_resume_id, title, hh_url in normalized:
                    resume = await session.scalar(
                        select(Resume).where(
                            Resume.user_id == user_id,
                            Resume.hh_resume_id == hh_resume_id,
                        )
                    )
                    if resume is None:
                        resume = Resume(
                            user_id=user_id,
                            hh_resume_id=hh_resume_id,
                            title=title,
                            hh_url=hh_url,
                        )
                        session.add(resume)
                    else:
                        resume.title = title
                        resume.hh_url = hh_url
                    result.append(resume)
                await session.flush()
        return result

    async def select_resume(self, user_id, resume_id):
        user_id = internal_user_id(user_id)
        resume_id = _internal_resume_id(resume_id)
        async with self._session_factory() as session:
            resume = await session.scalar(
                select(Resume).where(
                    Resume.id == resume_id,
                    Resume.user_id == user_id,
                    Resume.archived_at.is_(None),
                )
            )
        if resume is None:
            raise ResumeNotOwned("resume is unavailable for this user")
        return resume

    async def _replace_source(self, user_id, resume_id, *, source, source_payload):
        user_id = internal_user_id(user_id)
        resume_id = _internal_resume_id(resume_id)
        async with self._session_factory() as session:
            async with session.begin():
                resume = await session.scalar(
                    select(Resume)
                    .where(
                        Resume.id == resume_id,
                        Resume.user_id == user_id,
                        Resume.archived_at.is_(None),
                    )
                    .with_for_update()
                )
                if resume is None:
                    raise ResumeNotOwned("resume is unavailable for this user")
                artifact = _empty_artifact()
                if resume.encrypted_artifact:
                    artifact = _validate_artifact(
                        json.loads(
                            decrypt_bytes(
                                user_id,
                                resume.encrypted_artifact,
                                purpose=RESUME_ARTIFACT_PURPOSE,
                            )
                        )
                    )
                artifact[source] = source_payload
                artifact = _validate_artifact(artifact)
                artifact_bytes = _json_bytes(artifact)
                resume.encrypted_artifact = encrypt_bytes(
                    user_id,
                    artifact_bytes,
                    purpose=RESUME_ARTIFACT_PURPOSE,
                )
                resume.artifact_digest = hashlib.sha256(artifact_bytes).hexdigest()

    async def attach_pdf(
        self, user_id, resume_id, file_bytes, content_type="application/pdf"
    ):
        if content_type != "application/pdf":
            raise PDFInvalid("PDF content type must be application/pdf")
        _validate_pdf_payload(file_bytes)
        await self.select_resume(user_id, resume_id)
        pages = await asyncio.to_thread(parse_pdf_pages, file_bytes)
        await self._replace_source(
            user_id,
            resume_id,
            source="pdf",
            source_payload={
                "sha256": hashlib.sha256(file_bytes).hexdigest(),
                "pages": [
                    {"page": item.page, "text": item.text} for item in pages
                ],
            },
        )

    async def store_hh_text(self, user_id, resume_id, text_value):
        """Store adapter-extracted HH text; a PDF is never required."""

        normalized = _normalize_text(text_value, maximum=MAX_HH_RESUME_TEXT_CHARS)
        await self._replace_source(
            user_id,
            resume_id,
            source="hh",
            source_payload={
                "sha256": hashlib.sha256(normalized.encode("utf-8")).hexdigest(),
                "text": normalized,
            },
        )

    async def import_hh_resume(self, user_id, resume_id):
        """Fetch primary resume text through the owner's live HH session."""

        user_id = internal_user_id(user_id)
        resume = await self.select_resume(user_id, resume_id)
        if self._hh_sessions is None or self._hh_adapter is None:
            raise RuntimeError("HH resume extraction is not configured")
        storage_state = await self._hh_sessions.load_storage_state(user_id)
        text_value = await self._hh_adapter.get_resume_text(
            storage_state, resume.hh_resume_id
        )
        if not isinstance(text_value, str):
            raise ValueError("HH resume text is invalid")
        await self.store_hh_text(user_id, resume.id, text_value)

    async def load_artifact(self, user_id, resume_id):
        user_id = internal_user_id(user_id)
        resume_id = _internal_resume_id(resume_id)
        async with self._session_factory() as session:
            resume = await session.scalar(
                select(Resume).where(
                    Resume.id == resume_id,
                    Resume.user_id == user_id,
                    Resume.archived_at.is_(None),
                )
            )
        if resume is None:
            raise ResumeNotOwned("resume is unavailable for this user")
        if not resume.encrypted_artifact:
            raise ValueError("resume artifact is unavailable")
        try:
            return _validate_artifact(
                json.loads(
                    decrypt_bytes(
                        user_id,
                        resume.encrypted_artifact,
                        purpose=RESUME_ARTIFACT_PURPOSE,
                    )
                )
            )
        except Exception as exc:
            raise ValueError("resume artifact cannot be decrypted") from exc

    async def load_source_text(self, user_id, resume_id) -> str:
        artifact = await self.load_artifact(user_id, resume_id)
        if artifact["hh"] is None and artifact["pdf"] is None:
            raise ValueError("resume artifact has no text")
        return json.dumps(
            artifact, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        )

    async def _legacy_store_proposal(self, user_id, resume_id, summary):
        user_id = internal_user_id(user_id)
        resume_id = _internal_resume_id(resume_id)
        summary_payload = summary_to_payload(summary)
        proposal_id = uuid.uuid4()
        async with self._session_factory() as session:
            async with session.begin():
                resume = await session.scalar(
                    select(Resume)
                    .where(
                        Resume.id == resume_id,
                        Resume.user_id == user_id,
                        Resume.archived_at.is_(None),
                    )
                    .with_for_update()
                )
                if resume is None:
                    raise ResumeNotOwned("resume is unavailable for this user")
                if resume.summary_confirmed_at is not None:
                    raise SummaryNotConfirmed("confirmed summary is immutable")
                artifact = _empty_artifact()
                if resume.encrypted_artifact:
                    artifact = _validate_artifact(
                        json.loads(
                            decrypt_bytes(
                                user_id,
                                resume.encrypted_artifact,
                                purpose=RESUME_ARTIFACT_PURPOSE,
                            )
                        )
                    )
                artifact["model_proposal"] = {
                    "id": str(proposal_id),
                    "summary": summary_payload,
                }
                artifact["proposal_job"] = {"state": "succeeded"}
                resume.encrypted_artifact = encrypt_bytes(
                    user_id,
                    _json_bytes(artifact),
                    purpose=RESUME_ARTIFACT_PURPOSE,
                )
        return proposal_id

    async def _legacy_mark_proposal_failed(self, user_id, resume_id, failure_code):
        user_id = internal_user_id(user_id)
        resume_id = _internal_resume_id(resume_id)
        if failure_code not in ("ai_invalid", "ai_timeout", "ai_unavailable"):
            failure_code = "ai_invalid"
        async with self._session_factory() as session:
            async with session.begin():
                resume = await session.scalar(
                    select(Resume)
                    .where(Resume.id == resume_id, Resume.user_id == user_id)
                    .with_for_update()
                )
                if resume is None:
                    raise ResumeNotOwned("resume is unavailable for this user")
                artifact = _empty_artifact()
                if resume.encrypted_artifact:
                    artifact = _validate_artifact(
                        json.loads(
                            decrypt_bytes(
                                user_id,
                                resume.encrypted_artifact,
                                purpose=RESUME_ARTIFACT_PURPOSE,
                            )
                        )
                    )
                artifact.pop("model_proposal", None)
                artifact["proposal_job"] = {
                    "state": "failed",
                    "failure_code": failure_code,
                }
                resume.encrypted_artifact = encrypt_bytes(
                    user_id,
                    _json_bytes(artifact),
                    purpose=RESUME_ARTIFACT_PURPOSE,
                )

    async def _legacy_confirm_summary(self, user_id, resume_id, proposal_id):
        user_id = internal_user_id(user_id)
        resume_id = _internal_resume_id(resume_id)
        try:
            proposal_id = (
                proposal_id
                if isinstance(proposal_id, uuid.UUID)
                else uuid.UUID(proposal_id)
            )
        except (AttributeError, TypeError, ValueError) as exc:
            raise ValueError("proposal_id must be a UUID") from exc
        async with self._session_factory() as session:
            async with session.begin():
                resume = await session.scalar(
                    select(Resume)
                    .where(
                        Resume.id == resume_id,
                        Resume.user_id == user_id,
                        Resume.archived_at.is_(None),
                    )
                    .with_for_update()
                )
                if resume is None:
                    raise ResumeNotOwned("resume is unavailable for this user")
                if (
                    resume.summary_confirmed_at is not None
                    or resume.candidate_summary_encrypted is not None
                ):
                    raise SummaryNotConfirmed("confirmed summary is immutable")
                if not resume.encrypted_artifact:
                    raise SummaryNotConfirmed("model proposal is unavailable")
                artifact = _validate_artifact(
                    json.loads(
                        decrypt_bytes(
                            user_id,
                            resume.encrypted_artifact,
                            purpose=RESUME_ARTIFACT_PURPOSE,
                        )
                    )
                )
                proposal = artifact.get("model_proposal")
                if (
                    not isinstance(proposal, dict)
                    or proposal.get("id") != str(proposal_id)
                ):
                    raise SummaryNotConfirmed("model proposal is unavailable")
                summary = summary_from_payload(proposal.get("summary"))
                confirmed_at = await session.scalar(select(func.clock_timestamp()))
                wrapper = {
                    "version": 1,
                    "proposal_id": str(proposal_id),
                    "summary": summary_to_payload(summary),
                }
                resume.candidate_summary_encrypted = encrypt_bytes(
                    user_id,
                    _json_bytes(wrapper),
                    purpose=CONFIRMED_SUMMARY_PURPOSE,
                )
                resume.summary_confirmed_at = confirmed_at
        return ConfirmedCandidateSummary(
            user_id=user_id,
            resume_id=resume_id,
            version=1,
            confirmed_at=confirmed_at,
            summary=summary,
        )

    async def _legacy_load_confirmed_summary(self, user_id, resume_id):
        user_id = internal_user_id(user_id)
        resume_id = _internal_resume_id(resume_id)
        async with self._session_factory() as session:
            resume = await session.scalar(
                select(Resume).where(
                    Resume.id == resume_id,
                    Resume.user_id == user_id,
                    Resume.archived_at.is_(None),
                )
            )
        if resume is None:
            raise ResumeNotOwned("resume is unavailable for this user")
        if (
            resume.summary_confirmed_at is None
            or not resume.candidate_summary_encrypted
        ):
            raise SummaryNotConfirmed("candidate summary is not confirmed")
        try:
            wrapper = json.loads(
                decrypt_bytes(
                    user_id,
                    resume.candidate_summary_encrypted,
                    purpose=CONFIRMED_SUMMARY_PURPOSE,
                )
            )
            if not isinstance(wrapper, dict) or set(wrapper) != {
                "version",
                "proposal_id",
                "summary",
            }:
                raise ValueError("invalid confirmed summary envelope")
            if wrapper["version"] != 1:
                raise ValueError("unsupported confirmed summary version")
            uuid.UUID(wrapper["proposal_id"])
            summary = summary_from_payload(wrapper["summary"])
        except Exception as exc:
            raise SummaryNotConfirmed(
                "confirmed summary cannot be decrypted"
            ) from exc
        return ConfirmedCandidateSummary(
            id=resume.current_summary_version_id or uuid.uuid4(),
            user_id=user_id,
            resume_id=resume_id,
            version=wrapper["version"],
            confirmed_at=resume.summary_confirmed_at,
            summary=summary,
        )

    async def begin_proposal(
        self,
        user_id,
        resume_id,
        *,
        idempotency_key,
        model_provider,
        model_name,
        claim_ttl_seconds=120,
    ):
        user_id = internal_user_id(user_id)
        resume_id = _internal_resume_id(resume_id)
        if not isinstance(idempotency_key, str) or not idempotency_key:
            raise ValueError("proposal idempotency key is required")
        if not 10 <= claim_ttl_seconds <= 600:
            raise ValueError("proposal claim TTL is invalid")
        idempotency_hash = hash_token(idempotency_key)
        provider = _bounded_string(model_provider, "model provider", 64)
        model = _bounded_string(model_name, "model name", 200)
        now = datetime.now(timezone.utc)
        claim_id = uuid.uuid4()
        async with self._session_factory() as session:
            async with session.begin():
                resume = await session.scalar(
                    select(Resume)
                    .where(
                        Resume.id == resume_id,
                        Resume.user_id == user_id,
                        Resume.archived_at.is_(None),
                    )
                    .with_for_update()
                )
                if resume is None:
                    raise ResumeNotOwned("resume is unavailable for this user")
                if not resume.encrypted_artifact or not resume.artifact_digest:
                    raise ValueError("resume artifact is unavailable")
                artifact = _validate_artifact(
                    json.loads(
                        decrypt_bytes(
                            user_id,
                            resume.encrypted_artifact,
                            purpose=RESUME_ARTIFACT_PURPOSE,
                        )
                    )
                )
                proposal = await session.scalar(
                    select(ResumeSummaryProposal)
                    .where(
                        ResumeSummaryProposal.resume_id == resume_id,
                        ResumeSummaryProposal.user_id == user_id,
                        ResumeSummaryProposal.idempotency_key_hash
                        == idempotency_hash,
                    )
                    .with_for_update()
                )
                if proposal is not None:
                    if proposal.state in (
                        ResumeProposalState.SUCCEEDED,
                        ResumeProposalState.FAILED,
                    ):
                        return proposal
                    if proposal.claim_expires_at > now:
                        raise ProposalAlreadyClaimed(
                            "proposal request already has an active worker"
                        )
                    proposal.claim_id = claim_id
                    proposal.claim_expires_at = now + timedelta(
                        seconds=claim_ttl_seconds
                    )
                    proposal.source_digest = resume.artifact_digest
                    proposal.model_provider = provider
                    proposal.model_name = model
                else:
                    proposal = ResumeSummaryProposal(
                        user_id=user_id,
                        resume_id=resume_id,
                        source_digest=resume.artifact_digest,
                        state=ResumeProposalState.PENDING,
                        model_provider=provider,
                        model_name=model,
                        requested_by_user_id=user_id,
                        idempotency_key_hash=idempotency_hash,
                        claim_id=claim_id,
                        claim_expires_at=now
                        + timedelta(seconds=claim_ttl_seconds),
                    )
                    session.add(proposal)
                await session.flush()
                return ProposalClaim(
                    proposal_id=proposal.id,
                    claim_id=claim_id,
                    source_digest=resume.artifact_digest,
                    artifact=artifact,
                )

    async def complete_proposal(self, user_id, resume_id, claim, summary):
        user_id = internal_user_id(user_id)
        resume_id = _internal_resume_id(resume_id)
        if not isinstance(claim, ProposalClaim):
            raise TypeError("claim must be a ProposalClaim")
        encrypted = encrypt_bytes(
            user_id,
            _json_bytes({"summary": summary_to_payload(summary)}),
            purpose=PROPOSED_SUMMARY_PURPOSE,
        )
        async with self._session_factory() as session:
            async with session.begin():
                proposal = await session.scalar(
                    select(ResumeSummaryProposal)
                    .where(
                        ResumeSummaryProposal.id == claim.proposal_id,
                        ResumeSummaryProposal.user_id == user_id,
                        ResumeSummaryProposal.resume_id == resume_id,
                    )
                    .with_for_update()
                )
                resume = await session.scalar(
                    select(Resume)
                    .where(Resume.id == resume_id, Resume.user_id == user_id)
                    .with_for_update()
                )
                if (
                    proposal is None
                    or resume is None
                    or proposal.state != ResumeProposalState.PENDING
                    or proposal.claim_id != claim.claim_id
                    or proposal.source_digest != claim.source_digest
                    or resume.artifact_digest != claim.source_digest
                ):
                    raise ProposalClaimLost("proposal claim is stale")
                proposal.state = ResumeProposalState.SUCCEEDED
                proposal.summary_encrypted = encrypted
                proposal.claim_id = None
                proposal.claim_expires_at = None
        return claim.proposal_id

    async def fail_proposal(self, user_id, resume_id, claim, failure_code):
        user_id = internal_user_id(user_id)
        resume_id = _internal_resume_id(resume_id)
        if not isinstance(claim, ProposalClaim):
            raise TypeError("claim must be a ProposalClaim")
        if failure_code not in ("ai_invalid", "ai_timeout", "ai_unavailable"):
            failure_code = "ai_invalid"
        async with self._session_factory() as session:
            async with session.begin():
                proposal = await session.scalar(
                    select(ResumeSummaryProposal)
                    .where(
                        ResumeSummaryProposal.id == claim.proposal_id,
                        ResumeSummaryProposal.user_id == user_id,
                        ResumeSummaryProposal.resume_id == resume_id,
                    )
                    .with_for_update()
                )
                resume = await session.scalar(
                    select(Resume)
                    .where(Resume.id == resume_id, Resume.user_id == user_id)
                    .with_for_update()
                )
                if (
                    proposal is None
                    or resume is None
                    or proposal.state != ResumeProposalState.PENDING
                    or proposal.claim_id != claim.claim_id
                    or proposal.source_digest != claim.source_digest
                    or resume.artifact_digest != claim.source_digest
                ):
                    raise ProposalClaimLost("proposal claim is stale")
                proposal.state = ResumeProposalState.FAILED
                proposal.failure_code = failure_code
                proposal.claim_id = None
                proposal.claim_expires_at = None

    async def load_proposal_summary(self, user_id, resume_id, proposal_id):
        user_id = internal_user_id(user_id)
        resume_id = _internal_resume_id(resume_id)
        proposal_id = _internal_resume_id(proposal_id)
        async with self._session_factory() as session:
            proposal = await session.scalar(
                select(ResumeSummaryProposal).where(
                    ResumeSummaryProposal.id == proposal_id,
                    ResumeSummaryProposal.user_id == user_id,
                    ResumeSummaryProposal.resume_id == resume_id,
                    ResumeSummaryProposal.state == ResumeProposalState.SUCCEEDED,
                )
            )
        if proposal is None or not proposal.summary_encrypted:
            raise SummaryNotConfirmed("model proposal is unavailable")
        try:
            wrapper = json.loads(
                decrypt_bytes(
                    user_id,
                    proposal.summary_encrypted,
                    purpose=PROPOSED_SUMMARY_PURPOSE,
                )
            )
            if not isinstance(wrapper, dict) or set(wrapper) != {"summary"}:
                raise ValueError
            return summary_from_payload(wrapper["summary"])
        except Exception as exc:
            raise SummaryNotConfirmed("model proposal is invalid") from exc

    async def store_proposal(self, user_id, resume_id, summary):
        """Create a succeeded proposal without invoking a model (test/import use)."""

        user_id = internal_user_id(user_id)
        resume_id = _internal_resume_id(resume_id)
        proposal_id = uuid.uuid4()
        async with self._session_factory() as session:
            async with session.begin():
                resume = await session.scalar(
                    select(Resume)
                    .where(Resume.id == resume_id, Resume.user_id == user_id)
                    .with_for_update()
                )
                if resume is None:
                    raise ResumeNotOwned("resume is unavailable for this user")
                session.add(
                    ResumeSummaryProposal(
                        id=proposal_id,
                        user_id=user_id,
                        resume_id=resume_id,
                        source_digest=resume.artifact_digest
                        or hashlib.sha256(b"").hexdigest(),
                        state=ResumeProposalState.SUCCEEDED,
                        summary_encrypted=encrypt_bytes(
                            user_id,
                            _json_bytes({"summary": summary_to_payload(summary)}),
                            purpose=PROPOSED_SUMMARY_PURPOSE,
                        ),
                        model_provider="trusted",
                        model_name="trusted",
                        requested_by_user_id=user_id,
                        idempotency_key_hash=hash_token(str(proposal_id)),
                    )
                )
        return proposal_id

    async def mark_proposal_failed(self, user_id, resume_id, failure_code):
        raise RuntimeError("claim-bound fail_proposal must be used")

    async def confirm_summary(
        self, user_id, resume_id, proposal_id, idempotency_key=None
    ):
        user_id = internal_user_id(user_id)
        resume_id = _internal_resume_id(resume_id)
        proposal_id = _internal_resume_id(proposal_id)
        confirmation_hash = hash_token(
            idempotency_key or "proposal-confirmation:%s" % proposal_id
        )
        async with self._session_factory() as session:
            async with session.begin():
                resume = await session.scalar(
                    select(Resume)
                    .where(
                        Resume.id == resume_id,
                        Resume.user_id == user_id,
                        Resume.archived_at.is_(None),
                    )
                    .with_for_update()
                )
                if resume is None:
                    raise ResumeNotOwned("resume is unavailable for this user")
                version_row = await session.scalar(
                    select(ResumeSummaryVersion).where(
                        ResumeSummaryVersion.resume_id == resume_id,
                        ResumeSummaryVersion.user_id == user_id,
                        ResumeSummaryVersion.confirmation_idempotency_hash
                        == confirmation_hash,
                    )
                )
                if version_row is not None and version_row.proposal_id != proposal_id:
                    raise SummaryNotConfirmed(
                        "confirmation key belongs to another proposal"
                    )
                if version_row is None:
                    proposal = await session.scalar(
                        select(ResumeSummaryProposal)
                        .where(
                            ResumeSummaryProposal.id == proposal_id,
                            ResumeSummaryProposal.user_id == user_id,
                            ResumeSummaryProposal.resume_id == resume_id,
                            ResumeSummaryProposal.state
                            == ResumeProposalState.SUCCEEDED,
                        )
                        .with_for_update()
                    )
                    if proposal is None or not proposal.summary_encrypted:
                        raise SummaryNotConfirmed("model proposal is unavailable")
                    if (
                        resume.artifact_digest is not None
                        and proposal.source_digest != resume.artifact_digest
                    ):
                        raise SummaryNotConfirmed(
                            "model proposal belongs to an older resume source"
                        )
                    proposal_wrapper = json.loads(
                        decrypt_bytes(
                            user_id,
                            proposal.summary_encrypted,
                            purpose=PROPOSED_SUMMARY_PURPOSE,
                        )
                    )
                    summary = summary_from_payload(proposal_wrapper["summary"])
                    number = (
                        await session.scalar(
                            select(
                                func.coalesce(
                                    func.max(ResumeSummaryVersion.version), 0
                                )
                            ).where(
                                ResumeSummaryVersion.resume_id == resume_id,
                                ResumeSummaryVersion.user_id == user_id,
                            )
                        )
                    ) + 1
                    confirmed_at = await session.scalar(select(func.clock_timestamp()))
                    version_row = ResumeSummaryVersion(
                        user_id=user_id,
                        resume_id=resume_id,
                        proposal_id=proposal_id,
                        version=number,
                        source_digest=proposal.source_digest,
                        summary_encrypted=encrypt_bytes(
                            user_id,
                            _json_bytes({"summary": summary_to_payload(summary)}),
                            purpose=CONFIRMED_SUMMARY_PURPOSE,
                        ),
                        confirmed_by_user_id=user_id,
                        confirmation_idempotency_hash=confirmation_hash,
                        confirmed_at=confirmed_at,
                    )
                    session.add(version_row)
                    await session.flush()
                    resume.current_summary_version_id = version_row.id
                    resume.summary_confirmed_at = confirmed_at
                wrapper = json.loads(
                    decrypt_bytes(
                        user_id,
                        version_row.summary_encrypted,
                        purpose=CONFIRMED_SUMMARY_PURPOSE,
                    )
                )
                summary = summary_from_payload(wrapper["summary"])
        return ConfirmedCandidateSummary(
            id=version_row.id,
            user_id=user_id,
            resume_id=resume_id,
            version=version_row.version,
            confirmed_at=version_row.confirmed_at,
            summary=summary,
        )

    async def load_confirmed_summary(self, user_id, resume_id, version_id=None):
        user_id = internal_user_id(user_id)
        resume_id = _internal_resume_id(resume_id)
        version_id = (
            _internal_resume_id(version_id) if version_id is not None else None
        )
        async with self._session_factory() as session:
            resume = await session.scalar(
                select(Resume).where(
                    Resume.id == resume_id,
                    Resume.user_id == user_id,
                    Resume.archived_at.is_(None),
                )
            )
            if resume is None:
                raise ResumeNotOwned("resume is unavailable for this user")
            target_id = version_id or resume.current_summary_version_id
            version_row = (
                await session.scalar(
                    select(ResumeSummaryVersion).where(
                        ResumeSummaryVersion.id == target_id,
                        ResumeSummaryVersion.resume_id == resume_id,
                        ResumeSummaryVersion.user_id == user_id,
                    )
                )
                if target_id
                else None
            )
        if version_row is None:
            raise SummaryNotConfirmed("candidate summary is not confirmed")
        try:
            wrapper = json.loads(
                decrypt_bytes(
                    user_id,
                    version_row.summary_encrypted,
                    purpose=CONFIRMED_SUMMARY_PURPOSE,
                )
            )
            if not isinstance(wrapper, dict) or set(wrapper) != {"summary"}:
                raise ValueError("invalid confirmed summary envelope")
            summary = summary_from_payload(wrapper["summary"])
        except Exception as exc:
            raise SummaryNotConfirmed(
                "confirmed summary cannot be decrypted"
            ) from exc
        return ConfirmedCandidateSummary(
            id=version_row.id,
            user_id=user_id,
            resume_id=resume_id,
            version=version_row.version,
            confirmed_at=version_row.confirmed_at,
            summary=summary,
        )
