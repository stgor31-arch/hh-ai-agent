"""Tenant-owned resume ingestion and immutable confirmed summary contracts.

Plain resume text exists only in bounded process memory.  Durable artifacts,
model proposals, and confirmed summaries are stored in tenant-bound encrypted
envelopes with distinct AAD purposes.
"""

import hashlib
import io
import json
import re
import unicodedata
import uuid
import zlib
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, Optional, Protocol, Tuple
from urllib.parse import urlsplit

from pypdf import PdfReader
from sqlalchemy import func, select

from app.models import Resume
from app.security import decrypt_bytes, encrypt_bytes


MAX_PDF_BYTES = 10 * 1024 * 1024
MAX_PDF_PAGES = 30
MAX_EXTRACTED_TEXT_CHARS = 250_000
MAX_DECODED_STREAM_BYTES = 1024 * 1024
MAX_HH_RESUMES = 100
MAX_RESUME_TITLE_CHARS = 255
MAX_HH_RESUME_TEXT_CHARS = MAX_EXTRACTED_TEXT_CHARS
RESUME_ARTIFACT_PURPOSE = "resume-artifact-v1"
CONFIRMED_SUMMARY_PURPOSE = "resume-confirmed-summary-v1"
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


class SummaryNotConfirmed(ValueError):
    """A confirmed summary is absent or an immutable one would be changed."""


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
    user_id: uuid.UUID
    resume_id: uuid.UUID
    version: int
    confirmed_at: datetime
    summary: CandidateSummary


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


def _reject_oversized_flate_streams(file_bytes: bytes) -> None:
    """Reject obvious compressed-stream bombs before pypdf decodes them.

    The preflight is deliberately conservative.  Other malformed/filter-chain
    inputs remain fail-closed in ``PdfReader``.
    """

    stream_pattern = rb"stream(?:\r\n|\r|\n)(.*?)(?:\r\n|\r|\n)endstream"
    for match in re.finditer(stream_pattern, file_bytes, re.S):
        dictionary_window = file_bytes[max(0, match.start() - 512) : match.start()]
        if b"/FlateDecode" not in dictionary_window:
            continue
        try:
            decompressor = zlib.decompressobj()
            decoded = decompressor.decompress(
                match.group(1), MAX_DECODED_STREAM_BYTES + 1
            )
        except zlib.error as exc:
            raise PDFInvalid("PDF compressed stream is malformed") from exc
        if len(decoded) > MAX_DECODED_STREAM_BYTES or decompressor.unconsumed_tail:
            raise PDFInvalid("PDF compressed stream exceeds the safe limit")


def parse_pdf(file_bytes) -> str:
    """Extract bounded normalized text with explicit page provenance."""

    if not isinstance(file_bytes, bytes):
        raise PDFInvalid("PDF payload must be bytes")
    if len(file_bytes) > MAX_PDF_BYTES:
        raise PDFTooLarge("PDF exceeds the 10 MiB limit")
    if not file_bytes.startswith(b"%PDF-"):
        raise PDFInvalid("PDF signature is missing")
    _reject_oversized_flate_streams(file_bytes)
    try:
        reader = PdfReader(io.BytesIO(file_bytes), strict=True)
        if reader.is_encrypted:
            raise PDFInvalid("encrypted PDFs are not accepted")
        page_count = len(reader.pages)
        if page_count > MAX_PDF_PAGES:
            raise PDFInvalid("PDF exceeds the 30 page limit")
        rendered_pages = []
        total_characters = 0
        for page_number, page in enumerate(reader.pages, 1):
            fragments = []

            def visitor(text, *_args):
                nonlocal total_characters
                if not isinstance(text, str):
                    return
                total_characters += len(text)
                if total_characters > MAX_EXTRACTED_TEXT_CHARS:
                    raise PDFTooLarge("extracted PDF text exceeds the safe limit")
                fragments.append(text)

            page.extract_text(visitor_text=visitor)
            page_text = _normalize_text(
                "".join(fragments), maximum=MAX_EXTRACTED_TEXT_CHARS
            )
            rendered_pages.append("[page:%d]\n%s" % (page_number, page_text))
        extracted = "\n\n".join(rendered_pages)
        return _normalize_text(extracted, maximum=MAX_EXTRACTED_TEXT_CHARS)
    except (PDFInvalid, PDFTooLarge):
        raise
    except Exception as exc:
        raise PDFInvalid("PDF is malformed or cannot be parsed safely") from exc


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
    return {
        "sha256": hashlib.sha256(b"").hexdigest(),
        "source": "hh",
        "text": "",
        "sources": [],
        "proposal_job": {"state": "pending"},
    }


def _validate_artifact(payload: Any) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("resume artifact has an invalid schema")
    if not _SHA256.fullmatch(str(payload.get("sha256", ""))):
        raise ValueError("resume artifact digest is invalid")
    source = payload.get("source")
    if source not in ("hh", "pdf"):
        raise ValueError("resume artifact source is invalid")
    text_value = payload.get("text")
    if not isinstance(text_value, str) or len(text_value) > MAX_EXTRACTED_TEXT_CHARS:
        raise ValueError("resume artifact text is invalid")
    job = payload.get("proposal_job", {"state": "pending"})
    if not isinstance(job, dict) or job.get("state") not in (
        "pending",
        "succeeded",
        "failed",
    ):
        raise ValueError("resume proposal job is invalid")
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

    async def _replace_source(
        self, user_id, resume_id, *, source, source_bytes, text_value
    ):
        user_id = internal_user_id(user_id)
        resume_id = _internal_resume_id(resume_id)
        normalized_text = _normalize_text(
            text_value, maximum=MAX_EXTRACTED_TEXT_CHARS
        )
        source_payload = {
            "kind": source,
            "sha256": hashlib.sha256(source_bytes).hexdigest(),
            "text": normalized_text,
        }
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
                    raise SummaryNotConfirmed(
                        "confirmed summary is immutable; create a new resume version"
                    )
                sources = []
                if resume.encrypted_artifact:
                    previous = _validate_artifact(
                        json.loads(
                            decrypt_bytes(
                                user_id,
                                resume.encrypted_artifact,
                                purpose=RESUME_ARTIFACT_PURPOSE,
                            )
                        )
                    )
                    sources = list(previous.get("sources") or [])
                    if not sources and previous.get("text"):
                        sources = [
                            {
                                "kind": previous["source"],
                                "sha256": previous["sha256"],
                                "text": previous["text"],
                            }
                        ]
                sources = [item for item in sources if item.get("kind") != source]
                sources.append(source_payload)
                combined = "\n\n".join(
                    item["text"] for item in sorted(sources, key=lambda item: item["kind"])
                )
                artifact = {
                    "sha256": (
                        source_payload["sha256"]
                        if len(sources) == 1
                        else hashlib.sha256(combined.encode("utf-8")).hexdigest()
                    ),
                    "source": source if len(sources) == 1 else "hh",
                    "text": combined,
                    "sources": sources,
                    "proposal_job": {"state": "pending"},
                }
                resume.encrypted_artifact = encrypt_bytes(
                    user_id,
                    _json_bytes(artifact),
                    purpose=RESUME_ARTIFACT_PURPOSE,
                )

    async def attach_pdf(
        self, user_id, resume_id, file_bytes, content_type="application/pdf"
    ):
        if content_type != "application/pdf":
            raise PDFInvalid("PDF content type must be application/pdf")
        extracted = parse_pdf(file_bytes)
        await self._replace_source(
            user_id,
            resume_id,
            source="pdf",
            source_bytes=file_bytes,
            text_value=extracted,
        )

    async def store_hh_text(self, user_id, resume_id, text_value):
        """Store adapter-extracted HH text; a PDF is never required."""

        normalized = _normalize_text(text_value, maximum=MAX_HH_RESUME_TEXT_CHARS)
        await self._replace_source(
            user_id,
            resume_id,
            source="hh",
            source_bytes=normalized.encode("utf-8"),
            text_value=normalized,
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
        if not artifact["text"]:
            raise ValueError("resume artifact has no text")
        return artifact["text"]

    async def store_proposal(self, user_id, resume_id, summary):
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

    async def mark_proposal_failed(self, user_id, resume_id, failure_code):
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

    async def confirm_summary(self, user_id, resume_id, proposal_id):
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

    async def load_confirmed_summary(self, user_id, resume_id):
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
            user_id=user_id,
            resume_id=resume_id,
            version=wrapper["version"],
            confirmed_at=resume.summary_confirmed_at,
            summary=summary,
        )
