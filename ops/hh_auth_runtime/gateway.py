"""Public HTTPS gateway for one-time noVNC access and opaque WS relay."""

import asyncio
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

from .gateway_store import GatewayTokenUnavailable, RedisGatewayRegistry


COOKIE_NAME = "__Host-hh_display"
MAX_REDEEM_BODY = 2048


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


def create_gateway_app(
    registry,
    *,
    public_origin,
    novnc_root=None,
    upstream_connector=None,
    revalidate_seconds=1.0,
    approved_https_ports=(443,),
):
    origin = canonical_https_origin(
        public_origin, approved_ports=approved_https_ports
    )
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
if (!access || !/^runtime-[A-Za-z0-9_]{1,96}$/.test(runtimeId)) {
  status.textContent = "Unavailable.";
} else {
  fetch(location.pathname + "/redeem", {
    method: "POST", credentials: "same-origin",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({access})
  }).then(r => {
    if (!r.ok) throw new Error();
    const scheme = location.protocol === "https:" ? "wss" : "ws";
    new RFB(document.querySelector("#screen"),
      scheme + "://" + location.host + "/ws/" + encodeURIComponent(runtimeId));
    status.remove();
  }).catch(() => { status.textContent = "Unavailable."; });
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
            grant = await registry.redeem(
                runtime_id, access, datetime.now(timezone.utc)
            )
        except GatewayTokenUnavailable as exc:
            raise HTTPException(410, "display session unavailable") from exc
        except (KeyError, TypeError, ValueError) as exc:
            raise HTTPException(400, "display session unavailable") from exc
        response = Response(status_code=204)
        response.set_cookie(
            COOKIE_NAME,
            "%s.%s" % (runtime_id, grant),
            max_age=15 * 60,
            secure=True,
            httponly=True,
            samesite="strict",
            path="/",
        )
        return _headers(response)

    @app.websocket("/ws/{runtime_id}")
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
            cookie_runtime, grant = cookie.split(".", 1)
            if cookie_runtime != runtime_id:
                raise ValueError
            target = await registry.acquire_connection(
                runtime_id, grant, lease_id, datetime.now(timezone.utc)
            )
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
                    target, autoping=True, max_msg_size=2 * 1024 * 1024
                ) as upstream:

                    async def connection_guard():
                        while True:
                            await asyncio.sleep(revalidate_seconds)
                            try:
                                await registry.validate_connection(
                                    runtime_id,
                                    grant,
                                    lease_id,
                                    datetime.now(timezone.utc),
                                )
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
            await registry.release_connection(runtime_id, lease_id)

    @app.get("/health", include_in_schema=False)
    async def health():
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
        os.environ["HH_GATEWAY_REDIS_URL"], password=password
    )
    app = create_gateway_app(
        RedisGatewayRegistry(redis),
        public_origin=os.environ["HH_DISPLAY_PUBLIC_ORIGIN"],
    )
    uvicorn.run(app, host="0.0.0.0", port=8443, proxy_headers=True)


if __name__ == "__main__":
    main()
