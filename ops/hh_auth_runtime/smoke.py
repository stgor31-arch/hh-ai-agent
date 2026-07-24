"""Executable local TLS smoke for fake HH, display redemption, and WS relay."""

import asyncio
import ipaddress
import json
import ssl
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import aiohttp
from aiohttp import web
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from .engine import RuntimeEndpoints
from .gateway_store import GatewayTokenUnavailable, InMemoryGatewayRegistry
from .orchestrator import PrivilegedOrchestrator, RuntimeLedger


def _certificate(directory):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.DNSName("localhost"),
                    x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
                ]
            ),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_path = Path(directory) / "cert.pem"
    key_path = Path(directory) / "key.pem"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(cert_path), str(key_path))
    return context


async def _site(app, ssl_context=None):
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=ssl_context)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, port


class _SmokeEngine:
    def __init__(self, fake_hh_url, browser_target):
        self.fake_hh_url = fake_hh_url
        self.browser_target = browser_target
        self.fake_hh_tls = False
        self.destroyed = False

    async def launch(self, request):
        del request
        connector = aiohttp.TCPConnector(ssl=False)
        async with aiohttp.ClientSession(connector=connector) as client:
            async with client.get(self.fake_hh_url) as response:
                self.fake_hh_tls = response.status == 200
        return RuntimeEndpoints(
            display_target=self.browser_target,
            display_token="internal-display-token",
        )

    async def snapshot(self, runtime_id):
        del runtime_id
        return {
            "current_url": "https://hh.ru/applicant/resumes",
            "visible_markers": ["applicant-account", "applicant-resumes"],
            "storage_state": {"cookies": [], "origins": []},
        }

    async def destroy(self, runtime_id):
        del runtime_id
        self.destroyed = True


async def run_local_tls_smoke():
    with tempfile.TemporaryDirectory(prefix="hh-auth-tls-") as directory:
        tls = _certificate(directory)

        async def fake_hh(_request):
            return web.Response(text="fake HH applicant login")

        hh_app = web.Application()
        hh_app.router.add_get("/", fake_hh)
        hh_runner, hh_port = await _site(hh_app, tls)

        async def fake_browser(request):
            websocket = web.WebSocketResponse()
            await websocket.prepare(request)
            async for message in websocket:
                if message.type == aiohttp.WSMsgType.BINARY:
                    await websocket.send_bytes(message.data)
            return websocket

        browser_app = web.Application()
        browser_app.router.add_get("/websockify", fake_browser)
        browser_runner, browser_port = await _site(browser_app)

        registry = InMemoryGatewayRegistry(grant_factory=lambda: "smoke-grant")
        engine = _SmokeEngine(
            "https://127.0.0.1:%d/" % hh_port,
            "ws://127.0.0.1:%d/websockify" % browser_port,
        )
        orchestrator = PrivilegedOrchestrator(
            engine,
            registry,
            RuntimeLedger(":memory:"),
            public_display_origin="https://display.example.test",
            runtime_id_factory=lambda: "runtime-smoke",
            access_token_factory=lambda: "smoke-display-access-token",
        )
        now = datetime.now(timezone.utc)
        handle = await orchestrator.create(
            authorization_session_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            user_id="bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
            generation=1,
            expires_at=now + timedelta(minutes=5),
            now=now,
        )
        access = parse_qs(urlsplit(handle.display_url).fragment)["access"][0]

        async def redeem(request):
            try:
                body = await request.json()
                grant = await registry.redeem(
                    request.match_info["runtime_id"],
                    body["access"],
                    datetime.now(timezone.utc),
                )
            except GatewayTokenUnavailable:
                raise web.HTTPGone()
            response = web.Response(status=204)
            response.set_cookie(
                "__Host-hh_display",
                "%s.%s" % (request.match_info["runtime_id"], grant),
                secure=True,
                httponly=True,
                samesite="Strict",
                path="/",
            )
            return response

        async def relay(request):
            runtime_id = request.match_info["runtime_id"]
            cookie_runtime, grant = request.cookies["__Host-hh_display"].split(".", 1)
            if cookie_runtime != runtime_id:
                raise web.HTTPUnauthorized()
            target = await registry.authorize(
                runtime_id, grant, datetime.now(timezone.utc)
            )
            downstream = web.WebSocketResponse()
            await downstream.prepare(request)
            async with aiohttp.ClientSession() as client:
                async with client.ws_connect(target) as upstream:
                    async for message in downstream:
                        if message.type != aiohttp.WSMsgType.BINARY:
                            break
                        await upstream.send_bytes(message.data)
                        echoed = await upstream.receive()
                        await downstream.send_bytes(echoed.data)
            return downstream

        display_app = web.Application(client_max_size=2048)
        display_app.router.add_post("/session/{runtime_id}/redeem", redeem)
        display_app.router.add_get("/ws/{runtime_id}", relay)
        display_runner, display_port = await _site(display_app, tls)
        display_base = "https://127.0.0.1:%d" % display_port

        connector = aiohttp.TCPConnector(ssl=False)
        jar = aiohttp.CookieJar(unsafe=True)
        async with aiohttp.ClientSession(
            connector=connector, cookie_jar=jar
        ) as client:
            redeemed = await client.post(
                display_base + "/session/runtime-smoke/redeem",
                json={"access": access},
            )
            display_tls = redeemed.status == 204
            replay = await client.post(
                display_base + "/session/runtime-smoke/redeem",
                json={"access": access},
            )
            one_time = replay.status == 410
            websocket = await client.ws_connect(
                display_base + "/ws/runtime-smoke"
            )
            await websocket.send_bytes(b"\x00opaque-no-vnc-bytes")
            echoed = await websocket.receive()
            opaque = echoed.data == b"\x00opaque-no-vnc-bytes"
            await websocket.close()

        snapshot = await orchestrator.snapshot("runtime-smoke", now=now)
        await orchestrator.destroy("runtime-smoke")
        try:
            await registry.authorize(
                "runtime-smoke", "smoke-grant", datetime.now(timezone.utc)
            )
            revoked = False
        except GatewayTokenUnavailable:
            revoked = engine.destroyed

        await display_runner.cleanup()
        await browser_runner.cleanup()
        await hh_runner.cleanup()
        return {
            "fake_hh_tls": engine.fake_hh_tls,
            "display_tls": display_tls,
            "one_time_redeem": one_time,
            "opaque_websocket": opaque,
            "snapshot": snapshot["current_url"].startswith("https://hh.ru/"),
            "destroy_revoked": revoked,
        }


if __name__ == "__main__":
    result = asyncio.run(run_local_tls_smoke())
    print(json.dumps(result, sort_keys=True))
    if not all(result.values()):
        raise SystemExit(1)
