"""CONNECT-only HH allowlist proxy for browser containers."""

import asyncio
import os
import socket
from urllib.parse import urlsplit

from .policy import EgressPolicy


class HHEgressProxy:
    def __init__(
        self,
        policy,
        *,
        resolver=None,
        max_connections=128,
        max_header_bytes=16 * 1024,
        max_handshake_seconds=5,
        max_tunnel_seconds=15 * 60,
    ):
        if min(
            max_connections,
            max_header_bytes,
            max_handshake_seconds,
            max_tunnel_seconds,
        ) <= 0:
            raise ValueError("egress limits must be positive")
        self._policy = policy
        self._resolver = resolver or asyncio.get_running_loop().getaddrinfo
        self._connections = asyncio.Semaphore(max_connections)
        self._max_header_bytes = max_header_bytes
        self._max_handshake_seconds = max_handshake_seconds
        self._max_tunnel_seconds = max_tunnel_seconds

    async def resolve_allowed(self, hostname, port):
        if port != 443 or not self._policy.host_allowed(hostname):
            raise PermissionError("egress denied")
        answers = await self._resolver(hostname, port, type=socket.SOCK_STREAM)
        addresses = []
        for answer in answers:
            address = answer[4][0]
            if not self._policy.allows(hostname, address):
                raise PermissionError("egress denied")
            addresses.append(address)
        if not addresses:
            raise PermissionError("egress denied")
        return addresses[0]

    async def handle(self, reader, writer):
        upstream_writer = None
        acquired = False
        established = False
        try:
            await asyncio.wait_for(self._connections.acquire(), timeout=0.05)
            acquired = True

            async def establish():
                request_line = await reader.readline()
                if len(request_line) > 4096:
                    raise PermissionError("request line too long")
                method, authority, version = (
                    request_line.decode("ascii").strip().split()
                )
                if method != "CONNECT" or version not in (
                    "HTTP/1.0",
                    "HTTP/1.1",
                ):
                    raise PermissionError("CONNECT required")
                parsed = urlsplit("//" + authority)
                if not parsed.hostname or parsed.username or parsed.password:
                    raise PermissionError("invalid authority")
                port = parsed.port or 443
                header_bytes = 0
                while True:
                    line = await reader.readline()
                    if line in (b"\r\n", b"\n", b""):
                        break
                    header_bytes += len(line)
                    if header_bytes > self._max_header_bytes:
                        raise PermissionError("headers too large")
                address = await self.resolve_allowed(parsed.hostname, port)
                return await asyncio.open_connection(address, port)

            upstream_reader, upstream_writer = await asyncio.wait_for(
                establish(), timeout=self._max_handshake_seconds
            )
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            established = True

            async def pipe(source, destination):
                while True:
                    chunk = await source.read(65536)
                    if not chunk:
                        break
                    destination.write(chunk)
                    await destination.drain()

            await asyncio.wait_for(
                asyncio.gather(
                    pipe(reader, upstream_writer),
                    pipe(upstream_reader, writer),
                ),
                timeout=self._max_tunnel_seconds,
            )
        except Exception:
            if not established and not writer.is_closing():
                writer.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
                await writer.drain()
        finally:
            if upstream_writer is not None:
                upstream_writer.close()
                await upstream_writer.wait_closed()
            writer.close()
            await writer.wait_closed()
            if acquired:
                self._connections.release()


async def serve():
    hosts = tuple(
        item.strip()
        for item in os.environ.get(
            "HH_EGRESS_ALLOWLIST",
            (
                "hh.ru,.hh.ru,hhcdn.ru,.hhcdn.ru,"
                "hhstatic.ru,.hhstatic.ru,hhcdn.io,.hhcdn.io"
            ),
        ).split(",")
        if item.strip()
    )
    proxy = HHEgressProxy(
        EgressPolicy(hosts),
        max_connections=int(os.environ.get("HH_EGRESS_MAX_CONNECTIONS", "128")),
        max_header_bytes=int(
            os.environ.get("HH_EGRESS_MAX_HEADER_BYTES", str(16 * 1024))
        ),
        max_handshake_seconds=float(
            os.environ.get("HH_EGRESS_MAX_HANDSHAKE_SECONDS", "5")
        ),
        max_tunnel_seconds=int(
            os.environ.get("HH_EGRESS_MAX_TUNNEL_SECONDS", str(15 * 60))
        ),
    )
    server = await asyncio.start_server(proxy.handle, "0.0.0.0", 8080)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(serve())
