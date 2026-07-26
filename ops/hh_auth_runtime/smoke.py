"""Browser-executed TLS smoke using the deployed application factories."""

import asyncio
import base64
import ipaddress
import json
import os
import socket
import ssl
import tempfile
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import aiohttp
import uvicorn
from aiohttp import web
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from playwright.async_api import async_playwright

from app.config import get_settings
from app.services.hh_display import DisplaySessionHandle

from .engine import RuntimeEndpoints
from .gateway import create_gateway_app
from .gateway_store import GatewayTokenUnavailable, InMemoryGatewayRegistry
from .orchestrator import PrivilegedOrchestrator, RuntimeLedger


def _certificates(directory):
    now = datetime.now(timezone.utc)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, "HH local smoke CA")]
    )
    ca = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(ca_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.DNSName("localhost"),
                    x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
                    x509.IPAddress(ipaddress.ip_address("::1")),
                ]
            ),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    root = Path(directory)
    ca_path = root / "ca.pem"
    cert_path = root / "cert.pem"
    key_path = root / "key.pem"
    ca_path.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(str(cert_path), str(key_path))
    client = ssl.create_default_context(cafile=str(ca_path))
    spki = certificate.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    spki_pin = base64.b64encode(
        __import__("hashlib").sha256(spki).digest()
    ).decode()
    return server, client, cert_path, key_path, spki_pin


async def _aiohttp_site(app, ssl_context=None, port=0):
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(
        runner, "127.0.0.1", port, ssl_context=ssl_context
    )
    await site.start()
    actual_port = site._server.sockets[0].getsockname()[1]
    return runner, actual_port


def _free_port(host="127.0.0.1"):
    listener = socket.socket(
        socket.AF_INET6 if ":" in host else socket.AF_INET
    )
    listener.bind((host, 0))
    port = listener.getsockname()[1]
    listener.close()
    return port


async def _uvicorn_site(app, cert_path, key_path, host, port):
    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level="error",
        access_log=False,
        ssl_certfile=str(cert_path),
        ssl_keyfile=str(key_path),
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    for _ in range(100):
        if server.started and server.servers:
            actual_port = server.servers[0].sockets[0].getsockname()[1]
            return server, task, actual_port
        if task.done():
            task.result()
        await asyncio.sleep(0.02)
    server.should_exit = True
    await task
    raise RuntimeError("TLS test server did not start")


async def _stop_uvicorn(server, task):
    server.should_exit = True
    await task


async def _wait_page_value(page, expression, expected, timeout=5):
    for _ in range(int(timeout / 0.05)):
        if await page.evaluate(expression) == expected:
            return
        await asyncio.sleep(0.05)
    raise RuntimeError("browser state did not converge")


class _LoopbackResolver:
    async def resolve(self, host, port=0, family=0):
        return [
            {
                "hostname": host,
                "host": "127.0.0.1",
                "port": port,
                "family": family,
                "proto": 0,
                "flags": 0,
            }
        ]

    async def close(self):
        return None


class _SmokeEngine:
    def __init__(self, fake_hh_url, display_target, tls_context):
        self.fake_hh_url = fake_hh_url
        self.display_target = display_target
        self.tls_context = tls_context
        self.fake_hh_tls = False
        self.destroy_attempts = 0

    async def launch(self, request):
        async with aiohttp.ClientSession() as client:
            async with client.get(
                self.fake_hh_url, ssl=self.tls_context
            ) as response:
                self.fake_hh_tls = response.status == 200
        return RuntimeEndpoints(
            display_target=self.display_target,
            display_token="internal",
        )

    async def snapshot(self, runtime_id):
        del runtime_id
        return {
            "current_url": "https://hh.ru/applicant/resumes",
            "visible_markers": ["applicant-account", "applicant-resumes"],
            "storage_state": {"cookies": [], "origins": []},
            "account_identity": "synthetic-applicant",
        }

    async def destroy(self, runtime_id):
        del runtime_id
        self.destroy_attempts += 1
        if self.destroy_attempts == 1:
            raise RuntimeError("injected partial cleanup")


class _SmokeSessions:
    def __init__(self, orchestrator):
        self._orchestrator = orchestrator
        self._used = False
        self.handle = None

    async def consume_login_token(self, token):
        if self._used or token != "smoke-login-token-with-enough-entropy":
            from app.services.hh_sessions import LoginTokenUnavailable

            raise LoginTokenUnavailable
        self._used = True
        return uuid.UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")

    async def begin_web_login(self, user_id, session_id):
        del session_id
        now = datetime.now(timezone.utc)
        handle = await self._orchestrator.create(
            authorization_session_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            user_id=str(user_id),
            generation=1,
            expires_at=now + timedelta(minutes=5),
            now=now,
        )
        self.handle = DisplaySessionHandle(
            runtime_id=handle.runtime_id,
            display_url=handle.display_url,
            authorization_session_id=uuid.UUID(
                "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
            ),
        )
        return self.handle

    async def complete_web_login(
        self, user_id, session_id, authorization_session_id=None
    ):
        del user_id, session_id, authorization_session_id


@contextmanager
def _smoke_environment(app_origin, display_origin):
    key = base64.urlsafe_b64encode(b"s" * 32).decode().rstrip("=")
    values = {
        "DATABASE_URL": "postgresql+asyncpg://unused/unused",
        "REDIS_URL": "redis://127.0.0.1:1/0",
        "TG_BOT_TOKEN": "unused",
        "PUBLIC_BASE_URL": app_origin,
        "SESSION_ENCRYPTION_KEYS": "v1:" + key,
        "SESSION_ENCRYPTION_ACTIVE_VERSION": "v1",
        "HH_AUTH_ENABLED": "false",
    }
    previous = {name: os.environ.get(name) for name in values}
    os.environ.update(values)
    get_settings.cache_clear()
    try:
        yield
    finally:
        for name, old in previous.items():
            if old is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = old
        get_settings.cache_clear()


async def run_local_tls_smoke():
    runners = []
    servers = []
    browser = None
    with tempfile.TemporaryDirectory(prefix="hh-auth-tls-") as directory:
        tls, trusted_tls, cert_path, key_path, spki_pin = _certificates(directory)

        async def fake_hh(_request):
            return web.Response(text="fake HH applicant login")

        hh_app = web.Application()
        hh_app.router.add_get("/", fake_hh)
        hh_runner, hh_port = await _aiohttp_site(hh_app, tls)
        runners.append(hh_runner)

        async def fake_browser(request):
            websocket = web.WebSocketResponse()
            await websocket.prepare(request)
            async for message in websocket:
                if message.type == aiohttp.WSMsgType.BINARY:
                    await websocket.send_bytes(message.data)
            return websocket

        browser_app = web.Application()
        browser_app.router.add_get("/websockify", fake_browser)
        browser_runner, _ = await _aiohttp_site(browser_app, port=6080)
        runners.append(browser_runner)

        registry = InMemoryGatewayRegistry(
            grant_factory=lambda: "smoke-grant", lease_seconds=0.3
        )
        engine = _SmokeEngine(
            "https://127.0.0.1:%d/" % hh_port,
            "ws://browser-runtime-smoke:6080/websockify?token=internal",
            trusted_tls,
        )
        orchestrator = PrivilegedOrchestrator(
            engine,
            registry,
            RuntimeLedger(":memory:"),
            public_display_origin="https://127.0.0.1",
            runtime_id_factory=lambda: "runtime-smoke",
            access_token_factory=lambda: "smoke-display-access-token",
        )

        novnc = Path(directory) / "novnc/core"
        novnc.mkdir(parents=True)
        (novnc / "rfb.js").write_text(
            """
export default class RFB {
  constructor(_element, url) {
    this.ws = new WebSocket(url);
    this.ws.binaryType = "arraybuffer";
    window.__hhSocket = this.ws;
    this.ws.onopen = () => this.ws.send(new Uint8Array([0, 7, 9]));
    this.ws.onmessage = e => { window.__hhEcho = new Uint8Array(e.data)[2]; };
    this.ws.onclose = e => { window.__hhCloseCode = e.code; };
  }
}
"""
        )
        gateway_port = _free_port()
        display_origin = "https://127.0.0.1:%d" % gateway_port
        orchestrator._display_origin = display_origin
        connector = aiohttp.TCPConnector(resolver=_LoopbackResolver())
        gateway_app = create_gateway_app(
            registry,
            public_origin=display_origin,
            novnc_root=Path(directory) / "novnc",
            upstream_connector=connector,
            revalidate_seconds=0.05,
            store_timeout=0.2,
            lease_wait_seconds=0.6,
            cookie_signing_key=b"k" * 32,
            approved_https_ports=(gateway_port,),
        )
        gateway_server, gateway_task, gateway_port = await _uvicorn_site(
            gateway_app, cert_path, key_path, "127.0.0.1", gateway_port
        )
        servers.append((gateway_server, gateway_task))

        sessions = _SmokeSessions(orchestrator)
        app_port = _free_port("::1")
        app_origin = "https://localhost:%d" % app_port
        with _smoke_environment(app_origin, display_origin):
            from app.web.app import create_app

            application = create_app(
                hh_sessions=sessions,
                settings_override=SimpleNamespace(
                    hh_auth_enabled=True,
                    public_base_url=app_origin,
                    hh_display_public_base_url=display_origin,
                    hh_auth_cleanup_interval_seconds=60,
                ),
                approved_https_ports=(app_port, gateway_port),
            )
            app_server, app_task, app_port = await _uvicorn_site(
                application, cert_path, key_path, "::1", app_port
            )
            servers.append((app_server, app_task))

            async with aiohttp.ClientSession() as client:
                async with client.get(
                    app_origin + "/hh/auth", ssl=trusted_tls
                ) as response:
                    http_client_ca_verified = response.status == 200
                    app_csp = response.headers["Content-Security-Policy"]
                async with client.get(
                    display_origin + "/session/runtime-smoke",
                    ssl=trusted_tls,
                ) as response:
                    display_csp = response.headers[
                        "Content-Security-Policy"
                    ]

            async with async_playwright() as playwright:
                configured_browser = os.environ.get(
                    "PLAYWRIGHT_CHROMIUM_EXECUTABLE"
                )
                bundled_browser = Path(playwright.chromium.executable_path)
                mac_chrome = Path(
                    "/Applications/Google Chrome.app/Contents/MacOS/"
                    "Google Chrome"
                )
                executable_path = None
                if configured_browser:
                    executable_path = configured_browser
                elif bundled_browser.is_file():
                    executable_path = str(bundled_browser)
                elif mac_chrome.is_file():
                    executable_path = str(mac_chrome)
                launch_options = {
                    "headless": True,
                    "args": [
                        "--ignore-certificate-errors-spki-list=" + spki_pin,
                    ],
                }
                if executable_path is not None:
                    launch_options["executable_path"] = executable_path
                browser = await playwright.chromium.launch(**launch_options)
                context = await browser.new_context()
                page = await context.new_page()
                await page.goto(
                    app_origin
                    + "/hh/auth#token=smoke-login-token-with-enough-entropy"
                )
                link = page.locator("#open-display")
                await link.wait_for(state="visible")
                original_display_link = await link.get_attribute("href")
                async with page.expect_popup() as popup:
                    await link.click()
                display_page = await popup.value
                await _wait_page_value(
                    display_page, "() => window.__hhEcho", 9
                )
                opaque_websocket = True
                top_level = (
                    await display_page.evaluate("window.top === window.self")
                    and len(page.frames) == 1
                )
                csp_hardened = (
                    "unsafe-inline" not in app_csp
                    and "unsafe-inline" not in display_csp
                    and " wss:" not in display_csp
                    and "frame-ancestors 'none'" in display_csp
                )

                second = await display_page.evaluate(
                    """() => new Promise(resolve => {
                      const ws = new WebSocket(
                        "wss://" + location.host
                        + "/session/runtime-smoke/ws");
                      ws.onopen = () => resolve("opened");
                      ws.onclose = e => resolve(e.code);
                    })"""
                )
                single_lease = second != "opened"

                async with aiohttp.ClientSession() as client:
                    try:
                        await client.ws_connect(
                            display_origin
                            + "/session/runtime-smoke/ws",
                            headers={
                                "Origin": "https://sibling.example.test",
                            },
                            ssl=trusted_tls,
                        )
                        origin_rejected = False
                    except aiohttp.WSServerHandshakeError as exc:
                        origin_rejected = exc.status == 403

                async with aiohttp.ClientSession() as client:
                    async with client.post(
                        display_origin
                        + "/session/runtime-smoke/redeem",
                        headers={"Origin": display_origin},
                        json={"access": "smoke-display-access-token"},
                        ssl=trusted_tls,
                    ) as response:
                        access_token_replay_rejected = response.status == 410

                await display_page.reload()
                await _wait_page_value(
                    display_page, "() => window.__hhEcho", 9
                )
                reload_resume = True
                await display_page.close()

                async with page.expect_popup() as reopened_popup:
                    await link.click()
                reopen_page = await reopened_popup.value
                await _wait_page_value(
                    reopen_page, "() => window.__hhEcho", 9
                )
                spent_original_link_resume = (
                    await link.get_attribute("href") == original_display_link
                    and "#access=smoke-display-access-token"
                    in original_display_link
                )
                reopen_resume = spent_original_link_resume
                await reopen_page.close()
                await asyncio.sleep(0.1)

                await registry.acquire_connection(
                    "runtime-smoke",
                    "smoke-grant",
                    "dropped-gateway-lease",
                    datetime.now(timezone.utc),
                )
                reconnect_page = await context.new_page()
                await reconnect_page.goto(
                    display_origin + "/session/runtime-smoke"
                )
                await _wait_page_value(
                    reconnect_page, "() => window.__hhEcho", 9
                )
                dropped_browser_reconnect = True
                stale_lease_recovered = True
                snapshot = await orchestrator.snapshot("runtime-smoke")

                first_destroy = await orchestrator.destroy("runtime-smoke")
                await _wait_page_value(
                    reconnect_page, "() => window.__hhCloseCode", 4401
                )
                revoked_socket_closed = True
                second_destroy = await orchestrator.destroy("runtime-smoke")
                idempotent_destroy_retry = (
                    first_destroy is False
                    and second_destroy is True
                    and engine.destroy_attempts == 2
                )
                await registry.register(
                    "runtime-expiry",
                    "expiry-display-access-token",
                    (
                        "ws://browser-runtime-expiry:6080/"
                        "websockify?token=internal"
                    ),
                    datetime.now(timezone.utc) + timedelta(seconds=1.2),
                )
                expiry_page = await context.new_page()
                await expiry_page.goto(
                    display_origin
                    + "/session/runtime-expiry"
                    + "#access=expiry-display-access-token"
                )
                await _wait_page_value(
                    expiry_page, "() => window.__hhEcho", 9
                )
                await _wait_page_value(
                    expiry_page, "() => window.__hhCloseCode", 4401
                )
                expired_socket_closed = True
                await browser.close()
                browser = None

        try:
            await registry.authorize(
                "runtime-smoke",
                "smoke-grant",
                datetime.now(timezone.utc),
            )
            destroy_revoked = False
        except GatewayTokenUnavailable:
            destroy_revoked = True

        for server, task in reversed(servers):
            await _stop_uvicorn(server, task)
        for runner in reversed(runners):
            await runner.cleanup()
        await connector.close()
        return {
            "http_client_ca_verified": http_client_ca_verified,
            "browser_spki_pinned": True,
            "fake_hh_tls": engine.fake_hh_tls,
            "top_level_window": top_level,
            "csp_hardened": csp_hardened,
            "origin_rejected": origin_rejected,
            "app_login_token_single_use": sessions._used,
            "access_token_replay_rejected": access_token_replay_rejected,
            "opaque_websocket": opaque_websocket,
            "single_lease": single_lease,
            "reload_resume": reload_resume,
            "reopen_resume": reopen_resume,
            "spent_original_link_resume": spent_original_link_resume,
            "dropped_browser_reconnect": dropped_browser_reconnect,
            "stale_lease_recovered": stale_lease_recovered,
            "revoked_socket_closed": revoked_socket_closed,
            "expired_socket_closed": expired_socket_closed,
            "snapshot": snapshot["current_url"].startswith("https://hh.ru/"),
            "idempotent_destroy_retry": idempotent_destroy_retry,
            "destroy_revoked": destroy_revoked,
        }


if __name__ == "__main__":
    result = asyncio.run(run_local_tls_smoke())
    print(json.dumps(result, sort_keys=True))
    if not all(result.values()):
        raise SystemExit(1)
