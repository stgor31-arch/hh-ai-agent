"""Tenant-isolated HH browser authorization and encrypted session persistence."""

import asyncio
import json
import logging
import re
import secrets
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Dict, Protocol
from urllib.parse import urlsplit
from urllib.parse import quote

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import DBAPIError

from app.enums import HHAccountState, HHAuthorizationStatus, UserState
from app.hh_auth_markers import (
    ACCOUNT_IDENTITY_ATTRIBUTES,
    AUTHENTICATED_ACCOUNT_SELECTORS,
    AUTHENTICATED_RESUME_SELECTORS,
    CAPTCHA_SELECTORS,
)
from app.models import (
    AuditEvent,
    HHAccount,
    HHAuthorizationSession,
    HHLoginToken,
    SearchProfile,
    TrialIdentity,
    User,
)
from app.security import (
    canonical_https_origin,
    decrypt_bytes,
    encrypt_bytes,
    hh_account_identity_fingerprints,
    hash_token,
)
from app.services.advisory_locks import (
    external_user_lock_key,
    hold_identity_quarantine_boundary,
    hold_user_external_boundary,
)
from app.services.hh_display import (
    DisplayOrchestrator,
    DisplaySessionHandle,
    DisplaySessionRequest,
    DisplaySnapshot,
)


LOGIN_TOKEN_TTL = timedelta(minutes=15)
MAX_STORAGE_STATE_BYTES = 1024 * 1024
HH_HOME_URL = "https://hh.ru/"
HH_STORAGE_PURPOSE = "hh-storage-state-v1"
_GLOBAL_AUTH_LOCK = 0x484841555448
_QUARANTINE_ATTEMPTS = 3
_RETRYABLE_TRANSACTION_SQLSTATES = frozenset(("40001", "40P01"))
_LOGGER = logging.getLogger(__name__)

HH_AUTH_ALLOWED_USER_STATES = (
    UserState.HH_PENDING,
    UserState.RESUME_PENDING,
    UserState.PROFILE_PENDING,
    UserState.READY,
)


class LoginTokenUnavailable(Exception):
    """The one-time login token is missing, expired, or already consumed."""


class HHAuthenticationIncomplete(Exception):
    """HH did not expose positive evidence of an authenticated applicant."""


class HHCaptchaRequired(HHAuthenticationIncomplete):
    """HH displayed an explicit CAPTCHA that the service must not bypass."""


class _HHIdentityConflictDetected(HHAuthenticationIncomplete):
    """Hash-only signal that must cross the rolled-back auth transaction."""

    def __init__(self, user_id, candidate_pairs):
        super().__init__("manual identity review is required")
        self.user_id = user_id
        self.candidate_pairs = tuple(sorted(candidate_pairs))


class _HHIdentityQuarantineRetry(RuntimeError):
    """The candidate owner set changed before quarantine locks were complete."""


class HHSessionStateInvalid(ValueError):
    """A Playwright storage-state payload is malformed or unreasonably large."""

    def __init__(
        self,
        message,
        *,
        expected_generation=None,
        expected_ciphertext_hash=None,
    ):
        super().__init__(message)
        self.expected_generation = expected_generation
        self.expected_ciphertext_hash = expected_ciphertext_hash


@dataclass(frozen=True)
class HHStorageSnapshot:
    storage_state: Dict[str, Any]
    session_generation: int
    session_ciphertext_hash: str


class HHBrowserUnavailable(HHAuthenticationIncomplete):
    """No isolated interactive browser is configured for the web login route."""


class HHRuntimeDestructionPending(RuntimeError):
    """At least one owned browser runtime lacks positive destruction evidence."""


class PageProtocol(Protocol):
    def locator(self, selector: str):
        ...

    async def goto(self, url: str, **kwargs):
        ...


class BrowserContextProtocol(Protocol):
    async def new_page(self) -> PageProtocol:
        ...

    async def storage_state(self) -> Dict[str, Any]:
        ...

    async def close(self) -> None:
        ...


class BrowserProtocol(Protocol):
    async def new_context(self, **kwargs) -> BrowserContextProtocol:
        ...


@dataclass
class _InteractiveLogin:
    user_id: uuid.UUID
    context: BrowserContextProtocol
    page: PageProtocol
    timeout_handle: Any


def _internal_user_id(user_id) -> uuid.UUID:
    try:
        return user_id if isinstance(user_id, uuid.UUID) else uuid.UUID(user_id)
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError("user_id must be a valid internal UUID") from exc


def _serialize_storage_state(state_json: Any, *, require_resumable=False) -> bytes:
    if isinstance(state_json, str):
        if len(state_json.encode("utf-8")) > MAX_STORAGE_STATE_BYTES:
            raise HHSessionStateInvalid("storage state exceeds the size limit")
        try:
            state = json.loads(state_json)
        except (TypeError, ValueError) as exc:
            raise HHSessionStateInvalid("storage state must be valid JSON") from exc
    else:
        state = state_json
    if not isinstance(state, dict):
        raise HHSessionStateInvalid("storage state must be a JSON object")
    if set(state) - {"cookies", "origins"}:
        raise HHSessionStateInvalid("storage state contains unsupported fields")
    cookies = state.get("cookies", [])
    origins = state.get("origins", [])
    if not isinstance(cookies, list) or not isinstance(origins, list):
        raise HHSessionStateInvalid("storage state collections must be arrays")
    if any(not isinstance(value, dict) for value in cookies + origins):
        raise HHSessionStateInvalid("storage state entries must be objects")
    for cookie in cookies:
        required = {
            "name": str,
            "value": str,
            "domain": str,
            "path": str,
            "expires": (int, float),
            "httpOnly": bool,
            "secure": bool,
            "sameSite": str,
        }
        if any(
            field not in cookie
            or isinstance(cookie[field], bool) and field == "expires"
            or not isinstance(cookie[field], expected)
            for field, expected in required.items()
        ):
            raise HHSessionStateInvalid("storage state cookie is malformed")
        domain = cookie["domain"].lower().lstrip(".")
        if domain != "hh.ru" and not domain.endswith(".hh.ru"):
            raise HHSessionStateInvalid("storage state cookie domain is not HH.ru")
        if cookie["sameSite"] not in ("Strict", "Lax", "None"):
            raise HHSessionStateInvalid("storage state cookie sameSite is invalid")
        if require_resumable and not cookie["value"]:
            raise HHSessionStateInvalid("storage state cookie is empty")
    canonical_origins = []
    for origin in origins:
        if set(origin) != {"origin", "localStorage"}:
            raise HHSessionStateInvalid("storage state origin is malformed")
        value = origin["origin"]
        parts = urlsplit(value) if isinstance(value, str) else None
        try:
            canonical = canonical_https_origin(value)
        except (AttributeError, TypeError, ValueError):
            canonical = ""
        canonical_host = urlsplit(canonical).hostname
        if (
            parts is None
            or parts.path != ""
            or canonical_host is None
            or (
                canonical_host != "hh.ru"
                and not canonical_host.endswith(".hh.ru")
            )
            or not isinstance(origin["localStorage"], list)
            or any(
                not isinstance(item, dict)
                or set(item) != {"name", "value"}
                or not isinstance(item["name"], str)
                or not isinstance(item["value"], str)
                for item in origin["localStorage"]
            )
        ):
            raise HHSessionStateInvalid("storage state origin is malformed")
        canonical_origins.append(
            {"origin": canonical, "localStorage": origin["localStorage"]}
        )
    normalized = {"cookies": cookies, "origins": canonical_origins}
    if require_resumable and not cookies:
        raise HHSessionStateInvalid("storage state has no HH session cookie")
    try:
        encoded = json.dumps(
            normalized,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise HHSessionStateInvalid("storage state must be JSON serializable") from exc
    if len(encoded) > MAX_STORAGE_STATE_BYTES:
        raise HHSessionStateInvalid("storage state exceeds the size limit")
    return encoded


_HH_ACCOUNT_IDENTITY = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def _normalized_hh_account_identity(value) -> str:
    if not isinstance(value, str):
        raise HHAuthenticationIncomplete(
            "stable HH account identity is unavailable"
        )
    normalized = value.strip()
    if _HH_ACCOUNT_IDENTITY.fullmatch(normalized) is None:
        raise HHAuthenticationIncomplete(
            "stable HH account identity is unavailable"
        )
    return normalized


def _identity_advisory_keys(candidate_pairs):
    return tuple(
        sorted(
            {
                value if value < 2**63 else value - 2**64
                for value in (
                    int(identity_hash[:16], 16)
                    for _, identity_hash in candidate_pairs
                )
            }
        )
    )


def _retryable_transaction_error(error):
    if not isinstance(error, DBAPIError):
        return False
    pending = [error, getattr(error, "orig", None)]
    seen = set()
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        sqlstate = (
            getattr(current, "sqlstate", None)
            or getattr(current, "pgcode", None)
        )
        if sqlstate in _RETRYABLE_TRANSACTION_SQLSTATES:
            return True
        pending.extend(
            (
                getattr(current, "__cause__", None),
                getattr(current, "__context__", None),
            )
        )
    return False


def _quarantine_retry_delay(attempt):
    base = 0.025 * (2**attempt)
    jitter = secrets.randbelow(26) / 1000
    return min(0.5, base + jitter)


async def _stable_hh_account_identity(page) -> str:
    """Read only an account-scoped identifier from positive authenticated UI."""

    for selector in AUTHENTICATED_ACCOUNT_SELECTORS:
        locator = page.locator(selector).first
        for attribute in ACCOUNT_IDENTITY_ATTRIBUTES:
            try:
                value = await locator.get_attribute(attribute)
            except Exception:
                value = None
            if value is not None:
                return _normalized_hh_account_identity(value)
    raise HHAuthenticationIncomplete(
        "stable HH account identity is unavailable"
    )


async def _selector_visible(page, selector: str) -> bool:
    try:
        return await page.locator(selector).first.is_visible()
    except Exception:
        return False


async def _has_any_visible(page, selectors) -> bool:
    for selector in selectors:
        if await _selector_visible(page, selector):
            return True
    return False


def _is_canonical_hh_url(value: str) -> bool:
    try:
        parts = urlsplit(value)
        return (
            canonical_https_origin(
                "%s://%s" % (parts.scheme, parts.netloc),
                approved_ports=(443,),
            )
            == "https://hh.ru"
            and parts.username is None
            and parts.password is None
        )
    except (AttributeError, TypeError, ValueError):
        return False


async def _has_authenticated_applicant_evidence(page) -> bool:
    return (
        _is_canonical_hh_url(getattr(page, "url", ""))
        and await _has_any_visible(page, AUTHENTICATED_ACCOUNT_SELECTORS)
        and await _has_any_visible(page, AUTHENTICATED_RESUME_SELECTORS)
    )


class HHSessions:
    """Keep login tokens, browser state, and recovery transitions tenant-bound."""

    def __init__(
        self,
        session_factory,
        *,
        public_base_url: str,
        browser: BrowserProtocol = None,
        display_orchestrator: DisplayOrchestrator = None,
        interactive_session_ttl_seconds: float = 15 * 60,
        max_global_sessions: int = 4,
        max_sessions_per_user: int = 1,
        token_retention_seconds: int = 86400,
    ):
        try:
            canonical_public_base_url = canonical_https_origin(public_base_url)
        except (AttributeError, TypeError, ValueError):
            raise ValueError("public_base_url must be an absolute HTTPS origin")
        if not isinstance(interactive_session_ttl_seconds, (int, float)) or not (
            0 < interactive_session_ttl_seconds <= 15 * 60
        ):
            raise ValueError(
                "interactive_session_ttl_seconds must be within 15 minutes"
            )
        if not isinstance(max_global_sessions, int) or not (
            1 <= max_global_sessions <= 32
        ):
            raise ValueError("max_global_sessions must be between 1 and 32")
        if not isinstance(max_sessions_per_user, int) or not (
            1 <= max_sessions_per_user <= 2
        ):
            raise ValueError("max_sessions_per_user must be between 1 and 2")
        if max_sessions_per_user > max_global_sessions:
            raise ValueError("per-user session cap cannot exceed global cap")
        if not isinstance(token_retention_seconds, int) or not (
            900 <= token_retention_seconds <= 7 * 24 * 60 * 60
        ):
            raise ValueError("token_retention_seconds is outside the safe range")
        self._session_factory = session_factory
        self._public_base_url = canonical_public_base_url
        self._browser = browser
        self._display_orchestrator = display_orchestrator
        self._interactive_session_ttl_seconds = interactive_session_ttl_seconds
        self._max_global_sessions = max_global_sessions
        self._max_sessions_per_user = max_sessions_per_user
        self._token_retention_seconds = token_retention_seconds
        self._interactive_logins = {}
        self._interactive_lock = asyncio.Lock()

    async def issue_login_link(self, user_id) -> str:
        """Issue a 15-minute link while persisting only its SHA-256 digest."""

        user_id = _internal_user_id(user_id)
        raw_token = secrets.token_urlsafe(32)
        async with self._session_factory() as session:
            async with session.begin():
                user = await session.scalar(
                    select(User)
                    .where(User.id == user_id)
                    .with_for_update()
                )
                if user is None or user.state not in HH_AUTH_ALLOWED_USER_STATES:
                    raise LoginTokenUnavailable("login link is unavailable")
                now = await session.scalar(select(func.clock_timestamp()))
                token = HHLoginToken(
                    user_id=user_id,
                    token_hash=hash_token(raw_token),
                    expires_at=now + LOGIN_TOKEN_TTL,
                    created_at=now,
                )
                session.add(token)
                await session.flush()
                session.add(
                    AuditEvent(
                        user_id=user_id,
                        actor_user_id=user_id,
                        event_type="hh_login_link_issued",
                        entity_type="hh_login_token",
                        entity_id=token.id,
                        details={"expires_in_seconds": int(LOGIN_TOKEN_TTL.total_seconds())},
                    )
                )
        return "%s/hh/auth#token=%s" % (
            self._public_base_url,
            quote(raw_token, safe=""),
        )

    async def consume_login_token(self, raw_token: str) -> uuid.UUID:
        """Consume a tenant-bound token atomically under a PostgreSQL row lock."""

        if not isinstance(raw_token, str) or not (20 <= len(raw_token) <= 512):
            raise LoginTokenUnavailable("login token is unavailable")
        token_hash = hash_token(raw_token)
        async with self._session_factory() as session:
            async with session.begin():
                token = await session.scalar(
                    select(HHLoginToken)
                    .where(HHLoginToken.token_hash == token_hash)
                    .with_for_update()
                )
                if token is None:
                    raise LoginTokenUnavailable("login token is unavailable")
                user = await session.scalar(
                    select(User)
                    .where(User.id == token.user_id)
                    .with_for_update()
                )
                now = await session.scalar(select(func.clock_timestamp()))
                if (
                    user is None
                    or user.state not in HH_AUTH_ALLOWED_USER_STATES
                    or token.consumed_at is not None
                    or token.expires_at <= now
                ):
                    raise LoginTokenUnavailable("login token is unavailable")
                token.consumed_at = now
                session.add(
                    AuditEvent(
                        user_id=token.user_id,
                        actor_user_id=token.user_id,
                        event_type="hh_login_token_consumed",
                        entity_type="hh_login_token",
                        entity_id=token.id,
                    )
                )
                user_id = token.user_id
        return user_id

    @staticmethod
    async def _select_identity_fingerprint(
        session,
        user,
        identity,
        *,
        required_account_generation=None,
        fingerprints=None,
        identity_locks_held=False,
    ):
        """Lock all retained candidates and reconcile every durable owner."""

        fingerprints = (
            hh_account_identity_fingerprints(identity)
            if fingerprints is None
            else tuple(fingerprints)
        )
        by_pair = {
            (fingerprint.version, fingerprint.digest): fingerprint
            for fingerprint in fingerprints
        }
        if user.identity_conflicted_at is not None:
            raise HHAuthenticationIncomplete(
                "manual identity review is required"
            )
        if not identity_locks_held:
            for advisory_key in _identity_advisory_keys(by_pair):
                await session.execute(
                    select(func.pg_advisory_xact_lock(advisory_key))
                )

        account = await session.scalar(
            select(HHAccount)
            .where(HHAccount.user_id == user.id)
            .with_for_update()
        )
        if required_account_generation is not None and (
            account is None
            or account.auth_generation != required_account_generation
        ):
            return account, None
        if (
            account is not None
            and account.identity_conflicted_at is not None
        ):
            raise HHAuthenticationIncomplete(
                "manual identity review is required"
            )
        account_pair = (
            account.hh_identity_version if account is not None else None,
            account.hh_identity_hash if account is not None else None,
        )
        pinned = by_pair.get(account_pair)
        if (
            account is not None
            and account.hh_identity_version is not None
            and account.hh_identity_version
            not in {fingerprint.version for fingerprint in fingerprints}
        ):
            raise HHAuthenticationIncomplete(
                "stable HH account identity key version is unavailable"
            )
        account_fingerprint_conditions = [
            (
                HHAccount.hh_identity_version == fingerprint.version
            )
            & (HHAccount.hh_identity_hash == fingerprint.digest)
            for fingerprint in fingerprints
        ]
        trial_fingerprint_conditions = [
            (
                TrialIdentity.hh_identity_version == fingerprint.version
            )
            & (TrialIdentity.hh_identity_hash == fingerprint.digest)
            for fingerprint in fingerprints
        ]
        if pinned is None:
            unknown_account = await session.scalar(
                select(HHAccount.id)
                .where(
                    HHAccount.hh_identity_version.is_not(None),
                    HHAccount.hh_identity_version.not_in(
                        tuple(
                            fingerprint.version
                            for fingerprint in fingerprints
                        )
                    ),
                )
                .limit(1)
            )
            unknown_ledger = await session.scalar(
                select(TrialIdentity.id)
                .where(
                    TrialIdentity.hh_identity_version.is_not(None),
                    TrialIdentity.hh_identity_version.not_in(
                        tuple(
                            fingerprint.version
                            for fingerprint in fingerprints
                        )
                    ),
                )
                .limit(1)
            )
            if unknown_account is not None or unknown_ledger is not None:
                raise HHAuthenticationIncomplete(
                    "stable HH account identity key version is unavailable"
                )

        account_rows = list(
            await session.scalars(
                select(HHAccount)
                .where(or_(*account_fingerprint_conditions))
                .order_by(HHAccount.id)
                .with_for_update()
            )
        )
        trial_rows = list(
            await session.scalars(
                select(TrialIdentity)
                .where(
                    or_(
                        TrialIdentity.telegram_id == user.telegram_id,
                        *trial_fingerprint_conditions,
                    )
                )
                .order_by(TrialIdentity.id)
                .with_for_update()
            )
        )
        telegram_row = next(
            (
                row
                for row in trial_rows
                if row.telegram_id == user.telegram_id
            ),
            None,
        )
        identity_trial_rows = [
            row
            for row in trial_rows
            if (
                row.hh_identity_version,
                row.hh_identity_hash,
            )
            in by_pair
        ]
        if any(
            row.identity_conflicted_at is not None
            for row in trial_rows
        ):
            raise HHAuthenticationIncomplete(
                "manual identity review is required"
            )
        matched_pairs = {
            (row.hh_identity_version, row.hh_identity_hash)
            for row in (*account_rows, *identity_trial_rows)
        }
        if len(matched_pairs) > 1:
            raise _HHIdentityConflictDetected(
                user.id,
                by_pair,
            )
        selected = (
            by_pair[next(iter(matched_pairs))]
            if matched_pairs
            else fingerprints[0]
        )
        if (
            telegram_row is not None
            and telegram_row.hh_identity_hash is None
            and telegram_row.hh_identity_version is None
            and not identity_trial_rows
        ):
            telegram_row.hh_identity_hash = selected.digest
            telegram_row.hh_identity_version = selected.version
        return account, selected

    async def _quarantine_identity_conflict(self, conflict):
        """Commit tenant quarantine only after the detecting transaction rolled back."""

        if not isinstance(conflict, _HHIdentityConflictDetected):
            raise TypeError("conflict must be an identity conflict signal")
        for attempt in range(_QUARANTINE_ATTEMPTS):
            try:
                affected_user_ids = (
                    await self._quarantine_identity_conflict_once(conflict)
                )
                break
            except Exception as exc:
                retryable = isinstance(
                    exc, _HHIdentityQuarantineRetry
                ) or _retryable_transaction_error(exc)
                if not retryable:
                    raise
                if attempt + 1 >= _QUARANTINE_ATTEMPTS:
                    raise HHAuthenticationIncomplete(
                        "manual identity review is required"
                    ) from exc
                await asyncio.sleep(_quarantine_retry_delay(attempt))
        else:
            raise HHAuthenticationIncomplete(
                "manual identity review is required"
            )
        for affected_user_id in affected_user_ids:
            await self._close_interactive_logins(affected_user_id)
        return affected_user_ids

    async def _discover_identity_conflict_users(
        self,
        conflict,
        account_pair_conditions,
        trial_pair_conditions,
    ):
        async with self._session_factory() as session:
            candidate_account_user_ids = set(
                await session.scalars(
                    select(HHAccount.user_id).where(
                        or_(*account_pair_conditions)
                    )
                )
            )
            candidate_trial_bindings = list(
                (
                    await session.execute(
                        select(
                            TrialIdentity.user_id,
                            TrialIdentity.telegram_id,
                        ).where(or_(*trial_pair_conditions))
                    )
                ).all()
            )
            candidate_user_ids = {
                conflict.user_id,
                *candidate_account_user_ids,
                *(
                    user_id
                    for user_id, _ in candidate_trial_bindings
                    if user_id is not None
                ),
            }
            candidate_telegram_ids = {
                telegram_id
                for _, telegram_id in candidate_trial_bindings
            }
            if candidate_telegram_ids:
                candidate_user_ids.update(
                    await session.scalars(
                        select(User.id).where(
                            User.telegram_id.in_(
                                tuple(candidate_telegram_ids)
                            )
                        )
                    )
                )
            return candidate_user_ids

    async def _quarantine_identity_conflict_once(self, conflict):
        candidate_pairs = conflict.candidate_pairs
        account_pair_conditions = [
            (
                HHAccount.hh_identity_version == version
            )
            & (HHAccount.hh_identity_hash == identity_hash)
            for version, identity_hash in candidate_pairs
        ]
        trial_pair_conditions = [
            (
                TrialIdentity.hh_identity_version == version
            )
            & (TrialIdentity.hh_identity_hash == identity_hash)
            for version, identity_hash in candidate_pairs
        ]
        candidate_user_ids = await self._discover_identity_conflict_users(
            conflict,
            account_pair_conditions,
            trial_pair_conditions,
        )
        async with hold_identity_quarantine_boundary(
            self._session_factory,
            _identity_advisory_keys(candidate_pairs),
            candidate_user_ids,
        ) as connection:
            async with self._session_factory(bind=connection) as session:
                async with session.begin():
                    active_authorizations = list(
                        await session.scalars(
                            select(HHAuthorizationSession)
                            .where(
                                HHAuthorizationSession.user_id.in_(
                                    tuple(candidate_user_ids)
                                ),
                                HHAuthorizationSession.status.in_(
                                    (
                                        HHAuthorizationStatus.PENDING,
                                        HHAuthorizationStatus.ACTIVE,
                                    )
                                ),
                            )
                            .order_by(HHAuthorizationSession.id)
                            .with_for_update()
                        )
                    )
                    affected_users = list(
                        await session.scalars(
                            select(User)
                            .where(User.id.in_(tuple(candidate_user_ids)))
                            .order_by(User.id)
                            .with_for_update()
                        )
                    )
                    locked_user_ids = {
                        affected_user.id for affected_user in affected_users
                    }
                    affected_telegram_ids = {
                        affected_user.telegram_id
                        for affected_user in affected_users
                    }

                    affected_accounts = list(
                        await session.scalars(
                            select(HHAccount)
                            .where(
                                or_(
                                    HHAccount.user_id.in_(
                                        tuple(locked_user_ids)
                                    ),
                                    *account_pair_conditions,
                                )
                            )
                            .order_by(HHAccount.id)
                            .with_for_update()
                        )
                    )
                    affected_trials = list(
                        await session.scalars(
                            select(TrialIdentity)
                            .where(
                                or_(
                                    TrialIdentity.user_id.in_(
                                        tuple(locked_user_ids)
                                    ),
                                    TrialIdentity.telegram_id.in_(
                                        tuple(affected_telegram_ids)
                                    ),
                                    *trial_pair_conditions,
                                )
                            )
                            .order_by(TrialIdentity.id)
                            .with_for_update()
                        )
                    )
                    discovered_user_ids = {
                        account.user_id for account in affected_accounts
                    }
                    discovered_user_ids.update(
                        trial.user_id
                        for trial in affected_trials
                        if trial.user_id is not None
                    )
                    if not discovered_user_ids.issubset(locked_user_ids):
                        raise _HHIdentityQuarantineRetry()

                    now = await session.scalar(
                        select(func.clock_timestamp())
                    )
                    newly_conflicted_user_ids = []
                    for affected_user in affected_users:
                        if affected_user.identity_conflicted_at is None:
                            affected_user.identity_conflicted_at = now
                            newly_conflicted_user_ids.append(
                                affected_user.id
                            )
                    for account in affected_accounts:
                        account.identity_conflicted_at = (
                            account.identity_conflicted_at or now
                        )
                        account.state = HHAccountState.REAUTH_REQUIRED
                        account.last_error_code = "identity_conflict"
                        account.captcha_detected_at = None
                        account.encrypted_session = None
                        account.session_expires_at = None
                        account.session_generation = 0
                        account.session_ciphertext_hash = None
                    for trial in affected_trials:
                        trial.identity_conflicted_at = (
                            trial.identity_conflicted_at or now
                        )
                    if locked_user_ids:
                        await session.execute(
                            update(SearchProfile)
                            .where(
                                SearchProfile.user_id.in_(
                                    tuple(locked_user_ids)
                                )
                            )
                            .values(is_active=False, next_run_at=None)
                        )
                        for authorization in active_authorizations:
                            authorization.status = (
                                HHAuthorizationStatus.REVOKED
                            )
                            authorization.revoked_at = now
                            if authorization.runtime_id:
                                authorization.destroy_pending = True
                                authorization.destroy_last_error = None
                    for affected_user_id in newly_conflicted_user_ids:
                        session.add(
                            AuditEvent(
                                user_id=affected_user_id,
                                actor_user_id=None,
                                event_type=(
                                    "hh_identity_conflict_quarantined"
                                ),
                                entity_type="user",
                                entity_id=affected_user_id,
                            )
                        )
        return tuple(sorted(locked_user_ids))

    async def save_verified_storage_state(
        self, user_id, state_json, *, account_identity=None
    ) -> None:
        """Commit authentication state or a separate durable conflict quarantine."""

        try:
            await self._save_verified_storage_state_transaction(
                user_id,
                state_json,
                account_identity=account_identity,
            )
        except _HHIdentityConflictDetected as conflict:
            await self._quarantine_identity_conflict(conflict)
            raise HHAuthenticationIncomplete(
                "manual identity review is required"
            ) from None

    async def _save_verified_storage_state_transaction(
        self, user_id, state_json, *, account_identity=None
    ) -> None:
        """Encrypt validated Playwright state after the caller verified login."""

        user_id = _internal_user_id(user_id)
        serialized = _serialize_storage_state(state_json, require_resumable=True)
        normalized_identity = (
            _normalized_hh_account_identity(account_identity)
            if account_identity is not None
            else None
        )
        fingerprints = (
            hh_account_identity_fingerprints(normalized_identity)
            if normalized_identity is not None
            else ()
        )
        encrypted = encrypt_bytes(
            user_id, serialized, purpose=HH_STORAGE_PURPOSE
        )
        ciphertext_hash = hash_token(encrypted)
        async with self._session_factory() as session:
            async with session.begin():
                for advisory_key in _identity_advisory_keys(
                    (
                        (fingerprint.version, fingerprint.digest)
                        for fingerprint in fingerprints
                    )
                ):
                    await session.execute(
                        select(func.pg_advisory_xact_lock(advisory_key))
                    )
                await session.execute(
                    select(
                        func.pg_advisory_xact_lock(
                            external_user_lock_key(user_id)
                        )
                    )
                )
                user = await session.scalar(
                    select(User).where(User.id == user_id).with_for_update()
                )
                if user is None or user.state not in HH_AUTH_ALLOWED_USER_STATES:
                    raise HHAuthenticationIncomplete("user is unavailable")
                now = await session.scalar(select(func.clock_timestamp()))
                if normalized_identity is not None:
                    account, fingerprint = (
                        await self._select_identity_fingerprint(
                            session,
                            user,
                            normalized_identity,
                            fingerprints=fingerprints,
                            identity_locks_held=True,
                        )
                    )
                else:
                    account = await session.scalar(
                        select(HHAccount)
                        .where(HHAccount.user_id == user_id)
                        .with_for_update()
                    )
                if account is None:
                    account = HHAccount(
                        user_id=user_id,
                        auth_generation=0,
                        session_generation=0,
                    )
                    session.add(account)
                if normalized_identity is not None:
                    account.hh_identity_hash = fingerprint.digest
                    account.hh_identity_version = fingerprint.version
                if (
                    account.hh_identity_hash is None
                    or account.hh_identity_version is None
                ):
                    raise HHAuthenticationIncomplete(
                        "stable HH account identity is unavailable"
                    )
                account.auth_generation += 1
                account.encrypted_session = encrypted
                account.state = HHAccountState.CONNECTED
                account.session_expires_at = now + timedelta(days=30)
                account.last_connected_at = now
                account.last_error_code = None
                account.captcha_detected_at = None
                account.session_generation = account.auth_generation
                account.session_ciphertext_hash = ciphertext_hash
                if user.state == UserState.HH_PENDING:
                    user.state = UserState.RESUME_PENDING
                await session.flush()
                session.add(
                    AuditEvent(
                        user_id=user_id,
                        actor_user_id=user_id,
                        event_type="hh_session_connected",
                        entity_type="hh_account",
                        entity_id=account.id,
                    )
                )

    async def load_storage_snapshot(self, user_id) -> HHStorageSnapshot:
        """Decrypt one owner's storage state and revalidate its JSON contract."""

        user_id = _internal_user_id(user_id)
        async with self._session_factory() as session:
            account = await session.scalar(
                select(HHAccount).where(HHAccount.user_id == user_id)
            )
            now = await session.scalar(select(func.clock_timestamp()))
        if (
            account is None
            or account.identity_conflicted_at is not None
            or account.state != HHAccountState.CONNECTED
            or not account.encrypted_session
            or not account.session_expires_at
            or account.session_expires_at <= now
            or account.session_generation <= 0
            or account.session_ciphertext_hash != hash_token(account.encrypted_session)
        ):
            raise HHSessionStateInvalid(
                "HH session is unavailable",
                expected_generation=(
                    account.session_generation if account is not None else -1
                ),
                expected_ciphertext_hash=(
                    account.session_ciphertext_hash
                    if account is not None
                    else None
                ),
            )
        try:
            plaintext = decrypt_bytes(
                user_id,
                account.encrypted_session,
                purpose=HH_STORAGE_PURPOSE,
            )
            encoded = _serialize_storage_state(
                plaintext.decode("utf-8"), require_resumable=True
            )
            return HHStorageSnapshot(
                storage_state=json.loads(encoded.decode("utf-8")),
                session_generation=account.session_generation,
                session_ciphertext_hash=account.session_ciphertext_hash,
            )
        except HHSessionStateInvalid as exc:
            if exc.expected_generation is None:
                exc.expected_generation = account.session_generation
                exc.expected_ciphertext_hash = account.session_ciphertext_hash
            raise
        except Exception as exc:
            raise HHSessionStateInvalid(
                "HH session cannot be decrypted",
                expected_generation=account.session_generation,
                expected_ciphertext_hash=account.session_ciphertext_hash,
            ) from exc

    async def load_storage_state(self, user_id) -> Dict[str, Any]:
        snapshot = await self.load_storage_snapshot(user_id)
        return snapshot.storage_state

    async def pause_owner(
        self,
        user_id,
        reason: str,
        *,
        expected_generation=None,
        expected_ciphertext_hash=None,
    ) -> bool:
        """Pause only the owner after positive worker-side session evidence."""

        user_id = _internal_user_id(user_id)
        if reason == "captcha":
            return await self._pause_for_state(
                user_id,
                HHAccountState.CAPTCHA,
                error_code="captcha",
                captcha=True,
                expected_generation=expected_generation,
                expected_ciphertext_hash=expected_ciphertext_hash,
            )
        if reason == "reauth_required":
            return await self._pause_for_state(
                user_id,
                HHAccountState.REAUTH_REQUIRED,
                error_code="reauth_required",
                expected_generation=expected_generation,
                expected_ciphertext_hash=expected_ciphertext_hash,
            )
        raise ValueError("unsupported HH pause reason")

    async def complete_login(self, user_id, page, state_json) -> None:
        """Persist state only after explicit CAPTCHA/authenticated-marker checks."""

        user_id = _internal_user_id(user_id)
        if await _has_any_visible(page, CAPTCHA_SELECTORS):
            await self._pause_for_state(
                user_id,
                HHAccountState.CAPTCHA,
                error_code="captcha",
                captcha=True,
            )
            raise HHCaptchaRequired("HH requires user-completed CAPTCHA")
        if not await _has_authenticated_applicant_evidence(page):
            raise HHAuthenticationIncomplete(
                "HH authenticated applicant evidence is incomplete"
            )
        identity = await _stable_hh_account_identity(page)
        await self.save_verified_storage_state(
            user_id, state_json, account_identity=identity
        )

    async def authorize_in_fresh_context(self, user_id, browser) -> bool:
        """Use a never-reused context for one interactive owner login."""

        user_id = _internal_user_id(user_id)
        context = await browser.new_context()
        try:
            page = await context.new_page()
            await page.goto(HH_HOME_URL, wait_until="domcontentloaded")
            state = await context.storage_state()
            await self.complete_login(user_id, page, state)
            return True
        finally:
            await context.close()

    async def begin_web_login(self, user_id, session_id: str):
        """Open one owner-bound context without accepting credential payloads."""

        user_id = _internal_user_id(user_id)
        if self._display_orchestrator is not None:
            return await self._begin_orchestrated_login(user_id, session_id)
        if (
            self._browser is None
            or not isinstance(session_id, str)
            or not (20 <= len(session_id) <= 128)
        ):
            raise HHBrowserUnavailable("interactive HH browser is unavailable")
        async with self._session_factory() as session:
            user_state = await session.scalar(
                select(User.state).where(User.id == user_id)
            )
        if user_state not in HH_AUTH_ALLOWED_USER_STATES:
            raise HHBrowserUnavailable("interactive HH browser is unavailable")

        context = await self._browser.new_context()
        try:
            page = await context.new_page()
            await page.goto(HH_HOME_URL, wait_until="domcontentloaded")
            async with self._interactive_lock:
                if session_id in self._interactive_logins:
                    raise HHBrowserUnavailable(
                        "interactive HH browser is unavailable"
                    )
                timeout_handle = asyncio.get_running_loop().call_later(
                    self._interactive_session_ttl_seconds,
                    self._schedule_interactive_expiry,
                    session_id,
                    user_id,
                )
                self._interactive_logins[session_id] = _InteractiveLogin(
                    user_id=user_id,
                    context=context,
                    page=page,
                    timeout_handle=timeout_handle,
                )
        except Exception:
            await context.close()
            raise
        return None

    async def complete_web_login(
        self, user_id, session_id: str, authorization_session_id=None
    ) -> None:
        """Finalize exactly the context owned by the protected web session."""

        user_id = _internal_user_id(user_id)
        if self._display_orchestrator is not None:
            if authorization_session_id is None:
                raise HHAuthenticationIncomplete(
                    "interactive HH login is unavailable"
                )
            await self._complete_orchestrated_login(
                user_id,
                session_id,
                _internal_user_id(authorization_session_id),
            )
            return
        async with self._interactive_lock:
            login = self._interactive_logins.get(session_id)
            if login is None or login.user_id != user_id:
                raise HHAuthenticationIncomplete(
                    "interactive HH login is unavailable"
                )
            del self._interactive_logins[session_id]
            login.timeout_handle.cancel()
        try:
            state = await login.context.storage_state()
            await self.complete_login(user_id, login.page, state)
        finally:
            await login.context.close()

    async def _begin_orchestrated_login(self, user_id, nonce):
        if not isinstance(nonce, str) or not (20 <= len(nonce) <= 128):
            raise HHBrowserUnavailable("interactive HH browser is unavailable")
        authorization_id = uuid.uuid4()
        handle = None
        creation_error = None
        cancelled = False
        accepted = False
        needs_destroy = False
        async with hold_user_external_boundary(
            self._session_factory,
            user_id,
            identity_keys=(_GLOBAL_AUTH_LOCK,),
        ) as connection:
            async with self._session_factory(bind=connection) as session:
                async with session.begin():
                    user = await session.scalar(
                        select(User).where(User.id == user_id).with_for_update()
                    )
                    if (
                        user is None
                        or user.state not in HH_AUTH_ALLOWED_USER_STATES
                    ):
                        raise HHBrowserUnavailable(
                            "interactive HH browser is unavailable"
                        )
                    now = await session.scalar(select(func.clock_timestamp()))
                    active_filter = (
                        HHAuthorizationSession.status.in_(
                            (
                                HHAuthorizationStatus.PENDING,
                                HHAuthorizationStatus.ACTIVE,
                            )
                        ),
                        HHAuthorizationSession.expires_at > now,
                    )
                    global_count = await session.scalar(
                        select(func.count(HHAuthorizationSession.id)).where(
                            *active_filter
                        )
                    )
                    owner_count = await session.scalar(
                        select(func.count(HHAuthorizationSession.id)).where(
                            HHAuthorizationSession.user_id == user_id,
                            *active_filter,
                        )
                    )
                    if (
                        global_count >= self._max_global_sessions
                        or owner_count >= self._max_sessions_per_user
                    ):
                        raise HHBrowserUnavailable(
                            "interactive HH browser capacity unavailable"
                        )
                    account = await session.scalar(
                        select(HHAccount)
                        .where(HHAccount.user_id == user_id)
                        .with_for_update()
                    )
                    if account is None:
                        account = HHAccount(user_id=user_id)
                        session.add(account)
                        await session.flush()
                    account.auth_generation += 1
                    generation = account.auth_generation
                    expires_at = now + LOGIN_TOKEN_TTL
                    session.add(
                        HHAuthorizationSession(
                            id=authorization_id,
                            user_id=user_id,
                            generation=generation,
                            nonce_hash=hash_token(nonce),
                            status=HHAuthorizationStatus.PENDING,
                            expires_at=expires_at,
                        )
                    )
                    session.add(
                        AuditEvent(
                            user_id=user_id,
                            actor_user_id=user_id,
                            event_type="hh_display_reserved",
                            entity_type="hh_authorization_session",
                            entity_id=authorization_id,
                            details={"generation": generation},
                        )
                    )

            create_task = asyncio.create_task(
                self._display_orchestrator.create(
                    DisplaySessionRequest(
                        authorization_session_id=authorization_id,
                        user_id=user_id,
                        generation=generation,
                        expires_at=expires_at,
                    )
                )
            )
            try:
                handle = await asyncio.shield(create_task)
            except asyncio.CancelledError:
                cancelled = True
                try:
                    handle = await create_task
                except BaseException as exc:
                    creation_error = exc
            except BaseException as exc:
                creation_error = exc

            async with self._session_factory(bind=connection) as session:
                async with session.begin():
                    authorization = await session.scalar(
                        select(HHAuthorizationSession)
                        .where(HHAuthorizationSession.id == authorization_id)
                        .with_for_update()
                    )
                    account = await session.scalar(
                        select(HHAccount)
                        .where(HHAccount.user_id == user_id)
                        .with_for_update()
                    )
                    now = await session.scalar(select(func.clock_timestamp()))
                    if (
                        not cancelled
                        and creation_error is None
                        and handle is not None
                        and authorization is not None
                        and authorization.status
                        == HHAuthorizationStatus.PENDING
                        and authorization.generation == generation
                        and authorization.expires_at > now
                        and account is not None
                        and account.auth_generation == generation
                    ):
                        authorization.runtime_id = handle.runtime_id
                        authorization.status = HHAuthorizationStatus.ACTIVE
                        accepted = True
                    elif authorization is not None:
                        if handle is not None:
                            authorization.runtime_id = handle.runtime_id
                            authorization.destroy_pending = True
                            authorization.destroy_last_error = None
                            needs_destroy = True
                        authorization.status = HHAuthorizationStatus.FAILED
        if needs_destroy:
            await self._reconcile_destroy_pending(
                limit=1, authorization_ids=(authorization_id,)
            )
        if cancelled:
            raise asyncio.CancelledError
        if creation_error is not None:
            raise HHBrowserUnavailable(
                "interactive HH browser is unavailable"
            ) from creation_error
        if not accepted:
            raise HHBrowserUnavailable("interactive HH browser is unavailable")
        return DisplaySessionHandle(
            runtime_id=handle.runtime_id,
            display_url=handle.display_url,
            authorization_session_id=authorization_id,
        )

    async def _fail_authorization_start(self, authorization_id, user_id, generation):
        async with self._session_factory() as session:
            async with session.begin():
                await session.execute(
                    update(HHAuthorizationSession)
                    .where(
                        HHAuthorizationSession.id == authorization_id,
                        HHAuthorizationSession.user_id == user_id,
                        HHAuthorizationSession.generation == generation,
                        HHAuthorizationSession.status == HHAuthorizationStatus.PENDING,
                    )
                    .values(status=HHAuthorizationStatus.FAILED)
                )

    async def _complete_orchestrated_login(
        self, user_id, nonce, authorization_id
    ):
        runtime_id = None
        generation = None
        async with self._session_factory() as session:
            async with session.begin():
                authorization = await session.scalar(
                    select(HHAuthorizationSession)
                    .where(
                        HHAuthorizationSession.id == authorization_id,
                        HHAuthorizationSession.user_id == user_id,
                    )
                    .with_for_update()
                )
                account = await session.scalar(
                    select(HHAccount)
                    .where(HHAccount.user_id == user_id)
                    .with_for_update()
                )
                now = await session.scalar(select(func.clock_timestamp()))
                if (
                    authorization is None
                    or authorization.status != HHAuthorizationStatus.ACTIVE
                    or authorization.nonce_hash != hash_token(nonce)
                    or authorization.expires_at <= now
                    or account is None
                    or account.auth_generation != authorization.generation
                    or not authorization.runtime_id
                ):
                    raise HHAuthenticationIncomplete(
                        "interactive HH login is unavailable"
                    )
                runtime_id = authorization.runtime_id
                generation = authorization.generation
        try:
            snapshot = await self._display_orchestrator.snapshot(runtime_id)
            serialized = self._verified_snapshot(snapshot)
            normalized_identity = _normalized_hh_account_identity(
                snapshot.account_identity
            )
            fingerprints = hh_account_identity_fingerprints(
                normalized_identity
            )
            encrypted = encrypt_bytes(
                user_id, serialized, purpose=HH_STORAGE_PURPOSE
            )
            ciphertext_hash = hash_token(encrypted)
            saved = False
            async with self._session_factory() as session:
                async with session.begin():
                    for advisory_key in _identity_advisory_keys(
                        (
                            (fingerprint.version, fingerprint.digest)
                            for fingerprint in fingerprints
                        )
                    ):
                        await session.execute(
                            select(
                                func.pg_advisory_xact_lock(advisory_key)
                            )
                        )
                    await session.execute(
                        select(
                            func.pg_advisory_xact_lock(
                                external_user_lock_key(user_id)
                            )
                        )
                    )
                    authorization = await session.scalar(
                        select(HHAuthorizationSession)
                        .where(HHAuthorizationSession.id == authorization_id)
                        .with_for_update()
                    )
                    user = await session.scalar(
                        select(User).where(User.id == user_id).with_for_update()
                    )
                    now = await session.scalar(select(func.clock_timestamp()))
                    if (
                        authorization is not None
                        and authorization.status == HHAuthorizationStatus.ACTIVE
                        and authorization.generation == generation
                        and authorization.nonce_hash == hash_token(nonce)
                        and authorization.expires_at > now
                        and user is not None
                        and user.state in HH_AUTH_ALLOWED_USER_STATES
                    ):
                        account, fingerprint = (
                            await self._select_identity_fingerprint(
                                session,
                                user,
                                normalized_identity,
                                required_account_generation=generation,
                                fingerprints=fingerprints,
                                identity_locks_held=True,
                            )
                        )
                    else:
                        account = None
                        fingerprint = None
                    if (
                        account is not None
                        and fingerprint is not None
                    ):
                        account.encrypted_session = encrypted
                        account.session_generation = generation
                        account.session_ciphertext_hash = ciphertext_hash
                        account.hh_identity_hash = fingerprint.digest
                        account.hh_identity_version = fingerprint.version
                        account.state = HHAccountState.CONNECTED
                        account.session_expires_at = now + timedelta(days=30)
                        account.last_connected_at = now
                        account.last_error_code = None
                        account.captcha_detected_at = None
                        authorization.status = HHAuthorizationStatus.COMPLETED
                        authorization.completed_at = now
                        authorization.destroy_pending = True
                        authorization.destroy_last_error = None
                        if user.state == UserState.HH_PENDING:
                            user.state = UserState.RESUME_PENDING
                        session.add(
                            AuditEvent(
                                user_id=user_id,
                                actor_user_id=user_id,
                                event_type="hh_session_connected",
                                entity_type="hh_authorization_session",
                                entity_id=authorization_id,
                                details={"generation": generation},
                            )
                        )
                        saved = True
            if not saved:
                raise HHAuthenticationIncomplete(
                    "interactive HH login was revoked"
                )
        except _HHIdentityConflictDetected as conflict:
            await self._quarantine_identity_conflict(conflict)
            raise HHAuthenticationIncomplete(
                "manual identity review is required"
            ) from None
        except HHCaptchaRequired:
            await self._terminate_authorization(
                authorization_id,
                user_id,
                generation,
                HHAuthorizationStatus.FAILED,
                account_state=HHAccountState.CAPTCHA,
                error_code="captcha",
            )
            raise
        except HHAuthenticationIncomplete:
            await self._terminate_authorization(
                authorization_id,
                user_id,
                generation,
                HHAuthorizationStatus.FAILED,
            )
            raise
        except Exception as exc:
            await self._terminate_authorization(
                authorization_id,
                user_id,
                generation,
                HHAuthorizationStatus.FAILED,
            )
            raise HHAuthenticationIncomplete(
                "interactive HH snapshot failed"
            ) from exc
        finally:
            if runtime_id:
                await self._reconcile_destroy_pending(
                    limit=1, authorization_ids=(authorization_id,)
                )

    async def _terminate_authorization(
        self,
        authorization_id,
        user_id,
        generation,
        status,
        *,
        account_state=None,
        error_code=None,
    ):
        async with self._session_factory() as session:
            async with session.begin():
                await session.execute(
                    select(
                        func.pg_advisory_xact_lock(
                            external_user_lock_key(user_id)
                        )
                    )
                )
                authorization = await session.scalar(
                    select(HHAuthorizationSession)
                    .where(
                        HHAuthorizationSession.id == authorization_id,
                        HHAuthorizationSession.user_id == user_id,
                        HHAuthorizationSession.generation == generation,
                    )
                    .with_for_update()
                )
                account = await session.scalar(
                    select(HHAccount)
                    .where(HHAccount.user_id == user_id)
                    .with_for_update()
                )
                if (
                    authorization is None
                    or authorization.status
                    not in (
                        HHAuthorizationStatus.PENDING,
                        HHAuthorizationStatus.ACTIVE,
                    )
                ):
                    return False
                authorization.status = status
                if authorization.runtime_id:
                    authorization.destroy_pending = True
                    authorization.destroy_last_error = None
                if (
                    account_state is not None
                    and account is not None
                    and account.auth_generation == generation
                ):
                    now = await session.scalar(select(func.clock_timestamp()))
                    account.state = account_state
                    account.last_error_code = error_code
                    account.captcha_detected_at = (
                        now if account_state == HHAccountState.CAPTCHA else None
                    )
                    await session.execute(
                        update(SearchProfile)
                        .where(SearchProfile.user_id == user_id)
                        .values(is_active=False, next_run_at=None)
                    )
                return True

    def _verified_snapshot(self, snapshot: DisplaySnapshot) -> bytes:
        parts = urlsplit(snapshot.current_url)
        if "captcha" in snapshot.visible_markers:
            raise HHCaptchaRequired("HH requires user-completed CAPTCHA")
        if (
            not _is_canonical_hh_url(snapshot.current_url)
            or not {
                "applicant-account",
                "applicant-resumes",
            }.issubset(snapshot.visible_markers)
        ):
            raise HHAuthenticationIncomplete(
                "HH authenticated applicant evidence is incomplete"
            )
        return _serialize_storage_state(
            snapshot.storage_state, require_resumable=True
        )

    async def validate_saved_session(self, user_id, browser) -> bool:
        """Validate saved state in a fresh context and isolate all failure effects."""

        user_id = _internal_user_id(user_id)
        async with self._session_factory() as session:
            snapshot = await session.execute(
                select(
                    HHAccount.session_generation,
                    HHAccount.session_ciphertext_hash,
                ).where(HHAccount.user_id == user_id)
            )
            snapshot = snapshot.one_or_none()
        expected_generation = snapshot[0] if snapshot else None
        expected_ciphertext_hash = snapshot[1] if snapshot else None
        try:
            state = await self.load_storage_state(user_id)
        except HHSessionStateInvalid:
            await self._pause_for_state(
                user_id,
                HHAccountState.REAUTH_REQUIRED,
                error_code="reauth_required",
                expected_generation=expected_generation,
                expected_ciphertext_hash=expected_ciphertext_hash,
            )
            return False
        context = await browser.new_context(storage_state=state)
        try:
            page = await context.new_page()
            await page.goto(HH_HOME_URL, wait_until="domcontentloaded")
            if await _has_any_visible(page, CAPTCHA_SELECTORS):
                await self._pause_for_state(
                    user_id,
                    HHAccountState.CAPTCHA,
                    error_code="captcha",
                    captcha=True,
                    expected_generation=expected_generation,
                    expected_ciphertext_hash=expected_ciphertext_hash,
                )
                return False
            if not await _has_authenticated_applicant_evidence(page):
                await self._pause_for_state(
                    user_id,
                    HHAccountState.REAUTH_REQUIRED,
                    error_code="reauth_required",
                    expected_generation=expected_generation,
                    expected_ciphertext_hash=expected_ciphertext_hash,
                )
                return False
            async with self._session_factory() as session:
                current = await session.scalar(
                    select(HHAccount.id).where(
                        HHAccount.user_id == user_id,
                        HHAccount.state == HHAccountState.CONNECTED,
                        HHAccount.session_generation == expected_generation,
                        HHAccount.session_ciphertext_hash
                        == expected_ciphertext_hash,
                    )
                )
            return current is not None
        finally:
            await context.close()

    async def disconnect(self, user_id) -> None:
        """Destroy only the owner's session and pause owned profiles atomically."""

        user_id = _internal_user_id(user_id)
        await self._close_interactive_logins(user_id)
        runtime_ids = []
        async with self._session_factory() as session:
            async with session.begin():
                await session.execute(
                    select(
                        func.pg_advisory_xact_lock(
                            external_user_lock_key(user_id)
                        )
                    )
                )
                active_authorizations = list(
                    await session.scalars(
                        select(HHAuthorizationSession)
                        .where(
                            HHAuthorizationSession.user_id == user_id,
                            HHAuthorizationSession.status.in_(
                                (
                                    HHAuthorizationStatus.PENDING,
                                    HHAuthorizationStatus.ACTIVE,
                                )
                            ),
                        )
                        .order_by(HHAuthorizationSession.id)
                        .with_for_update()
                    )
                )
                user = await session.scalar(
                    select(User).where(User.id == user_id).with_for_update()
                )
                account = await session.scalar(
                    select(HHAccount)
                    .where(HHAccount.user_id == user_id)
                    .with_for_update()
                )
                if user is None:
                    raise HHAuthenticationIncomplete("user is unavailable")
                if account is None:
                    account = HHAccount(
                        user_id=user_id,
                        auth_generation=0,
                        session_generation=0,
                    )
                    session.add(account)
                account.auth_generation += 1
                account.encrypted_session = None
                account.session_expires_at = None
                account.session_generation = 0
                account.session_ciphertext_hash = None
                account.state = HHAccountState.DELETED
                account.last_error_code = "disconnected"
                account.captcha_detected_at = None
                if user.state not in (UserState.SUSPENDED, UserState.DELETED):
                    user.state = UserState.HH_PENDING
                await session.execute(
                    update(SearchProfile)
                    .where(SearchProfile.user_id == user_id)
                    .values(is_active=False, next_run_at=None)
                )
                now = await session.scalar(select(func.clock_timestamp()))
                for authorization in active_authorizations:
                    authorization.status = HHAuthorizationStatus.REVOKED
                    authorization.revoked_at = now
                    if authorization.runtime_id:
                        authorization.destroy_pending = True
                        authorization.destroy_last_error = None
                await session.flush()
                session.add(
                    AuditEvent(
                        user_id=user_id,
                        actor_user_id=user_id,
                        event_type="hh_session_disconnected",
                        entity_type="hh_account",
                        entity_id=account.id,
                    )
                )
        await self._reconcile_destroy_pending()

    async def suspend(self, user_id) -> None:
        """Suspend an owner and revoke every login generation atomically."""

        user_id = _internal_user_id(user_id)
        runtime_ids = []
        async with self._session_factory() as session:
            async with session.begin():
                await session.execute(
                    select(
                        func.pg_advisory_xact_lock(
                            external_user_lock_key(user_id)
                        )
                    )
                )
                authorizations = list(
                    await session.scalars(
                        select(HHAuthorizationSession)
                        .where(
                            HHAuthorizationSession.user_id == user_id,
                            HHAuthorizationSession.status.in_(
                                (
                                    HHAuthorizationStatus.PENDING,
                                    HHAuthorizationStatus.ACTIVE,
                                )
                            ),
                        )
                        .order_by(HHAuthorizationSession.id)
                        .with_for_update()
                    )
                )
                user = await session.scalar(
                    select(User).where(User.id == user_id).with_for_update()
                )
                if user is None:
                    raise HHAuthenticationIncomplete("user is unavailable")
                user.state = UserState.SUSPENDED
                user.suspended_at = await session.scalar(select(func.clock_timestamp()))
                account = await session.scalar(
                    select(HHAccount)
                    .where(HHAccount.user_id == user_id)
                    .with_for_update()
                )
                if account is not None:
                    account.auth_generation += 1
                    account.encrypted_session = None
                    account.session_expires_at = None
                    account.session_generation = 0
                    account.session_ciphertext_hash = None
                now = await session.scalar(select(func.clock_timestamp()))
                for authorization in authorizations:
                    authorization.status = HHAuthorizationStatus.REVOKED
                    authorization.revoked_at = now
                    if authorization.runtime_id:
                        authorization.destroy_pending = True
                        authorization.destroy_last_error = None
                await session.execute(
                    update(SearchProfile)
                    .where(SearchProfile.user_id == user_id)
                    .values(is_active=False, next_run_at=None)
                )
        await self._close_interactive_logins(user_id)
        await self._reconcile_destroy_pending()

    async def destroy_user_runtimes(self, user_id) -> None:
        """Revoke, positively destroy and scrub every runtime for one owner."""

        user_id = _internal_user_id(user_id)
        await self._close_interactive_logins(user_id)
        async with hold_user_external_boundary(
            self._session_factory, user_id
        ) as connection:
            async with self._session_factory(bind=connection) as session:
                async with session.begin():
                    authorizations = list(
                        await session.scalars(
                            select(HHAuthorizationSession)
                            .where(HHAuthorizationSession.user_id == user_id)
                            .order_by(HHAuthorizationSession.id)
                            .with_for_update()
                        )
                    )
                    now = await session.scalar(select(func.clock_timestamp()))
                    authorization_ids = []
                    for authorization in authorizations:
                        if authorization.status in (
                            HHAuthorizationStatus.PENDING,
                            HHAuthorizationStatus.ACTIVE,
                        ):
                            authorization.status = (
                                HHAuthorizationStatus.REVOKED
                            )
                            authorization.revoked_at = now
                        if (
                            authorization.runtime_id is not None
                            and (
                                authorization.destroy_pending
                                or authorization.destroyed_at is None
                            )
                        ):
                            authorization.destroy_pending = True
                            authorization.destroy_last_error = None
                            authorization_ids.append(authorization.id)
            if authorization_ids:
                await self._reconcile_destroy_pending(
                    limit=len(authorization_ids),
                    authorization_ids=authorization_ids,
                    connection=connection,
                )
            async with self._session_factory(bind=connection) as session:
                async with session.begin():
                    authorizations = list(
                        await session.scalars(
                            select(HHAuthorizationSession)
                            .where(HHAuthorizationSession.user_id == user_id)
                            .order_by(HHAuthorizationSession.id)
                            .with_for_update()
                        )
                    )
                    if any(
                        authorization.runtime_id is not None
                        and (
                            authorization.destroy_pending
                            or authorization.destroyed_at is None
                        )
                        for authorization in authorizations
                    ):
                        raise HHRuntimeDestructionPending(
                            "runtime destruction is pending"
                        )
                    for authorization in authorizations:
                        authorization.runtime_id = None
                        authorization.destroy_last_error = None

    async def cleanup_expired(self, *, limit=100) -> int:
        """Bound token retention and destroy expired display runtimes."""

        if not isinstance(limit, int) or not (1 <= limit <= 1000):
            raise ValueError("cleanup limit must be between 1 and 1000")
        runtime_ids = []
        cleaned = 0
        async with self._session_factory() as session:
            async with session.begin():
                now = await session.scalar(select(func.clock_timestamp()))
                expired = list(
                    await session.scalars(
                        select(HHAuthorizationSession)
                        .where(
                            HHAuthorizationSession.status.in_(
                                (
                                    HHAuthorizationStatus.PENDING,
                                    HHAuthorizationStatus.ACTIVE,
                                )
                            ),
                            HHAuthorizationSession.expires_at <= now,
                        )
                        .order_by(HHAuthorizationSession.expires_at)
                        .limit(limit)
                        .with_for_update(skip_locked=True)
                    )
                )
                for authorization in expired:
                    authorization.status = HHAuthorizationStatus.EXPIRED
                    authorization.revoked_at = now
                    if authorization.runtime_id:
                        authorization.destroy_pending = True
                        authorization.destroy_last_error = None
                cleaned += len(expired)
                remaining = limit - cleaned
                if remaining:
                    cutoff = now - timedelta(seconds=self._token_retention_seconds)
                    token_ids = list(
                        await session.scalars(
                            select(HHLoginToken.id)
                            .where(
                                or_(
                                    HHLoginToken.expires_at < cutoff,
                                    HHLoginToken.consumed_at < cutoff,
                                )
                            )
                            .order_by(HHLoginToken.expires_at)
                            .limit(remaining)
                            .with_for_update(skip_locked=True)
                        )
                    )
                    if token_ids:
                        await session.execute(
                            delete(HHLoginToken).where(HHLoginToken.id.in_(token_ids))
                        )
                    cleaned += len(token_ids)
        await self._reconcile_destroy_pending(limit=limit)
        return cleaned

    async def shutdown(self) -> None:
        """Revoke and destroy every runtime owned by this service deployment."""

        primary_error = None
        try:
            async with self._session_factory() as session:
                async with session.begin():
                    now = await session.scalar(select(func.clock_timestamp()))
                    active = list(
                        await session.scalars(
                            select(HHAuthorizationSession)
                            .where(
                                HHAuthorizationSession.status.in_(
                                    (
                                        HHAuthorizationStatus.PENDING,
                                        HHAuthorizationStatus.ACTIVE,
                                    )
                                )
                            )
                            .order_by(HHAuthorizationSession.id)
                            .with_for_update()
                        )
                    )
                    for authorization in active:
                        authorization.status = HHAuthorizationStatus.REVOKED
                        authorization.revoked_at = now
                        if authorization.runtime_id:
                            authorization.destroy_pending = True
                            authorization.destroy_last_error = None
            if self._display_orchestrator is not None:
                await self._reconcile_destroy_pending(limit=1000)
        except BaseException as exc:
            primary_error = exc
            raise
        finally:
            if self._display_orchestrator is not None:
                try:
                    await self._display_orchestrator.aclose()
                except BaseException as close_error:
                    if primary_error is None:
                        raise
                    _LOGGER.error(
                        "display orchestrator close failed while preserving "
                        "the primary shutdown error: %s",
                        close_error.__class__.__name__,
                    )

    async def _reconcile_destroy_pending(
        self, *, limit=100, authorization_ids=None, connection=None
    ) -> int:
        """Retry every durable destroy request independently until acknowledged."""

        if self._display_orchestrator is None:
            return 0
        session_arguments = (
            {"bind": connection} if connection is not None else {}
        )
        async with self._session_factory(**session_arguments) as session:
            statement = (
                select(
                    HHAuthorizationSession.id,
                    HHAuthorizationSession.runtime_id,
                )
                .where(
                    HHAuthorizationSession.destroy_pending.is_(True),
                    HHAuthorizationSession.runtime_id.is_not(None),
                )
                .order_by(HHAuthorizationSession.updated_at)
                .limit(limit)
            )
            if authorization_ids is not None:
                statement = statement.where(
                    HHAuthorizationSession.id.in_(authorization_ids)
                )
            pending = list((await session.execute(statement)).all())

        acknowledged = 0
        for authorization_id, runtime_id in pending:
            error = None
            try:
                await self._display_orchestrator.destroy(runtime_id)
            except Exception as exc:
                error = exc.__class__.__name__[:128]
            async with self._session_factory(**session_arguments) as session:
                async with session.begin():
                    authorization = await session.scalar(
                        select(HHAuthorizationSession)
                        .where(HHAuthorizationSession.id == authorization_id)
                        .with_for_update()
                    )
                    if authorization is None or not authorization.destroy_pending:
                        continue
                    if error is None:
                        authorization.destroy_pending = False
                        authorization.destroy_last_error = None
                        authorization.destroyed_at = await session.scalar(
                            select(func.clock_timestamp())
                        )
                        acknowledged += 1
                    else:
                        authorization.destroy_attempts += 1
                        authorization.destroy_last_error = error
        return acknowledged

    async def _close_interactive_logins(self, user_id) -> None:
        async with self._interactive_lock:
            owned = [
                (session_id, login)
                for session_id, login in self._interactive_logins.items()
                if login.user_id == user_id
            ]
            for session_id, _ in owned:
                del self._interactive_logins[session_id]
        for _, login in owned:
            login.timeout_handle.cancel()
            try:
                await login.context.close()
            except Exception:
                pass

    def _schedule_interactive_expiry(self, session_id, user_id) -> None:
        asyncio.create_task(self._expire_interactive_login(session_id, user_id))

    async def _expire_interactive_login(self, session_id, user_id) -> None:
        async with self._interactive_lock:
            login = self._interactive_logins.get(session_id)
            if login is None or login.user_id != user_id:
                return
            del self._interactive_logins[session_id]
        try:
            await login.context.close()
        except Exception:
            pass

    async def _pause_for_state(
        self,
        user_id,
        state: HHAccountState,
        *,
        error_code: str,
        captcha: bool = False,
        expected_generation=None,
        expected_ciphertext_hash=None,
    ) -> bool:
        async with self._session_factory() as session:
            async with session.begin():
                user = await session.scalar(
                    select(User).where(User.id == user_id).with_for_update()
                )
                if user is None:
                    raise HHAuthenticationIncomplete("user is unavailable")
                account = await session.scalar(
                    select(HHAccount)
                    .where(HHAccount.user_id == user_id)
                    .with_for_update()
                )
                now = await session.scalar(select(func.clock_timestamp()))
                if account is None:
                    if expected_generation is not None:
                        return False
                    account = HHAccount(user_id=user_id)
                    session.add(account)
                elif (
                    expected_generation is not None
                    and (
                        account.session_generation != expected_generation
                        or account.session_ciphertext_hash
                        != expected_ciphertext_hash
                    )
                ):
                    return False
                account.state = state
                account.last_error_code = error_code
                account.captcha_detected_at = now if captcha else None
                await session.execute(
                    update(SearchProfile)
                    .where(SearchProfile.user_id == user_id)
                    .values(is_active=False, next_run_at=None)
                )
                await session.flush()
                session.add(
                    AuditEvent(
                        user_id=user_id,
                        actor_user_id=user_id,
                        event_type="hh_session_%s" % error_code,
                        entity_type="hh_account",
                        entity_id=account.id,
                    )
                )
                return True
