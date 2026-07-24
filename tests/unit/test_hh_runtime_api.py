import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from ops.hh_auth_runtime.egress_proxy import HHEgressProxy
from ops.hh_auth_runtime.gateway import create_gateway_app
from ops.hh_auth_runtime.gateway_store import InMemoryGatewayRegistry
from ops.hh_auth_runtime.orchestrator import (
    InMemoryRuntimeEngine,
    PrivilegedOrchestrator,
    RuntimeLedger,
)
from ops.hh_auth_runtime.orchestrator_api import create_orchestrator_app
from ops.hh_auth_runtime.policy import EgressPolicy


@pytest.mark.asyncio
async def test_private_orchestrator_api_requires_bearer_and_exposes_exact_lifecycle():
    now = datetime.now(timezone.utc)
    registry = InMemoryGatewayRegistry()
    orchestrator = PrivilegedOrchestrator(
        InMemoryRuntimeEngine(),
        registry,
        RuntimeLedger(":memory:"),
        public_display_origin="https://display.example.test",
        runtime_id_factory=lambda: "runtime-1",
        access_token_factory=lambda: "display-access-token-with-entropy",
    )
    app = create_orchestrator_app(
        orchestrator, bearer_token="orchestrator-token-" + "x" * 32
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://orchestrator.internal"
    ) as client:
        denied = await client.post("/v1/hh-sessions", json={})
        assert denied.status_code == 401
        headers = {"Authorization": "Bearer orchestrator-token-" + "x" * 32}
        created = await client.post(
            "/v1/hh-sessions",
            headers=headers,
            json={
                "authorization_session_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
                "user_id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
                "generation": 1,
                "expires_at": (now + timedelta(minutes=10)).isoformat(),
            },
        )
        assert created.status_code == 201
        runtime_id = created.json()["runtime_id"]
        snapshot = await client.post(
            "/v1/hh-sessions/%s/snapshot" % runtime_id,
            headers=headers,
            content=b"",
        )
        assert snapshot.status_code == 200
        deleted = await client.delete(
            "/v1/hh-sessions/%s" % runtime_id, headers=headers
        )
        assert deleted.status_code == 202
        assert await registry.is_revoked(runtime_id)


@pytest.mark.asyncio
async def test_gateway_redeems_fragment_token_once_and_uses_httponly_grant_cookie():
    now = datetime.now(timezone.utc)
    registry = InMemoryGatewayRegistry(grant_factory=lambda: "opaque-grant")
    await registry.register(
        "runtime-1",
        "display-access-token-with-entropy",
        "ws://browser-runtime-1:6080/websockify?token=internal",
        now + timedelta(minutes=10),
    )
    app = create_gateway_app(
        registry, public_origin="https://display.example.test"
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="https://display.example.test"
    ) as client:
        landing = await client.get("/session/runtime-1")
        assert landing.status_code == 200
        assert "access=" not in landing.text
        redeemed = await client.post(
            "/session/runtime-1/redeem",
            headers={"Origin": "https://display.example.test"},
            json={"access": "display-access-token-with-entropy"},
        )
        assert redeemed.status_code == 204
        assert "__Host-hh_display=" in redeemed.headers["set-cookie"]
        assert "HttpOnly" in redeemed.headers["set-cookie"]
        replay = await client.post(
            "/session/runtime-1/redeem",
            headers={"Origin": "https://display.example.test"},
            json={"access": "display-access-token-with-entropy"},
        )
        assert replay.status_code == 410


@pytest.mark.asyncio
async def test_egress_proxy_resolves_and_rejects_if_any_answer_is_not_public():
    async def resolver(_host, _port, type=0):
        del type
        return [
            (2, 1, 6, "", ("93.184.216.34", 443)),
            (2, 1, 6, "", ("169.254.169.254", 443)),
        ]

    proxy = HHEgressProxy(
        EgressPolicy(("hh.ru", ".hh.ru", ".hhcdn.ru")), resolver=resolver
    )
    with pytest.raises(PermissionError):
        await proxy.resolve_allowed("api.hh.ru", 443)

    with pytest.raises(PermissionError):
        await proxy.resolve_allowed("evil.example", 443)
    with pytest.raises(PermissionError):
        await proxy.resolve_allowed("api.hh.ru", 80)
