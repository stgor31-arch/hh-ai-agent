"""Bounded, evidence-only AI jobs for summaries, matching, and letters."""

import asyncio
import html
import ipaddress
import json
import re
import socket
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Dict, Protocol
from urllib.parse import urlsplit

import aiohttp
from sqlalchemy import func, select, update

from app.enums import ResumeProposalState, VacancyState
from app.models import Vacancy
from app.security import encrypt_bytes
from app.services.resumes import (
    CandidateSummary,
    ConfirmedCandidateSummary,
    ProposalAlreadyClaimed,
    ProposalClaim,
    ProposalClaimLost,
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


class AIJobAlreadyClaimed(AIJobError):
    """Another non-expired worker owns the vacancy."""


class AIJobClaimLost(AIJobError):
    """The vacancy changed or the worker claim was superseded."""


class ModelAdapter(Protocol):
    async def generate(self, prompt: str) -> str:
        ...


@dataclass(frozen=True)
class RelevanceResult:
    suitable: bool
    evidence_claims: tuple


@dataclass(frozen=True)
class _VacancyClaim:
    vacancy_id: uuid.UUID
    claim_id: uuid.UUID
    kind: str
    source_state: VacancyState
    summary_version_id: uuid.UUID
    profile_version_id: Any
    vacancy: Vacancy


@dataclass(frozen=True)
class TelegramHTMLLetter:
    """The only representation permitted at a Telegram HTML delivery edge."""

    html: str


def render_letter_for_telegram_html(letter):
    """Convert persisted plain text to the typed Telegram delivery contract."""

    if not isinstance(letter, str):
        raise TypeError("letter must be text")
    return TelegramHTMLLetter(html=html.escape(letter, quote=True))


class OllamaAdapter:
    """Small bounded Ollama transport behind the internal model interface."""

    def __init__(
        self,
        *,
        url: str,
        model: str,
        timeout_seconds: float = 30,
        session_factory=aiohttp.ClientSession,
        allowed_hosts=(),
        allowed_cidrs=(),
    ):
        if not isinstance(url, str):
            raise ValueError("Ollama URL must be HTTP(S)")
        parts = urlsplit(url)
        if (
            parts.scheme not in ("http", "https")
            or parts.path != "/api/generate"
            or parts.query
            or parts.fragment
            or parts.username is not None
            or parts.password is not None
            or parts.hostname is None
        ):
            raise ValueError("Ollama URL must be an exact /api/generate endpoint")
        try:
            port = parts.port or (443 if parts.scheme == "https" else 80)
        except ValueError as exc:
            raise ValueError("Ollama URL port is invalid") from exc
        if isinstance(allowed_hosts, (str, bytes)):
            raise ValueError("allowed_hosts must contain exact host entries")
        allowed = frozenset(str(item).casefold() for item in allowed_hosts)
        try:
            networks = tuple(
                ipaddress.ip_network(str(item), strict=True)
                for item in allowed_cidrs
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("Ollama allowed CIDR is invalid") from exc
        hostname = parts.hostname.casefold()
        explicit = hostname in allowed
        try:
            literal = ipaddress.ip_address(hostname)
        except ValueError:
            literal = None
        if literal is not None:
            forbidden = (
                not literal.is_loopback
                and (
                    literal.is_link_local
                    or literal.is_unspecified
                    or literal.is_multicast
                    or literal.is_reserved
                )
            )
            if forbidden:
                raise ValueError("Ollama IP target is forbidden")
            literal_allowed = literal.is_loopback or explicit or any(
                literal in network for network in networks
            )
        else:
            literal_allowed = False
        if (
            literal is None
            and hostname != "localhost"
            and not explicit
        ) or (literal is not None and not literal_allowed):
            raise ValueError("Ollama host is not allowlisted")
        if not isinstance(model, str) or not model.strip() or len(model) > 200:
            raise ValueError("Ollama model name is invalid")
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or not 1 <= timeout_seconds <= 60
        ):
            raise ValueError("Ollama timeout must be between 1 and 60 seconds")
        self._url = url
        self._hostname = hostname
        self._port = port
        self._explicit_host = explicit
        self._literal = literal
        self._allowed_networks = networks
        self._model = model.strip()
        self._timeout_seconds = float(timeout_seconds)
        self._session_factory = session_factory

    async def _pinned_connector(self):
        loop = asyncio.get_running_loop()
        addresses = await loop.getaddrinfo(
            self._hostname,
            self._port,
            type=socket.SOCK_STREAM,
        )
        ips = []
        for family, _socktype, _proto, _canonname, sockaddr in addresses:
            ip = ipaddress.ip_address(sockaddr[0])
            forbidden = (
                not ip.is_loopback
                and (
                    ip.is_link_local
                    or ip.is_unspecified
                    or ip.is_multicast
                    or ip.is_reserved
                )
            )
            if forbidden:
                raise AIModelUnavailable("Ollama DNS target is forbidden")
            if self._hostname == "localhost" and not ip.is_loopback:
                raise AIModelUnavailable("Ollama localhost DNS target is poisoned")
            allowed = ip.is_loopback or any(
                ip in network for network in self._allowed_networks
            )
            if (
                self._literal is not None
                and self._explicit_host
                and ip == self._literal
            ):
                allowed = True
            if not allowed:
                raise AIModelUnavailable("Ollama DNS target is not allowed")
            value = str(ip)
            if (family, value) not in ips:
                ips.append((family, value))
        if not ips:
            raise AIModelUnavailable("Ollama host did not resolve")

        class PinnedResolver(aiohttp.abc.AbstractResolver):
            async def resolve(self, host, port=0, family=socket.AF_INET):
                return [
                    {
                        "hostname": host,
                        "host": value,
                        "port": port,
                        "family": item_family,
                        "proto": 0,
                        "flags": 0,
                    }
                    for item_family, value in ips
                ]

            async def close(self):
                return None

        return aiohttp.TCPConnector(resolver=PinnedResolver())

    async def generate(self, prompt: str) -> str:
        encoded = prompt.encode("utf-8") if isinstance(prompt, str) else b""
        if not encoded or len(encoded) > MAX_MODEL_PROMPT_BYTES:
            raise AIModelInvalid("model prompt exceeds the safe limit")
        timeout = aiohttp.ClientTimeout(total=self._timeout_seconds)
        try:
            connector = await self._pinned_connector()
            async with self._session_factory(
                timeout=timeout, connector=connector
            ) as session:
                async with session.post(
                    self._url,
                    json={
                        "model": self._model,
                        "prompt": prompt,
                        "stream": False,
                        "format": "json",
                    },
                    allow_redirects=False,
                ) as response:
                    if 300 <= response.status < 400:
                        raise AIModelUnavailable("model redirects are disabled")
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


def _validate_summary_against_source(summary: CandidateSummary, artifact):
    validate_candidate_summary(summary)
    for fragment in summary.evidence_fragments:
        if fragment.source == "hh":
            hh = artifact.get("hh")
            if (
                hh is None
                or fragment.page is not None
                or fragment.text.casefold() not in hh["text"].casefold()
            ):
                raise AIModelInvalid("model HH evidence is absent from the HH source")
        else:
            pdf = artifact.get("pdf")
            page = (
                pdf["pages"][fragment.page - 1]
                if pdf is not None
                and fragment.page is not None
                and fragment.page <= len(pdf["pages"])
                else None
            )
            if (
                page is None
                or page["page"] != fragment.page
                or fragment.text.casefold() not in page["text"].casefold()
            ):
                raise AIModelInvalid(
                    "model PDF evidence is absent from the declared PDF page"
                )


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

    async def _claim_vacancy(self, user_id, vacancy_id, kind, summary):
        vacancy_id = _internal_uuid(vacancy_id, "vacancy_id")
        claim_id = uuid.uuid4()
        async with self._session_factory() as session:
            async with session.begin():
                now = await session.scalar(select(func.clock_timestamp()))
                vacancy = await session.scalar(
                    select(Vacancy)
                    .where(Vacancy.id == vacancy_id, Vacancy.user_id == user_id)
                    .with_for_update()
                )
                if vacancy is None:
                    raise CrossTenantAIJob("vacancy is unavailable for this user")
                if (
                    vacancy.resume_id != summary.resume_id
                    or vacancy.confirmed_summary_version_id != summary.id
                ):
                    raise CrossTenantAIJob(
                        "vacancy does not reference this confirmed summary version"
                    )
                if vacancy.state != VacancyState.FOUND:
                    raise AIJobClaimLost("vacancy is no longer claimable")
                if (
                    vacancy.ai_claim_id is not None
                    and vacancy.ai_claim_expires_at > now
                ):
                    raise AIJobAlreadyClaimed("vacancy already has an active worker")
                vacancy.ai_claim_id = claim_id
                vacancy.ai_claim_kind = kind
                vacancy.ai_claim_source_state = VacancyState.FOUND.value
                vacancy.ai_claim_expires_at = now + timedelta(seconds=120)
                vacancy.ai_claim_summary_version_id = summary.id
                vacancy.ai_claim_profile_version_id = vacancy.profile_version_id
                await session.flush()
                return _VacancyClaim(
                    vacancy_id=vacancy.id,
                    claim_id=claim_id,
                    kind=kind,
                    source_state=VacancyState.FOUND,
                    summary_version_id=summary.id,
                    profile_version_id=vacancy.profile_version_id,
                    vacancy=vacancy,
                )

    @staticmethod
    def _claim_where(user_id, claim):
        return (
            Vacancy.id == claim.vacancy_id,
            Vacancy.user_id == user_id,
            Vacancy.ai_claim_id == claim.claim_id,
            Vacancy.ai_claim_kind == claim.kind,
            Vacancy.ai_claim_source_state == claim.source_state.value,
            Vacancy.ai_claim_summary_version_id == claim.summary_version_id,
            Vacancy.ai_claim_profile_version_id.is_not_distinct_from(
                claim.profile_version_id
            ),
            Vacancy.confirmed_summary_version_id == claim.summary_version_id,
            Vacancy.profile_version_id.is_not_distinct_from(
                claim.profile_version_id
            ),
            Vacancy.state == claim.source_state,
            Vacancy.ai_claim_expires_at > func.clock_timestamp(),
        )

    async def _complete_vacancy(
        self, user_id, claim, *, state, evaluation=None, letter=None
    ):
        values = {
            "ai_claim_id": None,
            "ai_claim_kind": None,
            "ai_claim_source_state": None,
            "ai_claim_expires_at": None,
            "ai_claim_summary_version_id": None,
            "ai_claim_profile_version_id": None,
            "state": state,
            "failure_code": None,
            "terminal_failure_at": None,
        }
        if evaluation is not None:
            values["evaluation_encrypted"] = evaluation
        if letter is not None:
            values["letter_text_encrypted"] = letter
        async with self._session_factory() as session:
            async with session.begin():
                result = await session.execute(
                    update(Vacancy)
                    .where(*self._claim_where(user_id, claim))
                    .values(**values)
                    .execution_options(synchronize_session=False)
                )
                if result.rowcount != 1:
                    raise AIJobClaimLost("vacancy AI claim is stale")

    async def _fail_vacancy(self, user_id, claim, failure_code):
        async with self._session_factory() as session:
            async with session.begin():
                result = await session.execute(
                    update(Vacancy)
                    .where(*self._claim_where(user_id, claim))
                    .values(
                        ai_claim_id=None,
                        ai_claim_kind=None,
                        ai_claim_source_state=None,
                        ai_claim_expires_at=None,
                        ai_claim_summary_version_id=None,
                        ai_claim_profile_version_id=None,
                        state=VacancyState.FAILED,
                        failure_code=failure_code,
                        terminal_failure_at=func.clock_timestamp(),
                    )
                    .execution_options(synchronize_session=False)
                )
                if result.rowcount != 1:
                    raise AIJobClaimLost("vacancy AI claim is stale")

    async def propose_summary(
        self, user_id, resume_id, *, idempotency_key=None
    ) -> CandidateSummary:
        user_id = internal_user_id(user_id)
        resume_id = _internal_uuid(resume_id, "resume_id")
        try:
            claim = await self._resume_service.begin_proposal(
                user_id,
                resume_id,
                idempotency_key=idempotency_key or str(uuid.uuid4()),
                model_provider=type(self._model).__name__,
                model_name=getattr(self._model, "_model", type(self._model).__name__),
            )
        except ProposalAlreadyClaimed as exc:
            raise AIJobAlreadyClaimed(str(exc)) from exc
        if not isinstance(claim, ProposalClaim):
            if claim.state == ResumeProposalState.SUCCEEDED:
                return await self._resume_service.load_proposal_summary(
                    user_id, resume_id, claim.id
                )
            if claim.failure_code == "ai_timeout":
                raise AIModelTimeout("previous idempotent proposal timed out")
            if claim.failure_code == "ai_unavailable":
                raise AIModelUnavailable(
                    "previous idempotent proposal was unavailable"
                )
            raise AIModelInvalid("previous idempotent proposal failed")
        artifact = claim.artifact
        source_text = json.dumps(
            artifact,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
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
                _validate_summary_against_source(summary, artifact)
            except (TypeError, ValueError) as exc:
                raise AIModelInvalid("candidate summary is invalid") from exc
            try:
                await self._resume_service.complete_proposal(
                    user_id, resume_id, claim, summary
                )
            except ProposalClaimLost as stale:
                raise AIJobClaimLost("proposal AI claim is stale") from stale
            return summary
        except AIJobError as exc:
            failure_code = (
                "ai_timeout"
                if isinstance(exc, AIModelTimeout)
                else "ai_unavailable"
                if isinstance(exc, AIModelUnavailable)
                else "ai_invalid"
            )
            try:
                await self._resume_service.fail_proposal(
                    user_id, resume_id, claim, failure_code
                )
            except ProposalClaimLost as stale:
                raise AIJobClaimLost("proposal AI claim is stale") from stale
            raise

    @staticmethod
    def _require_confirmed(summary):
        if not isinstance(summary, ConfirmedCandidateSummary):
            raise TypeError("letter generation requires a confirmed summary")
        summary_id = _internal_uuid(summary.id, "summary_version_id")
        user_id = internal_user_id(summary.user_id)
        resume_id = _internal_uuid(summary.resume_id, "resume_id")
        if (
            isinstance(summary.version, bool)
            or not isinstance(summary.version, int)
            or summary.version < 1
        ):
            raise ValueError("confirmed summary version is invalid")
        validate_candidate_summary(summary.summary)
        return user_id, resume_id, summary_id

    async def _durable_confirmed(self, summary):
        user_id, resume_id, summary_id = self._require_confirmed(summary)
        try:
            durable = await self._resume_service.load_confirmed_summary(
                user_id, resume_id, version_id=summary_id
            )
        except (ResumeNotOwned, SummaryNotConfirmed, ValueError) as exc:
            raise CrossTenantAIJob(
                "confirmed summary is unavailable for this user"
            ) from exc
        if (
            durable.id != summary.id
            or durable.version != summary.version
            or durable.summary != summary.summary
        ):
            raise CrossTenantAIJob(
                "provided summary is not the immutable confirmed version"
            )
        return durable

    async def generate_letter(self, summary, vacancy) -> str:
        summary = await self._durable_confirmed(summary)
        user_id, resume_id = summary.user_id, summary.resume_id
        vacancy_id = _internal_uuid(
            vacancy.id if isinstance(vacancy, Vacancy) else vacancy,
            "vacancy_id",
        )
        claim = await self._claim_vacancy(
            user_id, vacancy_id, "letter", summary
        )
        owned = claim.vacancy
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
            await self._fail_vacancy(user_id, claim, failure_code)
            raise
        encrypted = encrypt_bytes(
            user_id,
            letter.encode("utf-8"),
            purpose=VACANCY_LETTER_PURPOSE,
        )
        await self._complete_vacancy(
            user_id, claim, state=VacancyState.PREPARED, letter=encrypted
        )
        return letter

    async def evaluate_relevance(self, summary, vacancy) -> RelevanceResult:
        """Evaluate only against the persisted immutable confirmed version."""

        summary = await self._durable_confirmed(summary)
        user_id, resume_id = summary.user_id, summary.resume_id
        vacancy_id = _internal_uuid(
            vacancy.id if isinstance(vacancy, Vacancy) else vacancy,
            "vacancy_id",
        )
        claim = await self._claim_vacancy(
            user_id, vacancy_id, "relevance", summary
        )
        owned = claim.vacancy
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
            await self._fail_vacancy(user_id, claim, failure_code)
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
        await self._complete_vacancy(
            user_id,
            claim,
            state=VacancyState.FOUND if result.suitable else VacancyState.FILTERED,
            evaluation=encrypted,
        )
        return result
