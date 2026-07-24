from pathlib import Path

import pytest

from ops.hh_auth_runtime.readiness import validate_readiness


ROOT = Path(__file__).parents[2]


def _environment(tmp_path):
    gateway_password = tmp_path / "gateway-password"
    orchestrator_password = tmp_path / "orchestrator-password"
    cookie_key = tmp_path / "cookie-key"
    for path, value in (
        (gateway_password, "g" * 48),
        (orchestrator_password, "o" * 48),
        (cookie_key, "c" * 48),
    ):
        path.write_text(value)
        path.chmod(0o640)
    runtime_env = tmp_path / "runtime.env"
    release_env = tmp_path / "release.env"
    runtime_env.write_text("HH_DISPLAY_PUBLIC_ORIGIN=https://display.example.test\n")
    release_env.write_text("REDIS_IMAGE=registry/redis@sha256:" + "b" * 64 + "\n")
    runtime_env.chmod(0o600)
    release_env.chmod(0o600)
    tmp_path.chmod(0o700)
    return {
        "PYTHON_BASE_IMAGE": "registry/python@sha256:" + "a" * 64,
        "REDIS_IMAGE": "registry/redis@sha256:" + "b" * 64,
        "HH_BROWSER_IMAGE": "registry/browser@sha256:" + "c" * 64,
        "HH_GATEWAY_IMAGE": "registry/gateway@sha256:" + "d" * 64,
        "HH_ORCHESTRATOR_IMAGE": "registry/orchestrator@sha256:" + "e" * 64,
        "HH_EGRESS_IMAGE": "registry/egress@sha256:" + "f" * 64,
        "HH_DISPLAY_PUBLIC_ORIGIN": "https://display.example.test",
        "PUBLIC_BASE_URL": "https://accounts.example.test",
        "HH_ORCHESTRATOR_TOKEN": "x" * 32,
        "HH_DOCKER_SOCKET_GID": "0",
        "HH_SECRET_GID": "1",
        "HH_SUBGID_START": str(gateway_password.stat().st_gid),
        "HH_SUBGID_COUNT": "65536",
        "HH_SECRET_HOST_GID": str(gateway_password.stat().st_gid),
        "HH_ENGINE_SOCKET": "/run/user/1000/hh-auth-engine/docker.sock",
        "HH_RUNTIME_ENV_FILE": str(runtime_env),
        "HH_RELEASE_ENV_FILE": str(release_env),
        "HH_REDIS_GATEWAY_PASSWORD_FILE": str(gateway_password),
        "HH_REDIS_ORCHESTRATOR_PASSWORD_FILE": str(orchestrator_password),
        "HH_GATEWAY_COOKIE_KEY_FILE": str(cookie_key),
    }


def test_runtime_readiness_validates_digest_origins_and_socket_boundary(tmp_path):
    result = validate_readiness(_environment(tmp_path), ROOT)

    assert result["digest_pins"] is True
    assert result["distinct_origins"] is True
    assert result["docker_socket_boundary"] is True
    assert result["egress_policy"] is True
    assert result["network_and_redis_boundary"] is True


@pytest.mark.parametrize(
        "field,value",
    [
        ("HH_BROWSER_IMAGE", "registry/browser:latest"),
        ("HH_DISPLAY_PUBLIC_ORIGIN", "http://display.example.test"),
        ("HH_ORCHESTRATOR_TOKEN", "short"),
    ],
)
def test_runtime_readiness_fails_closed(field, value, tmp_path):
    environment = _environment(tmp_path)
    environment[field] = value
    with pytest.raises(ValueError):
        validate_readiness(environment, ROOT)


def test_runtime_readiness_rejects_same_app_and_display_origin(tmp_path):
    environment = _environment(tmp_path)
    environment["PUBLIC_BASE_URL"] = environment["HH_DISPLAY_PUBLIC_ORIGIN"]
    with pytest.raises(ValueError, match="distinct"):
        validate_readiness(environment, ROOT)


def test_runtime_readiness_rejects_weak_or_readable_secret(tmp_path):
    environment = _environment(tmp_path)
    secret = Path(environment["HH_REDIS_GATEWAY_PASSWORD_FILE"])
    secret.write_text("short")
    secret.chmod(0o644)

    with pytest.raises(ValueError, match="secret"):
        validate_readiness(environment, ROOT)


def test_runtime_readiness_rejects_incorrect_subgid_mapping(tmp_path):
    environment = _environment(tmp_path)
    environment["HH_SECRET_HOST_GID"] = str(
        int(environment["HH_SECRET_HOST_GID"]) + 1
    )

    with pytest.raises(ValueError, match="subgid"):
        validate_readiness(environment, ROOT)


def test_runtime_readiness_rejects_non_root_visible_socket_gid(tmp_path):
    environment = _environment(tmp_path)
    environment["HH_DOCKER_SOCKET_GID"] = "991"

    with pytest.raises(ValueError, match="socket"):
        validate_readiness(environment, ROOT)


def test_runtime_readiness_rejects_reused_runtime_secrets(tmp_path):
    environment = _environment(tmp_path)
    gateway = Path(environment["HH_REDIS_GATEWAY_PASSWORD_FILE"])
    cookie = Path(environment["HH_GATEWAY_COOKIE_KEY_FILE"])
    cookie.write_bytes(gateway.read_bytes())

    with pytest.raises(ValueError, match="distinct"):
        validate_readiness(environment, ROOT)


def test_runtime_readiness_rejects_secret_directory_readable_by_other_users(
    tmp_path,
):
    environment = _environment(tmp_path)
    tmp_path.chmod(0o755)

    with pytest.raises(ValueError, match="directory"):
        validate_readiness(environment, ROOT)
