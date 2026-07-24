from pathlib import Path

import pytest

from ops.hh_auth_runtime.readiness import validate_readiness


ROOT = Path(__file__).parents[2]


def _environment():
    return {
        "PYTHON_BASE_IMAGE": "registry/python@sha256:" + "a" * 64,
        "REDIS_IMAGE": "registry/redis@sha256:" + "b" * 64,
        "BROWSER_IMAGE": "registry/browser@sha256:" + "c" * 64,
        "HH_GATEWAY_IMAGE": "registry/gateway@sha256:" + "d" * 64,
        "HH_ORCHESTRATOR_IMAGE": "registry/orchestrator@sha256:" + "e" * 64,
        "HH_EGRESS_IMAGE": "registry/egress@sha256:" + "f" * 64,
        "HH_DISPLAY_PUBLIC_ORIGIN": "https://display.example.test",
        "PUBLIC_BASE_URL": "https://accounts.example.test",
        "HH_ORCHESTRATOR_TOKEN": "x" * 32,
        "DOCKER_GID": "991",
        "HH_ENGINE_SOCKET": "/run/user/1000/hh-auth-engine/docker.sock",
        "HH_APP_CONTROL_NETWORK": "hh-app-control",
        "HH_PUBLIC_EDGE_NETWORK": "hh-public-edge",
        "HH_REDIS_PASSWORD_FILE": "/run/secrets/hh-redis-password",
    }


def test_runtime_readiness_validates_digest_origins_and_socket_boundary():
    result = validate_readiness(_environment(), ROOT)

    assert result["digest_pins"] is True
    assert result["distinct_origins"] is True
    assert result["docker_socket_boundary"] is True
    assert result["egress_policy"] is True
    assert result["network_and_redis_boundary"] is True


@pytest.mark.parametrize(
    "field,value",
    [
        ("BROWSER_IMAGE", "registry/browser:latest"),
        ("HH_DISPLAY_PUBLIC_ORIGIN", "http://display.example.test"),
        ("HH_ORCHESTRATOR_TOKEN", "short"),
    ],
)
def test_runtime_readiness_fails_closed(field, value):
    environment = _environment()
    environment[field] = value
    with pytest.raises(ValueError):
        validate_readiness(environment, ROOT)


def test_runtime_readiness_rejects_same_app_and_display_origin():
    environment = _environment()
    environment["PUBLIC_BASE_URL"] = environment["HH_DISPLAY_PUBLIC_ORIGIN"]
    with pytest.raises(ValueError, match="distinct"):
        validate_readiness(environment, ROOT)
