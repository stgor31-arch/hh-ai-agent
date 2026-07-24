"""CONNECT-only HH allowlist proxy for browser containers."""

import asyncio
import os
import socket
from urllib.parse import urlsplit

from .policy import EgressPolicy


class HHEgressProxy:
    def __init__(self, policy, *, resolver=None):
        self._policy = policy
        self._resolver = resolver or asyncio.get_running_loop().getaddrinfo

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
        try:
            request_line = await asyncio.wait_for(reader.readline(), timeout=5)
            method, authority, version = request_line.decode("ascii").strip().split()
            if method != "CONNECT" or version not in ("HTTP/1.0", "HTTP/1.1"):
                raise PermissionError("CONNECT required")
            parsed = urlsplit("//" + authority)
            if not parsed.hostname or parsed.username or parsed.password:
                raise PermissionError("invalid authority")
            port = parsed.port or 443
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=5)
                if line in (b"\r\n", b"\n", b""):
                    break
                if len(line) > 8192:
                    raise PermissionError("header too long")
            address = await self.resolve_allowed(parsed.hostname, port)
            upstream_reader, upstream_writer = await asyncio.open_connection(
                address, port
            )
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()

            async def pipe(source, destination):
                while True:
                    chunk = await source.read(65536)
                    if not chunk:
                        break
                    destination.write(chunk)
                    await destination.drain()

            await asyncio.gather(
                pipe(reader, upstream_writer),
                pipe(upstream_reader, writer),
            )
        except Exception:
            if not writer.is_closing():
                writer.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
                await writer.drain()
        finally:
            if upstream_writer is not None:
                upstream_writer.close()
                await upstream_writer.wait_closed()
            writer.close()
            await writer.wait_closed()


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
    proxy = HHEgressProxy(EgressPolicy(hosts))
    server = await asyncio.start_server(proxy.handle, "0.0.0.0", 8080)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(serve())
