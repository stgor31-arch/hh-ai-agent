"""Private control-plane client for isolated HH remote-display containers.

Credential keystrokes and pixels travel between the browser and the dedicated
display gateway.  This client handles lifecycle metadata and the final browser
snapshot only; it never proxies VNC/CDP traffic.
"""

import asyncio
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, FrozenSet, Optional, Protocol
from urllib.parse import parse_qs, urlsplit

import httpx

from app.security import canonical_https_origin
from app.hh_runtime_ids import is_valid_runtime_id


@dataclass(frozen=True)
class DisplaySessionRequest:
    authorization_session_id: uuid.UUID
    user_id: uuid.UUID
    generation: int
    expires_at: datetime


@dataclass(frozen=True)
class DisplaySessionHandle:
    runtime_id: str
    display_url: str
    authorization_session_id: Optional[uuid.UUID] = None


@dataclass(frozen=True)
class DisplaySnapshot:
    current_url: str
    visible_markers: FrozenSet[str]
    storage_state: Dict[str, Any]
    account_identity: str


class DisplayOrchestrator(Protocol):
    async def create(self, request: DisplaySessionRequest) -> DisplaySessionHandle:
        ...

    async def snapshot(self, runtime_id: str) -> DisplaySnapshot:
        ...

    async def destroy(self, runtime_id: str) -> None:
        ...

    async def aclose(self) -> None:
        ...


class DisplayDestructionPending(RuntimeError):
    """The orchestrator has not provided positive runtime absence evidence."""


class HTTPDisplayOrchestrator:
    """Call a private, separately privileged container orchestrator."""

    def __init__(
        self,
        base_url: str,
        bearer_token: str,
        public_display_origin: str,
        *,
        client: Optional[httpx.AsyncClient] = None,
        destroy_poll_attempts: int = 5,
        destroy_poll_interval_seconds: float = 0.2,
    ):
        parts = urlsplit(base_url)
        if (
            parts.username is not None
            or parts.password is not None
            or parts.query
            or parts.fragment
            or parts.path not in ("", "/")
            or not parts.hostname
            or not (
                parts.scheme == "https"
                or (
                    parts.scheme == "http"
                    and parts.hostname in ("127.0.0.1", "::1", "localhost")
                )
            )
        ):
            raise ValueError("orchestrator URL must be HTTPS or loopback HTTP")
        if not isinstance(bearer_token, str) or len(bearer_token) < 32:
            raise ValueError("orchestrator bearer token is too short")
        self._base_url = base_url.rstrip("/")
        self._bearer_token = bearer_token
        self._display_origin = canonical_https_origin(public_display_origin)
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(15.0, connect=3.0),
            follow_redirects=False,
        )
        self._owns_client = client is None
        if (
            isinstance(destroy_poll_attempts, bool)
            or not isinstance(destroy_poll_attempts, int)
            or not 1 <= destroy_poll_attempts <= 20
        ):
            raise ValueError("destroy poll attempts must be between 1 and 20")
        if (
            isinstance(destroy_poll_interval_seconds, bool)
            or not isinstance(destroy_poll_interval_seconds, (int, float))
            or not 0 <= destroy_poll_interval_seconds <= 5
        ):
            raise ValueError("destroy poll interval is outside safe bounds")
        self._destroy_poll_attempts = destroy_poll_attempts
        self._destroy_poll_interval_seconds = float(
            destroy_poll_interval_seconds
        )

    def _headers(self):
        return {
            "Authorization": "Bearer %s" % self._bearer_token,
            "Content-Type": "application/json",
        }

    async def create(self, request: DisplaySessionRequest) -> DisplaySessionHandle:
        response = await self._client.post(
            self._base_url + "/v1/hh-sessions",
            headers=self._headers(),
            json={
                "authorization_session_id": str(request.authorization_session_id),
                "user_id": str(request.user_id),
                "generation": request.generation,
                "expires_at": request.expires_at.isoformat(),
            },
        )
        response.raise_for_status()
        payload = response.json()
        runtime_id = payload.get("runtime_id")
        display_url = payload.get("display_url")
        if not is_valid_runtime_id(runtime_id):
            raise ValueError("orchestrator returned an invalid runtime ID")
        self._validate_display_url(runtime_id, display_url)
        return DisplaySessionHandle(
            runtime_id=runtime_id,
            display_url=display_url,
            authorization_session_id=request.authorization_session_id,
        )

    async def snapshot(self, runtime_id: str) -> DisplaySnapshot:
        self._validate_runtime_id(runtime_id)
        response = await self._client.post(
            "%s/v1/hh-sessions/%s/snapshot" % (self._base_url, runtime_id),
            headers=self._headers(),
            content=b"",
        )
        response.raise_for_status()
        payload = response.json()
        markers = payload.get("visible_markers")
        state = payload.get("storage_state")
        account_identity = payload.get("account_identity")
        if (
            not isinstance(payload.get("current_url"), str)
            or not isinstance(markers, list)
            or any(not isinstance(marker, str) for marker in markers)
            or not isinstance(state, dict)
            or not isinstance(account_identity, str)
        ):
            raise ValueError("orchestrator returned an invalid browser snapshot")
        return DisplaySnapshot(
            current_url=payload["current_url"],
            visible_markers=frozenset(markers),
            storage_state=state,
            account_identity=account_identity,
        )

    async def destroy(self, runtime_id: str) -> None:
        self._validate_runtime_id(runtime_id)
        resource_url = "%s/v1/hh-sessions/%s" % (
            self._base_url,
            runtime_id,
        )
        response = await self._client.delete(
            resource_url,
            headers=self._headers(),
        )
        if response.status_code in (200, 204, 404):
            return
        if response.status_code != 202:
            response.raise_for_status()
        for _ in range(self._destroy_poll_attempts):
            await asyncio.sleep(self._destroy_poll_interval_seconds)
            status = await self._client.get(
                resource_url,
                headers=self._headers(),
            )
            if status.status_code == 404:
                return
            if status.status_code not in (200, 202):
                status.raise_for_status()
        raise DisplayDestructionPending(
            "runtime destruction lacks positive absence evidence"
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _validate_runtime_id(self, runtime_id):
        if not is_valid_runtime_id(runtime_id):
            raise ValueError("invalid runtime ID")

    def _validate_display_url(self, runtime_id, display_url):
        if not isinstance(display_url, str):
            raise ValueError("orchestrator returned an invalid display URL")
        parts = urlsplit(display_url)
        origin = canonical_https_origin(
            "%s://%s" % (parts.scheme, parts.netloc)
        )
        fragment = parse_qs(parts.fragment, strict_parsing=True)
        if (
            origin != self._display_origin
            or parts.path != "/session/%s" % runtime_id
            or parts.query
            or set(fragment) != {"access"}
            or len(fragment["access"]) != 1
            or len(fragment["access"][0]) < 20
        ):
            raise ValueError("orchestrator returned an invalid display URL")
