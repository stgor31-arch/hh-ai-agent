"""Bounded, evidence-only AI jobs for summaries, matching, and letters."""

import asyncio
import json
import re
import unicodedata
import uuid
from dataclasses import dataclass
from typing import Any, Dict, Protocol

import aiohttp
from sqlalchemy import func, select

from app.enums import VacancyState
from app.models import Vacancy
from app.security import encrypt_bytes
from app.services.resumes import (
    CandidateSummary,
    ConfirmedCandidateSummary,
    ResumeNotOwned,
    ResumeService,
    SummaryNotConfirmed,
    internal_user_id,
    summary_from_payload,
    summary_to_payload,
    validate_candidate_summary,
)


MAX_MODEL_PROMPT_BYTES = 300_000
MAX_MODEL_RESPONSE_BYTES = 256_000
MAX_LETTER_CHARS = 3_000
VACANCY_LETTER_PURPOSE = "vacancy-letter-v1"
VACANCY_EVALUATION_PURPOSE = "vacancy-evaluation-v1"
_CLAIM_GROUPS = (
    "roles",
    "employers",
    "skills",
    "achievements",
    "languages",
    "preferences",
)


class AIJobError(RuntimeError):
    """An AI job failed closed."""


class AIModelInvalid(AIJobError, ValueError):
    """The model returned oversized, malformed, or schema-invalid output."""


class AIModelTimeout(AIJobError, TimeoutError):
    """The model exceeded the bounded request deadline."""


class AIModelUnavailable(AIJobError):
    """The inference service could not be reached safely."""


class CrossTenantAIJob(AIJobError, LookupError):
    """A tenant tried to use another tenant's durable object."""


class UngroundedLetter(AIJobError, ValueError):
    """A requested letter claim is absent from confirmed evidence."""


class ModelAdapter(Protocol):
    async def generate(self, prompt: str) -> str:
        ...


@dataclass(frozen=True)
class RelevanceResult:
    suitable: bool
    evidence_claims: tuple


class OllamaAdapter:
    """Small bounded Ollama transport behind the internal model interface."""

    def __init__(
        self,
        *,
        url: str,
        model: str,
        timeout_seconds: float = 30,
        session_factory=aiohttp.ClientSession,
    ):
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            raise ValueError("Ollama URL must be HTTP(S)")
        if not isinstance(model, str) or not model.strip() or len(model) > 200:
            raise ValueError("Ollama model name is invalid")
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or not 1 <= timeout_seconds <= 60
        ):
            raise ValueError("Ollama timeout must be between 1 and 60 seconds")
        self._url = url
        self._model = model.strip()
        self._timeout_seconds = float(timeout_seconds)
        self._session_factory = session_factory

    async def generate(self, prompt: str) -> str:
        encoded = prompt.encode("utf-8") if isinstance(prompt, str) else b""
        if not encoded or len(encoded) > MAX_MODEL_PROMPT_BYTES:
            raise AIModelInvalid("model prompt exceeds the safe limit")
        timeout = aiohttp.ClientTimeout(total=self._timeout_seconds)
        try:
            async with self._session_factory(timeout=timeout) as session:
                async with session.post(
                    self._url,
                    json={
                        "model": self._model,
                        "prompt": prompt,
                        "stream": False,
                        "format": "json",
                    },
                ) as response:
                    response.raise_for_status()
                    content_length = response.content_length
                    if (
                        content_length is not None
                        and content_length > MAX_MODEL_RESPONSE_BYTES
                    ):
                        raise AIModelInvalid("model response exceeds the safe limit")
                    chunks = []
                    total = 0
                    async for chunk in response.content.iter_chunked(16_384):
                        total += len(chunk)
                        if total > MAX_MODEL_RESPONSE_BYTES:
                            raise AIModelInvalid(
                                "model response exceeds the safe limit"
                            )
                        chunks.append(chunk)
            wrapper = json.loads(b"".join(chunks).decode("utf-8"))
            if not isinstance(wrapper, dict):
                raise ValueError("Ollama response must be an object")
            raw = wrapper.get("response")
            if not isinstance(raw, str) or not raw.strip():
                raise ValueError("Ollama response text is missing")
            if len(raw.encode("utf-8")) > MAX_MODEL_RESPONSE_BYTES:
                raise AIModelInvalid("model response exceeds the safe limit")
            return raw.strip()
        except AIJobError:
            raise
        except asyncio.TimeoutError as exc:
            raise AIModelTimeout("model request timed out") from exc
        except (aiohttp.ClientError, OSError) as exc:
            raise AIModelUnavailable("model service is unavailable") from exc
        except (UnicodeDecodeError, ValueError, TypeError, json.JSONDecodeError) as exc:
            raise AIModelInvalid("model transport response is invalid") from exc


def _internal_uuid(value, label):
    try:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(value)
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError("%s must be a valid internal UUID" % label) from exc


def _safe_text(value, *, maximum):
    if not isinstance(value, str):
        return ""
    normalized = unicodedata.normalize("NFKC", value)
    normalized = "".join(
        character
        for character in normalized
        if character in "\n\t"
        or unicodedata.category(character) not in ("Cc", "Cf", "Cs")
    )
    normalized = re.sub(r"\s+", " ", normalized).strip()
    return normalized[:maximum]


def _strict_json(raw: str, *, expected_keys) -> Dict[str, Any]:
    if not isinstance(raw, str) or not raw.strip():
        raise AIModelInvalid("model response is empty")
    if len(raw.encode("utf-8")) > MAX_MODEL_RESPONSE_BYTES:
        raise AIModelInvalid("model response exceeds the safe limit")
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise AIModelInvalid("model response is not strict JSON") from exc
    if not isinstance(payload, dict) or set(payload) != set(expected_keys):
        raise AIModelInvalid("model response has an invalid schema")
    return payload


def _all_confirmed_claims(summary: CandidateSummary):
    for group_name in _CLAIM_GROUPS:
        for claim in getattr(summary, group_name):
            yield claim


def _validate_summary_against_source(summary: CandidateSummary, source_text: str):
    validate_candidate_summary(summary)
    for fragment in summary.evidence_fragments:
        if fragment.text.casefold() not in source_text.casefold():
            raise AIModelInvalid("model evidence is absent from the resume source")
        if fragment.page is not None:
            marker = "[page:%d]" % fragment.page
            marker_start = source_text.find(marker)
            if marker_start < 0:
                raise AIModelInvalid("model PDF evidence has invalid page provenance")
            next_marker = source_text.find("[page:", marker_start + len(marker))
            page_text = source_text[
                marker_start : next_marker if next_marker >= 0 else len(source_text)
            ]
            if fragment.text.casefold() not in page_text.casefold():
                raise AIModelInvalid("model PDF evidence is on a different page")


def _validate_selected_claims(claims, summary: CandidateSummary):
    if not isinstance(claims, list) or not 1 <= len(claims) <= 3:
        raise AIModelInvalid("AI result must contain one to three claims")
    confirmed = {
        (claim.text, claim.evidence_ids): claim
        for claim in _all_confirmed_claims(summary)
    }
    selected = []
    seen = set()
    for item in claims:
        if not isinstance(item, dict) or set(item) != {"text", "evidence_ids"}:
            raise AIModelInvalid("letter claim has an invalid schema")
        evidence_ids = item["evidence_ids"]
        if (
            not isinstance(item["text"], str)
            or not isinstance(evidence_ids, list)
            or not evidence_ids
            or any(not isinstance(value, str) for value in evidence_ids)
        ):
            raise AIModelInvalid("letter claim has invalid values")
        key = (_safe_text(item["text"], maximum=1_000), tuple(evidence_ids))
        if key not in confirmed:
            raise UngroundedLetter(
                "letter claim is absent from the confirmed candidate summary"
            )
        if key in seen:
            raise AIModelInvalid("letter claims must be unique")
        seen.add(key)
        selected.append(confirmed[key])
    return selected


def _parse_letter_claims(raw: str, summary: CandidateSummary):
    payload = _strict_json(raw, expected_keys={"claims"})
    return _validate_selected_claims(payload["claims"], summary)


def _is_russian_text(value: str) -> bool:
    letters = [character for character in value if character.isalpha()]
    cyrillic = [
        character
        for character in letters
        if "А" <= character.upper() <= "Я" or character.upper() == "Ё"
    ]
    return len(cyrillic) >= 20 and len(cyrillic) * 2 >= len(letters)


def _render_letter(vacancy: Vacancy, claims) -> str:
    title = _safe_text(vacancy.title or "вакансия", maximum=255)
    employer = _safe_text(vacancy.employer_name or "вашей компании", maximum=255)
    factual_text = " ".join(claim.text for claim in claims)
    letter = (
        "Здравствуйте! Меня заинтересовала вакансия «%s» в компании %s. "
        "Мой релевантный опыт: %s "
        "Буду рад обсудить, как этот опыт может быть полезен вашей команде."
        % (title, employer, factual_text)
    )
    if len(letter) > MAX_LETTER_CHARS or not _is_russian_text(letter):
        raise AIModelInvalid("rendered letter is not bounded Russian text")
    # The only candidate facts in the rendered text are exact confirmed claims.
    if any(claim.text not in letter for claim in claims):
        raise UngroundedLetter("rendered letter lost confirmed evidence")
    return letter


class AIJobService:
    """Run AI jobs without a cross-user cache and fail durable work closed."""

    def __init__(
        self,
        session_factory,
        model: ModelAdapter,
        *,
        resume_service=None,
        timeout_seconds: float = 35,
    ):
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or not 1 <= timeout_seconds <= 60
        ):
            raise ValueError("AI job timeout must be between 1 and 60 seconds")
        self._session_factory = session_factory
        self._model = model
        self._resume_service = resume_service or ResumeService(session_factory)
        self._timeout_seconds = float(timeout_seconds)

    async def _generate(self, prompt: str) -> str:
        if len(prompt.encode("utf-8")) > MAX_MODEL_PROMPT_BYTES:
            raise AIModelInvalid("model prompt exceeds the safe limit")
        try:
            return await asyncio.wait_for(
                self._model.generate(prompt), timeout=self._timeout_seconds
            )
        except AIJobError:
            raise
        except asyncio.TimeoutError as exc:
            raise AIModelTimeout("model request timed out") from exc
        except (aiohttp.ClientError, OSError) as exc:
            raise AIModelUnavailable("model service is unavailable") from exc
        except Exception as exc:
            raise AIModelInvalid("model adapter failed") from exc

    async def propose_summary(self, user_id, resume_id) -> CandidateSummary:
        user_id = internal_user_id(user_id)
        resume_id = _internal_uuid(resume_id, "resume_id")
        source_text = await self._resume_service.load_source_text(
            user_id, resume_id
        )
        prompt = (
            "Сформируй только JSON-объект без Markdown. Верхние поля строго: "
            "roles, employers, skills, achievements, languages, preferences, "
            "evidence_fragments. Каждый факт: "
            '{"text":"точный фрагмент источника","evidence_ids":["id"]}. '
            "Каждый evidence fragment: "
            '{"evidence_id":"id","text":"точная цитата",'
            '"source":"hh|pdf","page":null|1..30}. '
            "Не делай выводов из порядка layout-текста. Сохраняй даты, единицы "
            "и проценты буквально.\nИСТОЧНИК:\n%s" % source_text
        )
        try:
            raw = await self._generate(prompt)
            payload = _strict_json(raw, expected_keys={
                "roles",
                "employers",
                "skills",
                "achievements",
                "languages",
                "preferences",
                "evidence_fragments",
            })
            try:
                summary = summary_from_payload(payload)
                _validate_summary_against_source(summary, source_text)
            except (TypeError, ValueError) as exc:
                raise AIModelInvalid("candidate summary is invalid") from exc
            await self._resume_service.store_proposal(
                user_id, resume_id, summary
            )
            return summary
        except AIJobError as exc:
            failure_code = (
                "ai_timeout"
                if isinstance(exc, AIModelTimeout)
                else "ai_unavailable"
                if isinstance(exc, AIModelUnavailable)
                else "ai_invalid"
            )
            await self._resume_service.mark_proposal_failed(
                user_id, resume_id, failure_code
            )
            raise

    @staticmethod
    def _require_confirmed(summary):
        if not isinstance(summary, ConfirmedCandidateSummary):
            raise TypeError("letter generation requires a confirmed summary")
        user_id = internal_user_id(summary.user_id)
        resume_id = _internal_uuid(summary.resume_id, "resume_id")
        if (
            isinstance(summary.version, bool)
            or not isinstance(summary.version, int)
            or summary.version < 1
        ):
            raise ValueError("confirmed summary version is invalid")
        validate_candidate_summary(summary.summary)
        return user_id, resume_id

    async def _durable_confirmed(self, summary):
        user_id, resume_id = self._require_confirmed(summary)
        try:
            durable = await self._resume_service.load_confirmed_summary(
                user_id, resume_id
            )
        except (ResumeNotOwned, SummaryNotConfirmed, ValueError) as exc:
            raise CrossTenantAIJob(
                "confirmed summary is unavailable for this user"
            ) from exc
        if (
            durable.version != summary.version
            or durable.summary != summary.summary
        ):
            raise CrossTenantAIJob(
                "provided summary is not the immutable confirmed version"
            )
        return durable

    async def _owned_vacancy(self, user_id, vacancy_id, *, lock=False):
        vacancy_id = _internal_uuid(vacancy_id, "vacancy_id")
        statement = select(Vacancy).where(
            Vacancy.id == vacancy_id, Vacancy.user_id == user_id
        )
        if lock:
            statement = statement.with_for_update()
        async with self._session_factory() as session:
            vacancy = await session.scalar(statement)
        if vacancy is None:
            raise CrossTenantAIJob("vacancy is unavailable for this user")
        return vacancy

    async def _mark_vacancy_failed(self, user_id, vacancy_id, failure_code):
        async with self._session_factory() as session:
            async with session.begin():
                vacancy = await session.scalar(
                    select(Vacancy)
                    .where(
                        Vacancy.id == vacancy_id,
                        Vacancy.user_id == user_id,
                    )
                    .with_for_update()
                )
                if vacancy is None:
                    raise CrossTenantAIJob("vacancy is unavailable for this user")
                vacancy.state = VacancyState.FAILED
                vacancy.failure_code = failure_code
                vacancy.terminal_failure_at = await session.scalar(
                    select(func.clock_timestamp())
                )
                vacancy.letter_text_encrypted = None
                vacancy.evaluation_encrypted = None

    async def generate_letter(self, summary, vacancy) -> str:
        summary = await self._durable_confirmed(summary)
        user_id, resume_id = summary.user_id, summary.resume_id
        vacancy_id = _internal_uuid(
            vacancy.id if isinstance(vacancy, Vacancy) else vacancy,
            "vacancy_id",
        )
        owned = await self._owned_vacancy(user_id, vacancy_id)
        if owned.resume_id != resume_id:
            raise CrossTenantAIJob("vacancy resume does not match confirmed summary")
        prompt_payload = {
            "vacancy": {
                "title": _safe_text(owned.title or "", maximum=255),
                "employer": _safe_text(
                    owned.employer_name or "", maximum=255
                ),
            },
            "confirmed_summary_version": summary.version,
            "confirmed_summary": summary_to_payload(summary.summary),
        }
        prompt = (
            "Выбери 1-3 наиболее релевантных подтвержденных факта. "
            "Верни строго JSON без дополнительных полей: "
            '{"claims":[{"text":"точный confirmed text",'
            '"evidence_ids":["точные confirmed ids"]}]}. '
            "Нельзя перефразировать или добавлять факты.\n"
            + json.dumps(
                prompt_payload,
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
                sort_keys=True,
            )
        )
        try:
            raw = await self._generate(prompt)
            claims = _parse_letter_claims(raw, summary.summary)
            letter = _render_letter(owned, claims)
        except AIJobError as exc:
            failure_code = (
                "ai_timeout"
                if isinstance(exc, AIModelTimeout)
                else "ai_unavailable"
                if isinstance(exc, AIModelUnavailable)
                else "ai_ungrounded"
                if isinstance(exc, UngroundedLetter)
                else "ai_invalid"
            )
            await self._mark_vacancy_failed(user_id, vacancy_id, failure_code)
            raise
        encrypted = encrypt_bytes(
            user_id,
            letter.encode("utf-8"),
            purpose=VACANCY_LETTER_PURPOSE,
        )
        async with self._session_factory() as session:
            async with session.begin():
                durable = await session.scalar(
                    select(Vacancy)
                    .where(
                        Vacancy.id == vacancy_id,
                        Vacancy.user_id == user_id,
                        Vacancy.resume_id == resume_id,
                    )
                    .with_for_update()
                )
                if durable is None:
                    raise CrossTenantAIJob(
                        "vacancy is unavailable for this confirmed summary"
                    )
                durable.letter_text_encrypted = encrypted
                durable.state = VacancyState.PREPARED
                durable.failure_code = None
                durable.terminal_failure_at = None
        return letter

    async def evaluate_relevance(self, summary, vacancy) -> RelevanceResult:
        """Evaluate only against the persisted immutable confirmed version."""

        summary = await self._durable_confirmed(summary)
        user_id, resume_id = summary.user_id, summary.resume_id
        vacancy_id = _internal_uuid(
            vacancy.id if isinstance(vacancy, Vacancy) else vacancy,
            "vacancy_id",
        )
        owned = await self._owned_vacancy(user_id, vacancy_id)
        if owned.resume_id != resume_id:
            raise CrossTenantAIJob("vacancy resume does not match confirmed summary")
        prompt_payload = {
            "vacancy": {
                "title": _safe_text(owned.title or "", maximum=255),
                "employer": _safe_text(
                    owned.employer_name or "", maximum=255
                ),
            },
            "confirmed_summary_version": summary.version,
            "confirmed_summary": summary_to_payload(summary.summary),
        }
        prompt = (
            "Оцени релевантность вакансии подтвержденному профилю. "
            "Верни строго JSON без дополнительных полей: "
            '{"suitable":true,"claims":[{"text":"точный confirmed text",'
            '"evidence_ids":["точные confirmed ids"]}]}. '
            "Нельзя перефразировать или добавлять факты.\n"
            + json.dumps(
                prompt_payload,
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
                sort_keys=True,
            )
        )
        try:
            raw = await self._generate(prompt)
            payload = _strict_json(
                raw, expected_keys={"suitable", "claims"}
            )
            if type(payload["suitable"]) is not bool:
                raise AIModelInvalid("relevance suitable must be boolean")
            claims = _validate_selected_claims(
                payload["claims"], summary.summary
            )
        except AIJobError as exc:
            failure_code = (
                "ai_timeout"
                if isinstance(exc, AIModelTimeout)
                else "ai_unavailable"
                if isinstance(exc, AIModelUnavailable)
                else "ai_ungrounded"
                if isinstance(exc, UngroundedLetter)
                else "ai_invalid"
            )
            await self._mark_vacancy_failed(user_id, vacancy_id, failure_code)
            raise
        result = RelevanceResult(
            suitable=payload["suitable"],
            evidence_claims=tuple(claim.text for claim in claims),
        )
        encrypted = encrypt_bytes(
            user_id,
            json.dumps(
                {
                    "evidence_claims": list(result.evidence_claims),
                    "suitable": result.suitable,
                    "summary_version": summary.version,
                },
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
                sort_keys=True,
            ).encode("utf-8"),
            purpose=VACANCY_EVALUATION_PURPOSE,
        )
        async with self._session_factory() as session:
            async with session.begin():
                durable = await session.scalar(
                    select(Vacancy)
                    .where(
                        Vacancy.id == vacancy_id,
                        Vacancy.user_id == user_id,
                        Vacancy.resume_id == resume_id,
                    )
                    .with_for_update()
                )
                if durable is None:
                    raise CrossTenantAIJob(
                        "vacancy is unavailable for this confirmed summary"
                    )
                durable.evaluation_encrypted = encrypted
                durable.state = (
                    VacancyState.FOUND
                    if result.suitable
                    else VacancyState.FILTERED
                )
                durable.failure_code = None
                durable.terminal_failure_at = None
        return result
