"""Public HTTPS gateway for one-time noVNC access and opaque WS relay."""

import asyncio
import hashlib
import hmac
import json
import os
import secrets
from datetime import datetime, timezone
from pathlib import Path

import aiohttp
from fastapi import FastAPI, HTTPException, Request, Response, WebSocket
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

from app.hh_runtime_ids import is_valid_runtime_id
from app.security import canonical_https_origin

from .gateway_store import (
    GatewayLeaseActive,
    GatewayTokenUnavailable,
    RedisGatewayRegistry,
)


COOKIE_NAME = "__Host-hh_display"
MAX_REDEEM_BODY = 2048
COOKIE_VERSION = "v1"


async def _read_capped(request, limit):
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise HTTPException(400, "display session unavailable")
        body.extend(chunk)
    return bytes(body)


def _headers(response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Strict-Transport-Security"] = "max-age=31536000"
    return response


def _cookie_key(value):
    if isinstance(value, str):
        value = value.encode("utf-8")
    if not isinstance(value, bytes) or len(value) < 32:
        raise ValueError("gateway cookie signing key is too short")
    return value


def _encode_display_cookie(key, runtime_id, grant, expires_at):
    expiry = str(int(expires_at.timestamp()))
    payload = ".".join((COOKIE_VERSION, runtime_id, expiry, grant))
    signature = hmac.new(key, payload.encode(), hashlib.sha256).hexdigest()
    return payload + "." + signature


def _decode_display_cookie(key, value, runtime_id):
    try:
        version, cookie_runtime, expiry, grant, signature = value.split(".", 4)
        payload = ".".join((version, cookie_runtime, expiry, grant))
        expected = hmac.new(key, payload.encode(), hashlib.sha256).hexdigest()
        if (
            version != COOKIE_VERSION
            or cookie_runtime != runtime_id
            or not hmac.compare_digest(signature, expected)
        ):
            raise ValueError
        expires_at = datetime.fromtimestamp(int(expiry), timezone.utc)
    except (AttributeError, TypeError, ValueError, OverflowError) as exc:
        raise ValueError("invalid display cookie") from exc
    return grant, expires_at


def create_gateway_app(
    registry,
    *,
    public_origin,
    novnc_root=None,
    upstream_connector=None,
    revalidate_seconds=1.0,
    store_timeout=1.0,
    lease_wait_seconds=4.0,
    cookie_signing_key=None,
    approved_https_ports=(443,),
):
    origin = canonical_https_origin(
        public_origin, approved_ports=approved_https_ports
    )
    signing_key = _cookie_key(cookie_signing_key)
    if (
        store_timeout <= 0
        or revalidate_seconds <= 0
        or lease_wait_seconds <= 0
    ):
        raise ValueError("gateway timeouts must be positive")

    async def store_call(awaitable):
        return await asyncio.wait_for(awaitable, timeout=store_timeout)

    async def acquire_connection(runtime_id, grant, lease_id, now):
        deadline = asyncio.get_running_loop().time() + lease_wait_seconds
        while True:
            try:
                return await store_call(
                    registry.acquire_connection(
                        runtime_id, grant, lease_id, now
                    )
                )
            except GatewayLeaseActive:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise
                await asyncio.sleep(min(revalidate_seconds, remaining))
                now = datetime.now(timezone.utc)
    app = FastAPI(
        title="HH one-time display gateway",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    root = Path(novnc_root or "/usr/share/novnc")
    if root.is_dir():
        app.mount("/novnc", StaticFiles(directory=str(root)), name="novnc")

    @app.get("/assets/hh-display.js", include_in_schema=False)
    async def display_client():
        script = r"""
import RFB from "/novnc/core/rfb.js";
const status = document.querySelector("#status");
const runtimeId = location.pathname.split("/").filter(Boolean).pop();
const access = new URLSearchParams(location.hash.slice(1)).get("access");
history.replaceState(null, "", location.pathname);
const connect = () => {
  const scheme = location.protocol === "https:" ? "wss" : "ws";
  new RFB(document.querySelector("#screen"),
    scheme + "://" + location.host + location.pathname + "/ws");
  status.remove();
};
if (!/^runtime-[A-Za-z0-9_]{1,96}$/.test(runtimeId)) {
  status.textContent = "Unavailable.";
} else if (access) {
  fetch(location.pathname + "/redeem", {
      method: "POST", credentials: "same-origin",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({access})
    }).then(r => {
      if (r.ok || r.status === 409 || r.status === 410) {
        connect();
        return;
      }
      throw new Error();
    }).catch(() => { status.textContent = "Unavailable."; });
} else {
  connect();
}
"""
        response = Response(script, media_type="application/javascript")
        response.headers["Content-Security-Policy"] = "default-src 'none'"
        return _headers(response)

    @app.get("/session/{runtime_id}", response_class=HTMLResponse)
    async def landing(runtime_id: str):
        if not is_valid_runtime_id(runtime_id):
            raise HTTPException(404)
        html = """<!doctype html><html><head>
<meta charset="utf-8"><meta name="referrer" content="no-referrer">
<title>Secure HH.ru browser</title></head>
<body><div id="screen"></div><p id="status">Connecting…</p>
<script type="module" src="/assets/hh-display.js"></script></body></html>"""
        response = HTMLResponse(html)
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; script-src 'self'; connect-src 'self'; "
            "style-src 'self'; img-src 'self' data:; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        return _headers(response)

    @app.post("/session/{runtime_id}/redeem", status_code=204)
    async def redeem(runtime_id: str, request: Request):
        if not is_valid_runtime_id(runtime_id):
            raise HTTPException(404)
        if request.headers.get("origin") != origin:
            raise HTTPException(403, "display session unavailable")
        raw = await _read_capped(request, MAX_REDEEM_BODY)
        try:
            body = json.loads(raw)
            access = body["access"]
            if (
                set(body) != {"access"}
                or not isinstance(access, str)
                or not (20 <= len(access) <= 512)
            ):
                raise ValueError
            redeemed = await store_call(
                registry.redeem(
                    runtime_id, access, datetime.now(timezone.utc)
                )
            )
        except asyncio.TimeoutError as exc:
            raise HTTPException(503, "display session unavailable") from exc
        except GatewayTokenUnavailable as exc:
            raise HTTPException(410, "display session unavailable") from exc
        except (KeyError, TypeError, ValueError) as exc:
            raise HTTPException(400, "display session unavailable") from exc
        response = Response(status_code=204)
        response.set_cookie(
            COOKIE_NAME,
            _encode_display_cookie(
                signing_key,
                runtime_id,
                redeemed.grant,
                redeemed.expires_at,
            ),
            max_age=max(
                1,
                int(
                    (
                        redeemed.expires_at - datetime.now(timezone.utc)
                    ).total_seconds()
                ),
            ),
            secure=True,
            httponly=True,
            samesite="strict",
            path="/",
        )
        return _headers(response)

    @app.websocket("/session/{runtime_id}/ws")
    async def websocket_proxy(websocket: WebSocket, runtime_id: str):
        if (
            not is_valid_runtime_id(runtime_id)
            or websocket.headers.get("origin") != origin
        ):
            await websocket.close(code=4403)
            return
        cookie = websocket.cookies.get(COOKIE_NAME, "")
        lease_id = secrets.token_urlsafe(24)
        try:
            grant, local_expiry = _decode_display_cookie(
                signing_key, cookie, runtime_id
            )
            current = datetime.now(timezone.utc)
            if local_expiry <= current:
                raise ValueError
            authorization = await acquire_connection(
                runtime_id, grant, lease_id, current
            )
            if int(authorization.expires_at.timestamp()) != int(
                local_expiry.timestamp()
            ):
                raise ValueError
        except Exception:
            await websocket.close(code=4401)
            return
        try:
            await websocket.accept()
            async with aiohttp.ClientSession(
                connector=upstream_connector,
                connector_owner=upstream_connector is None,
            ) as session:
                async with session.ws_connect(
                    authorization.target,
                    autoping=True,
                    max_msg_size=2 * 1024 * 1024,
                    timeout=min(
                        store_timeout,
                        max(
                            0.1,
                            (
                                local_expiry - datetime.now(timezone.utc)
                            ).total_seconds(),
                        ),
                    ),
                ) as upstream:

                    async def connection_guard():
                        while True:
                            await asyncio.sleep(revalidate_seconds)
                            try:
                                current = datetime.now(timezone.utc)
                                if current >= local_expiry:
                                    raise ValueError
                                renewed = await store_call(
                                    registry.renew_connection(
                                        runtime_id,
                                        grant,
                                        lease_id,
                                        current,
                                    )
                                )
                                if (
                                    int(renewed.expires_at.timestamp())
                                    != int(local_expiry.timestamp())
                                ):
                                    raise ValueError
                            except Exception:
                                await websocket.close(code=4401)
                                await upstream.close()
                                return

                    async def client_to_upstream():
                        while True:
                            message = await websocket.receive()
                            if message["type"] == "websocket.disconnect":
                                break
                            data = message.get("bytes")
                            if data is None:
                                await websocket.close(code=1003)
                                break
                            await upstream.send_bytes(data)

                    async def upstream_to_client():
                        async for message in upstream:
                            if message.type == aiohttp.WSMsgType.BINARY:
                                await websocket.send_bytes(message.data)
                            elif message.type in (
                                aiohttp.WSMsgType.CLOSE,
                                aiohttp.WSMsgType.CLOSED,
                                aiohttp.WSMsgType.ERROR,
                            ):
                                break

                    tasks = [
                        asyncio.create_task(client_to_upstream()),
                        asyncio.create_task(upstream_to_client()),
                        asyncio.create_task(connection_guard()),
                    ]
                    done, pending = await asyncio.wait(
                        tasks, return_when=asyncio.FIRST_COMPLETED
                    )
                    for task in pending:
                        task.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                    await asyncio.gather(*done, return_exceptions=True)
        finally:
            try:
                await store_call(
                    registry.release_connection(runtime_id, lease_id)
                )
            except Exception:
                pass

    @app.get("/health", include_in_schema=False)
    async def health():
        try:
            await store_call(registry.health())
        except Exception as exc:
            raise HTTPException(503, "unavailable") from exc
        return Response(status_code=204)

    return app


def main():
    import uvicorn
    from redis.asyncio import Redis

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
    cookie_key = Path(os.environ["HH_GATEWAY_COOKIE_KEY_FILE"]).read_bytes()
    store_timeout = float(os.environ.get("HH_GATEWAY_STORE_TIMEOUT", "1"))
    app = create_gateway_app(
        RedisGatewayRegistry(
            redis,
            lease_seconds=float(
                os.environ.get("HH_GATEWAY_LEASE_SECONDS", "3")
            ),
            operation_timeout=store_timeout,
        ),
        public_origin=os.environ["HH_DISPLAY_PUBLIC_ORIGIN"],
        cookie_signing_key=cookie_key,
        store_timeout=store_timeout,
        lease_wait_seconds=float(
            os.environ.get("HH_GATEWAY_LEASE_WAIT_SECONDS", "4")
        ),
    )
    uvicorn.run(app, host="0.0.0.0", port=8443, proxy_headers=True)


if __name__ == "__main__":
    main()
