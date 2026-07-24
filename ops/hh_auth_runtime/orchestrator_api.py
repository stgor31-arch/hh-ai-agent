"""Authenticated private HTTP API for the privileged runtime orchestrator."""

import asyncio
import hmac
import os
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Response
from pydantic import BaseModel


class CreateRuntimeBody(BaseModel):
    authorization_session_id: str
    user_id: str
    generation: int
    expires_at: datetime


def create_orchestrator_app(orchestrator, *, bearer_token, reap_interval=5):
    if not isinstance(bearer_token, str) or len(bearer_token) < 32:
        raise ValueError("orchestrator bearer token is too short")

    def authorize(value):
        expected = "Bearer " + bearer_token
        if not hmac.compare_digest(value or "", expected):
            raise HTTPException(401, "unavailable")

    def require_auth(authorization: str = Header(default="")):
        authorize(authorization)

    @asynccontextmanager
    async def lifespan(_app):
        async def loop():
            while True:
                await asyncio.sleep(reap_interval)
                try:
                    await orchestrator.reap()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    continue

        task = asyncio.create_task(loop())
        try:
            yield
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    app = FastAPI(
        title="HH privileged runtime orchestrator",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )

    @app.post("/v1/hh-sessions", status_code=201)
    async def create_runtime(
        body: CreateRuntimeBody, _authorized=Depends(require_auth)
    ):
        del _authorized
        try:
            handle = await orchestrator.create(
                authorization_session_id=body.authorization_session_id,
                user_id=body.user_id,
                generation=body.generation,
                expires_at=body.expires_at,
            )
        except (TypeError, ValueError) as exc:
            raise HTTPException(400, "invalid runtime request") from exc
        return {
            "runtime_id": handle.runtime_id,
            "display_url": handle.display_url,
        }

    @app.post("/v1/hh-sessions/{runtime_id}/snapshot")
    async def snapshot_runtime(
        runtime_id: str, _authorized=Depends(require_auth)
    ):
        del _authorized
        try:
            return await orchestrator.snapshot(runtime_id)
        except KeyError as exc:
            raise HTTPException(404, "runtime unavailable") from exc

    @app.delete("/v1/hh-sessions/{runtime_id}", status_code=202)
    async def destroy_runtime(
        runtime_id: str, _authorized=Depends(require_auth)
    ):
        del _authorized
        destroyed = await orchestrator.destroy(runtime_id)
        return {"acknowledged": destroyed}

    @app.get("/health", include_in_schema=False)
    async def health():
        if not await orchestrator.health():
            raise HTTPException(503, "unavailable")
        return Response(status_code=204)

    return app


def main():
    import uvicorn

    from redis.asyncio import Redis

    from .engine import DockerRuntimeEngine
    from .gateway_store import RedisGatewayRegistry
    from .orchestrator import PrivilegedOrchestrator, RuntimeLedger

    if os.environ.get("WEB_CONCURRENCY", "1") != "1":
        raise RuntimeError("privileged orchestrator requires exactly one worker")
    password_path = os.environ.get("HH_REDIS_PASSWORD_FILE")
    password = (
        Path(password_path).read_text().strip() if password_path else None
    )
    redis = Redis.from_url(
        os.environ["HH_GATEWAY_REDIS_URL"],
        password=password,
        socket_connect_timeout=float(
            os.environ.get("HH_REDIS_CONNECT_TIMEOUT", "1")
        ),
        socket_timeout=float(os.environ.get("HH_REDIS_SOCKET_TIMEOUT", "1")),
    )
    store_timeout = float(os.environ.get("HH_GATEWAY_STORE_TIMEOUT", "1"))
    registry = RedisGatewayRegistry(redis, operation_timeout=store_timeout)
    engine = DockerRuntimeEngine(
        browser_image=os.environ["HH_BROWSER_IMAGE"],
        gateway_container=os.environ.get(
            "HH_GATEWAY_CONTAINER", "hh-display-gateway"
        ),
        egress_proxy_container=os.environ.get(
            "HH_EGRESS_CONTAINER", "hh-egress-proxy"
        ),
    )
    orchestrator = PrivilegedOrchestrator(
        engine,
        registry,
        RuntimeLedger(os.environ.get("HH_ORCHESTRATOR_DB", "/var/lib/hh/state.db")),
        public_display_origin=os.environ["HH_DISPLAY_PUBLIC_ORIGIN"],
        gateway_timeout=store_timeout,
    )
    app = create_orchestrator_app(
        orchestrator, bearer_token=os.environ["HH_ORCHESTRATOR_TOKEN"]
    )
    uvicorn.run(app, host="0.0.0.0", port=8099, proxy_headers=False)


if __name__ == "__main__":
    main()
