"""Machine-readable preflight for immutable HH runtime deployment config."""

import json
import os
import re
from pathlib import Path

from app.security import canonical_https_origin


_DIGEST = re.compile(r"^[^\s@]+@sha256:[0-9a-f]{64}$")
_NETWORK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")


def validate_readiness(environment, root):
    root = Path(root)
    for name in (
        "PYTHON_BASE_IMAGE",
        "REDIS_IMAGE",
        "BROWSER_IMAGE",
        "HH_GATEWAY_IMAGE",
        "HH_ORCHESTRATOR_IMAGE",
        "HH_EGRESS_IMAGE",
    ):
        if not _DIGEST.fullmatch(environment.get(name, "")):
            raise ValueError("%s must be digest-pinned" % name)
    display_origin = canonical_https_origin(
        environment.get("HH_DISPLAY_PUBLIC_ORIGIN", "")
    )
    application_origin = canonical_https_origin(
        environment.get("PUBLIC_BASE_URL", "")
    )
    if display_origin == application_origin:
        raise ValueError("application and display origins must be distinct")
    if len(environment.get("HH_ORCHESTRATOR_TOKEN", "")) < 32:
        raise ValueError("orchestrator token is too short")
    docker_gid = environment.get("DOCKER_GID", "")
    if not docker_gid.isdecimal() or int(docker_gid) <= 0:
        raise ValueError("DOCKER_GID must be positive")
    engine_socket = environment.get("HH_ENGINE_SOCKET", "")
    if (
        not engine_socket.startswith("/")
        or engine_socket == "/var/run/docker.sock"
        or not engine_socket.endswith(".sock")
    ):
        raise ValueError("HH_ENGINE_SOCKET must be a dedicated absolute socket")
    for name in ("HH_APP_CONTROL_NETWORK", "HH_PUBLIC_EDGE_NETWORK"):
        if not _NETWORK.fullmatch(environment.get(name, "")):
            raise ValueError("%s is invalid" % name)
    password_file = environment.get("HH_REDIS_PASSWORD_FILE", "")
    if not password_file.startswith("/"):
        raise ValueError("HH_REDIS_PASSWORD_FILE must be absolute")

    compose = (root / "ops/hh-auth-runtime.compose.yml").read_text()
    engine = (root / "ops/hh_auth_runtime/engine.py").read_text()
    proxy = (root / "ops/hh_auth_runtime/egress_proxy.py").read_text()
    socket_lines = [
        line for line in compose.splitlines() if "HH_ENGINE_SOCKET" in line
    ]
    orchestrator_section = compose.split(
        "  privileged-orchestrator:", 1
    )[1].split("\nnetworks:", 1)[0]
    if (
        len(socket_lines) != 1
        or "HH_ENGINE_SOCKET" not in orchestrator_section
        or "/var/run/docker.sock" in compose
    ):
        raise ValueError("Docker socket boundary is invalid")
    if (
        '"create", "--internal"' not in engine
        or "HH_BROWSER_PROXY=http://egress:8080" not in engine
        or "port != 443" not in proxy
        or "HH_EGRESS_MAX_CONNECTIONS" not in proxy
        or "is_link_local" not in (root / "ops/hh_auth_runtime/policy.py").read_text()
    ):
        raise ValueError("egress enforcement artifacts are incomplete")
    return {
        "digest_pins": True,
        "distinct_origins": True,
        "docker_socket_boundary": True,
        "egress_policy": True,
        "network_and_redis_boundary": True,
        "all_images_scanned_command": "ops/hh-auth-security-gate.sh",
        "local_tls_smoke_command": (
            ".venv/bin/python -m ops.hh_auth_runtime.smoke"
        ),
        "remaining_gate": "target VPS image build and user-assisted real HH login",
    }


def main():
    root = Path(__file__).parents[2]
    result = validate_readiness(os.environ, root)
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
