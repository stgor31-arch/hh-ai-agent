"""Narrow Docker CLI engine for one hardened browser runtime."""

import asyncio
import json
import re
from dataclasses import dataclass
from datetime import datetime

from app.hh_runtime_ids import require_runtime_id


_DIGEST_IMAGE = re.compile(r"^[^\s@]+@sha256:[0-9a-f]{64}$")


@dataclass(frozen=True)
class RuntimeLaunchRequest:
    runtime_id: str
    expires_at: datetime


@dataclass(frozen=True)
class RuntimeEndpoints:
    display_target: str
    display_token: str


class DockerRuntimeEngine:
    """Execute only fixed Docker lifecycle commands; never accept raw arguments."""

    def __init__(
        self,
        *,
        browser_image,
        gateway_container,
        egress_proxy_container,
        docker_binary="docker",
    ):
        if not _DIGEST_IMAGE.fullmatch(browser_image):
            raise ValueError("browser image must be pinned by sha256 digest")
        self._image = browser_image
        self._gateway = gateway_container
        self._egress = egress_proxy_container
        self._docker = docker_binary

    @staticmethod
    def _names(runtime_id):
        require_runtime_id(runtime_id)
        suffix = runtime_id.removeprefix("runtime-")
        return (
            "hh-auth-%s" % runtime_id,
            "hh-browser-%s" % runtime_id,
            "browser-%s" % runtime_id,
        )

    def build_launch_commands(self, request):
        network, container, alias = self._names(request.runtime_id)
        return [
            [self._docker, "network", "create", "--internal", network],
            [
                self._docker,
                "network",
                "connect",
                "--alias",
                "egress",
                network,
                self._egress,
            ],
            [
                self._docker,
                "network",
                "connect",
                "--alias",
                "display-gateway",
                network,
                self._gateway,
            ],
            [
                self._docker,
                "run",
                "--detach",
                "--name",
                container,
                "--network",
                network,
                "--network-alias",
                alias,
                "--read-only",
                "--user",
                "10001:10001",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "--pids-limit",
                "128",
                "--memory",
                "768m",
                "--cpus",
                "1",
                "--tmpfs",
                "/run/hh:rw,noexec,nosuid,nodev,size=1m",
                "--tmpfs",
                "/tmp:rw,noexec,nosuid,nodev,size=256m",
                "--env",
                "HTTPS_PROXY=http://egress:8080",
                "--env",
                "HTTP_PROXY=http://egress:8080",
                "--env",
                "NO_PROXY=",
                "--env",
                "HH_BROWSER_PROXY=http://egress:8080",
                "--label",
                "hh.authorization.runtime=%s" % request.runtime_id,
                "--label",
                "hh.authorization.expires_at=%s"
                % request.expires_at.isoformat(),
                self._image,
            ],
        ]

    async def _run(self, command, *, check=True):
        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate()
        if check and process.returncode:
            raise RuntimeError(
                "runtime engine command failed: %s"
                % stderr.decode("utf-8", "replace")[:500]
            )
        return stdout.decode("utf-8").strip(), process.returncode

    async def launch(self, request):
        completed = []
        try:
            for command in self.build_launch_commands(request):
                await self._run(command)
                completed.append(command)
            _, container, alias = self._names(request.runtime_id)
            for _ in range(50):
                _, code = await self._run(
                    [self._docker, "exec", container, "test", "-f", "/run/hh/ready"],
                    check=False,
                )
                if code == 0:
                    break
                await asyncio.sleep(0.1)
            else:
                raise RuntimeError("browser runtime readiness timeout")
            display_token, _ = await self._run(
                [self._docker, "exec", container, "cat", "/run/hh/display-token"]
            )
            return RuntimeEndpoints(
                display_target=(
                    "ws://%s:6080/websockify?token=%s" % (alias, display_token)
                ),
                display_token=display_token,
            )
        except Exception:
            try:
                await self.destroy(request.runtime_id)
            except Exception:
                pass
            raise

    @staticmethod
    def snapshot_program():
        return (
            "import asyncio\n"
            "import aiohttp\n"
            "async def main():\n"
            "    token = open('/run/hh/control-token').read().strip()\n"
            "    async with aiohttp.ClientSession() as session:\n"
            "        async with session.post(\n"
            "            'http://127.0.0.1:8765/snapshot',\n"
            "            headers={'Authorization': 'Bearer ' + token},\n"
            "        ) as response:\n"
            "            response.raise_for_status()\n"
            "            print(await response.text())\n"
            "asyncio.run(main())\n"
        )

    async def snapshot(self, runtime_id):
        _, container, _ = self._names(runtime_id)
        output, _ = await self._run(
            [
                self._docker,
                "exec",
                container,
                "python",
                "-c",
                self.snapshot_program(),
            ]
        )
        return json.loads(output)

    async def health(self):
        _, code = await self._run(
            [self._docker, "version", "--format", "{{.Server.Version}}"],
            check=False,
        )
        return code == 0

    async def destroy(self, runtime_id):
        network, container, _ = self._names(runtime_id)
        failures = []
        container_ids, container_lookup = await self._run(
            [
                self._docker,
                "container",
                "ls",
                "--all",
                "--quiet",
                "--filter",
                "name=^/%s$" % container,
            ],
            check=False,
        )
        if container_lookup:
            failures.append("inspect container")
        elif container_ids:
            _, code = await self._run(
                [self._docker, "rm", "--force", container], check=False
            )
            if code:
                failures.append("rm container")

        network_ids, network_lookup = await self._run(
            [
                self._docker,
                "network",
                "ls",
                "--quiet",
                "--filter",
                "name=^%s$" % network,
            ],
            check=False,
        )
        if network_lookup:
            failures.append("inspect network")
        elif network_ids:
            network_members, inspect_code = await self._run(
                [
                    self._docker,
                    "network",
                    "inspect",
                    "--format",
                    "{{range .Containers}}{{println .Name}}{{end}}",
                    network,
                ],
                check=False,
            )
            if inspect_code:
                failures.append("inspect network members")
            else:
                attached = set(network_members.splitlines())
                for dependency in (self._gateway, self._egress):
                    if dependency in attached:
                        _, code = await self._run(
                            [
                                self._docker,
                                "network",
                                "disconnect",
                                "--force",
                                network,
                                dependency,
                            ],
                            check=False,
                        )
                        if code:
                            failures.append("disconnect %s" % dependency)
                if not failures:
                    _, code = await self._run(
                        [self._docker, "network", "rm", network], check=False
                    )
                    if code:
                        failures.append("rm network")
        if failures:
            raise RuntimeError("runtime cleanup incomplete: %s" % ", ".join(failures))
