"""Tenant-isolated HH browser authorization and encrypted session persistence."""

import asyncio
import json
import secrets
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Dict, Protocol
from urllib.parse import urlsplit
from urllib.parse import quote

from sqlalchemy import func, select, update

from app.enums import HHAccountState, UserState
from app.models import (
    AuditEvent,
    HHAccount,
    HHLoginToken,
    SearchProfile,
    User,
)
from app.security import decrypt_bytes, encrypt_bytes, hash_token


LOGIN_TOKEN_TTL = timedelta(minutes=15)
MAX_STORAGE_STATE_BYTES = 1024 * 1024
HH_HOME_URL = "https://hh.ru/"

AUTHENTICATED_SELECTORS = (
    '[data-qa="mainmenu_applicantProfile"]',
    '[data-qa="applicant-profile"]',
    'a[data-qa="resumes-link"]',
)
CAPTCHA_SELECTORS = (
    '[data-qa*="captcha"]',
    '[class*="captcha"]',
    'iframe[src*="captcha"]',
    'input[name*="captcha"]',
    'text="Введите код с картинки"',
    'text="Подтвердите, что вы не робот"',
)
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


class HHSessionStateInvalid(ValueError):
    """A Playwright storage-state payload is malformed or unreasonably large."""


class HHBrowserUnavailable(HHAuthenticationIncomplete):
    """No isolated interactive browser is configured for the web login route."""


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


def _serialize_storage_state(state_json: Any) -> bytes:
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
    for origin in origins:
        if set(origin) != {"origin", "localStorage"}:
            raise HHSessionStateInvalid("storage state origin is malformed")
        parts = urlsplit(origin["origin"]) if isinstance(origin["origin"], str) else None
        if (
            parts is None
            or parts.scheme != "https"
            or parts.hostname is None
            or (
                parts.hostname.lower() != "hh.ru"
                and not parts.hostname.lower().endswith(".hh.ru")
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
    normalized = {"cookies": cookies, "origins": origins}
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


class HHSessions:
    """Keep login tokens, browser state, and recovery transitions tenant-bound."""

    def __init__(
        self,
        session_factory,
        *,
        public_base_url: str,
        browser: BrowserProtocol = None,
        interactive_session_ttl_seconds: float = 15 * 60,
    ):
        try:
            public_parts = urlsplit(public_base_url)
            valid_public_origin = (
                public_parts.scheme == "https"
                and public_parts.hostname is not None
                and public_parts.username is None
                and public_parts.password is None
                and public_parts.path in ("", "/")
                and not public_parts.query
                and not public_parts.fragment
            )
        except (AttributeError, TypeError, ValueError):
            valid_public_origin = False
        if not valid_public_origin:
            raise ValueError("public_base_url must be an absolute HTTPS origin")
        if not isinstance(interactive_session_ttl_seconds, (int, float)) or not (
            0 < interactive_session_ttl_seconds <= 15 * 60
        ):
            raise ValueError(
                "interactive_session_ttl_seconds must be within 15 minutes"
            )
        self._session_factory = session_factory
        self._public_base_url = public_base_url.rstrip("/")
        self._browser = browser
        self._interactive_session_ttl_seconds = interactive_session_ttl_seconds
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

    async def save_verified_storage_state(self, user_id, state_json) -> None:
        """Encrypt validated Playwright state after the caller verified login."""

        user_id = _internal_user_id(user_id)
        serialized = _serialize_storage_state(state_json)
        encrypted = encrypt_bytes(user_id, serialized)
        async with self._session_factory() as session:
            async with session.begin():
                user = await session.scalar(
                    select(User).where(User.id == user_id).with_for_update()
                )
                if user is None or user.state not in HH_AUTH_ALLOWED_USER_STATES:
                    raise HHAuthenticationIncomplete("user is unavailable")
                account = await session.scalar(
                    select(HHAccount)
                    .where(HHAccount.user_id == user_id)
                    .with_for_update()
                )
                now = await session.scalar(select(func.clock_timestamp()))
                if account is None:
                    account = HHAccount(user_id=user_id)
                    session.add(account)
                account.encrypted_session = encrypted
                account.state = HHAccountState.CONNECTED
                account.session_expires_at = now + timedelta(days=30)
                account.last_connected_at = now
                account.last_error_code = None
                account.captcha_detected_at = None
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

    async def load_storage_state(self, user_id) -> Dict[str, Any]:
        """Decrypt one owner's storage state and revalidate its JSON contract."""

        user_id = _internal_user_id(user_id)
        async with self._session_factory() as session:
            envelope = await session.scalar(
                select(HHAccount.encrypted_session).where(
                    HHAccount.user_id == user_id
                )
            )
        if not envelope:
            raise HHSessionStateInvalid("HH session is unavailable")
        try:
            plaintext = decrypt_bytes(user_id, envelope)
            encoded = _serialize_storage_state(plaintext.decode("utf-8"))
            return json.loads(encoded.decode("utf-8"))
        except HHSessionStateInvalid:
            raise
        except Exception as exc:
            raise HHSessionStateInvalid("HH session cannot be decrypted") from exc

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
        if not await _has_any_visible(page, AUTHENTICATED_SELECTORS):
            raise HHAuthenticationIncomplete(
                "HH authenticated applicant marker is absent"
            )
        await self.save_verified_storage_state(user_id, state_json)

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

    async def begin_web_login(self, user_id, session_id: str) -> None:
        """Open one owner-bound context without accepting credential payloads."""

        user_id = _internal_user_id(user_id)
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

    async def complete_web_login(self, user_id, session_id: str) -> None:
        """Finalize exactly the context owned by the protected web session."""

        user_id = _internal_user_id(user_id)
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

    async def validate_saved_session(self, user_id, browser) -> bool:
        """Validate saved state in a fresh context and isolate all failure effects."""

        user_id = _internal_user_id(user_id)
        try:
            state = await self.load_storage_state(user_id)
        except HHSessionStateInvalid:
            await self._pause_for_state(
                user_id,
                HHAccountState.REAUTH_REQUIRED,
                error_code="reauth_required",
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
                )
                return False
            if not await _has_any_visible(page, AUTHENTICATED_SELECTORS):
                await self._pause_for_state(
                    user_id,
                    HHAccountState.REAUTH_REQUIRED,
                    error_code="reauth_required",
                )
                return False
            return True
        finally:
            await context.close()

    async def disconnect(self, user_id) -> None:
        """Destroy only the owner's session and pause owned profiles atomically."""

        user_id = _internal_user_id(user_id)
        await self._close_interactive_logins(user_id)
        async with self._session_factory() as session:
            async with session.begin():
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
                    account = HHAccount(user_id=user_id)
                    session.add(account)
                account.encrypted_session = None
                account.session_expires_at = None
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
    ) -> None:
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
                    account = HHAccount(user_id=user_id)
                    session.add(account)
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
