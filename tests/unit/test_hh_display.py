import json
import uuid
from datetime import datetime, timezone

import httpx
import pytest

from app.services.hh_display import (
    DisplaySessionRequest,
    HTTPDisplayOrchestrator,
)


@pytest.mark.asyncio
async def test_private_orchestrator_client_returns_only_canonical_public_display_url(
    caplog,
):
    requests = []

    async def handler(request):
        requests.append(request)
        return httpx.Response(
            201,
            json={
                "runtime_id": "runtime-123",
                "display_url": (
                    "https://display.example.test/session/runtime-123"
                    "#access=one-time-display-secret"
                ),
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    orchestrator = HTTPDisplayOrchestrator(
        "http://127.0.0.1:8099",
        "orchestrator-secret-" + "x" * 32,
        "https://display.example.test",
        client=client,
    )
    request = DisplaySessionRequest(
        authorization_session_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        generation=1,
        expires_at=datetime.now(timezone.utc),
    )

    handle = await orchestrator.create(request)

    assert handle.runtime_id == "runtime-123"
    assert handle.display_url.startswith("https://display.example.test/")
    assert requests[0].url == httpx.URL("http://127.0.0.1:8099/v1/hh-sessions")
    assert requests[0].headers["authorization"].startswith("Bearer ")
    assert "one-time-display-secret" not in caplog.text
    await client.aclose()


@pytest.mark.asyncio
async def test_orchestrator_rejects_cross_origin_display_url():
    async def handler(_request):
        return httpx.Response(
            201,
            json={
                "runtime_id": "runtime-123",
                "display_url": "https://evil.example/session/opaque#access=secret",
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    orchestrator = HTTPDisplayOrchestrator(
        "http://127.0.0.1:8099",
        "x" * 32,
        "https://display.example.test",
        client=client,
    )
    with pytest.raises(ValueError):
        await orchestrator.create(
            DisplaySessionRequest(
                authorization_session_id=uuid.uuid4(),
                user_id=uuid.uuid4(),
                generation=1,
                expires_at=datetime.now(timezone.utc),
            )
        )
    await client.aclose()
