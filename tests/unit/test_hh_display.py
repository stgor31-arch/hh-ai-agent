import json
import asyncio
import uuid
from datetime import datetime, timezone

import httpx
import pytest

from app.services.hh_display import (
    DisplayDestructionPending,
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


@pytest.mark.asyncio
async def test_destroy_202_forever_is_pending_not_positive_ack():
    requests = []

    async def handler(request):
        requests.append(request.method)
        return httpx.Response(202)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    orchestrator = HTTPDisplayOrchestrator(
        "http://127.0.0.1:8099",
        "x" * 32,
        "https://display.example.test",
        client=client,
        destroy_poll_attempts=2,
        destroy_poll_interval_seconds=0,
    )

    with pytest.raises(DisplayDestructionPending):
        await orchestrator.destroy("runtime-123")

    assert requests == ["DELETE", "GET", "GET"]
    await client.aclose()


@pytest.mark.asyncio
async def test_destroy_202_then_404_is_positive_absence_evidence():
    statuses = iter((202, 200, 404))

    async def handler(_request):
        return httpx.Response(next(statuses))

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    orchestrator = HTTPDisplayOrchestrator(
        "http://127.0.0.1:8099",
        "x" * 32,
        "https://display.example.test",
        client=client,
        destroy_poll_attempts=3,
        destroy_poll_interval_seconds=0,
    )

    await orchestrator.destroy("runtime-123")
    await client.aclose()


@pytest.mark.asyncio
async def test_destroy_poll_cancellation_propagates_without_positive_ack():
    entered = asyncio.Event()

    async def handler(request):
        if request.method == "DELETE":
            return httpx.Response(202)
        entered.set()
        await asyncio.Event().wait()

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    orchestrator = HTTPDisplayOrchestrator(
        "http://127.0.0.1:8099",
        "x" * 32,
        "https://display.example.test",
        client=client,
        destroy_poll_attempts=3,
        destroy_poll_interval_seconds=0,
    )
    task = asyncio.create_task(orchestrator.destroy("runtime-123"))
    await entered.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    await client.aclose()


@pytest.mark.asyncio
async def test_destroy_poll_timeout_propagates_without_positive_ack():
    async def handler(request):
        if request.method == "DELETE":
            return httpx.Response(202)
        raise httpx.ReadTimeout("injected timeout", request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    orchestrator = HTTPDisplayOrchestrator(
        "http://127.0.0.1:8099",
        "x" * 32,
        "https://display.example.test",
        client=client,
        destroy_poll_attempts=2,
        destroy_poll_interval_seconds=0,
    )

    with pytest.raises(httpx.ReadTimeout):
        await orchestrator.destroy("runtime-123")
    await client.aclose()
