"""Machine-readable preflight for immutable HH runtime deployment config."""

import json
import os
import re
from pathlib import Path

from app.security import canonical_https_origin


_DIGEST = re.compile(r"^[^\s@]+@sha256:[0-9a-f]{64}$")


def _private_file(
    path_text,
    name,
    *,
    strong=False,
    expected_mode=0o600,
    expected_gid=None,
):
    path = Path(path_text)
    try:
        file_stat = path.stat()
        directory_stat = path.parent.stat()
        value = path.read_bytes().strip()
    except (OSError, ValueError) as exc:
        raise ValueError("%s file is unavailable" % name) from exc
    if (
        not path.is_absolute()
        or path.is_symlink()
        or not path.is_file()
        or file_stat.st_uid != os.geteuid()
        or file_stat.st_mode & 0o777 != expected_mode
        or (
            expected_gid is not None
            and file_stat.st_gid != expected_gid
        )
    ):
        raise ValueError(
            "%s ownership, group, or mode is invalid" % name
        )
    if (
        path.parent.is_symlink()
        or directory_stat.st_uid != os.geteuid()
        or directory_stat.st_mode & 0o777 != 0o700
    ):
        raise ValueError("%s directory must be owned and mode 0700" % name)
    if not value or (strong and len(value) < 32):
        raise ValueError("%s file is empty or weak" % name)
    return value


def validate_readiness(environment, root):
    root = Path(root)
    for name in (
        "REDIS_IMAGE",
        "HH_BROWSER_IMAGE",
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
    if environment.get("HH_DOCKER_SOCKET_GID") != "0":
        raise ValueError(
            "rootless Docker socket must be visible as container socket GID 0"
        )
    mapping_names = (
        "HH_SECRET_GID",
        "HH_SUBGID_START",
        "HH_SUBGID_COUNT",
        "HH_SECRET_HOST_GID",
    )
    if any(not environment.get(name, "").isdecimal() for name in mapping_names):
        raise ValueError("secret subgid mapping must be numeric")
    secret_gid = int(environment["HH_SECRET_GID"])
    subgid_start = int(environment["HH_SUBGID_START"])
    subgid_count = int(environment["HH_SUBGID_COUNT"])
    secret_host_gid = int(environment["HH_SECRET_HOST_GID"])
    if (
        secret_gid < 1
        or subgid_count < secret_gid
        or secret_host_gid != subgid_start + secret_gid - 1
    ):
        raise ValueError("secret subgid mapping is invalid")
    engine_socket = environment.get("HH_ENGINE_SOCKET", "")
    if (
        not engine_socket.startswith("/")
        or engine_socket == "/var/run/docker.sock"
        or not engine_socket.endswith(".sock")
    ):
        raise ValueError("HH_ENGINE_SOCKET must be a dedicated absolute socket")
    secret_values = []
    for name in (
        "HH_REDIS_GATEWAY_PASSWORD_FILE",
        "HH_REDIS_ORCHESTRATOR_PASSWORD_FILE",
        "HH_GATEWAY_COOKIE_KEY_FILE",
    ):
        secret_values.append(
            _private_file(
                environment.get(name, ""),
                name + " secret",
                strong=True,
                expected_mode=0o640,
                expected_gid=secret_host_gid,
            )
        )
    if len(set(secret_values)) != len(secret_values):
        raise ValueError("runtime secrets must be distinct")
    for name in ("HH_RUNTIME_ENV_FILE", "HH_RELEASE_ENV_FILE"):
        _private_file(environment.get(name, ""), name)

    compose = (root / "ops/hh-auth-runtime.compose.yml").read_text()
    engine = (root / "ops/hh_auth_runtime/engine.py").read_text()
    proxy = (root / "ops/hh_auth_runtime/egress_proxy.py").read_text()
    redis_entrypoint = (
        root / "ops/hh-auth-redis/entrypoint.sh"
    ).read_text()
    redis_dockerfile = (
        root / "ops/hh-auth-redis/Dockerfile"
    ).read_text()
    release_gate = (root / "ops/hh-auth-release-gate.sh").read_text()
    socket_lines = [
        line for line in compose.splitlines() if "HH_ENGINE_SOCKET" in line
    ]
    orchestrator_section = compose.split(
        "  privileged-orchestrator:", 1
    )[1].split("\nnetworks:", 1)[0]
    non_orchestrator = compose.split(
        "  privileged-orchestrator:", 1
    )[0]
    if (
        len(socket_lines) != 1
        or "HH_ENGINE_SOCKET" not in orchestrator_section
        or "/var/run/docker.sock" in compose
        or "build:" in compose
        or "app-orchestrator" in compose
        or "127.0.0.1:${HH_ORCHESTRATOR_PORT:-8099}:8099" not in compose
        or compose.count("HH_DOCKER_SOCKET_GID") != 1
        or "HH_DOCKER_SOCKET_GID" not in orchestrator_section
        or "HH_DOCKER_SOCKET_GID" in non_orchestrator
        or compose.count("HH_SECRET_GID") != 3
    ):
        raise ValueError("Docker socket boundary is invalid")
    if (
        '"create", "--internal"' not in engine
        or "HH_BROWSER_PROXY=http://egress:8080" not in engine
        or "port != 443" not in proxy
        or "HH_EGRESS_MAX_CONNECTIONS" not in proxy
        or "HH_EGRESS_MAX_HANDSHAKE_SECONDS" not in proxy
        or "is_link_local" not in (root / "ops/hh_auth_runtime/policy.py").read_text()
    ):
        raise ValueError("egress enforcement artifacts are incomplete")
    if (
        "user default off" not in redis_entrypoint
        or "user gateway" not in redis_entrypoint
        or "user orchestrator" not in redis_entrypoint
        or "COPY ops/hh-auth-redis/entrypoint.sh" not in redis_dockerfile
        or "./hh-auth-redis/entrypoint.sh:" in compose
        or compose.count("healthcheck:") != 4
        or 'export DOCKER_HOST="unix://${HH_ENGINE_SOCKET#unix://}"'
        not in release_gate
        or "docker exec hh-privileged-orchestrator docker version"
        not in release_gate
        or "hh.authorization.daemon=dedicated" not in release_gate
    ):
        raise ValueError("runtime release artifacts are incomplete")
    return {
        "digest_pins": True,
        "distinct_origins": True,
        "docker_socket_boundary": True,
        "egress_policy": True,
        "network_and_redis_boundary": True,
        "secret_files": True,
        "dedicated_daemon": True,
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
