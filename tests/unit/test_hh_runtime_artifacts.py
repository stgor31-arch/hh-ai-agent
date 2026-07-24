from pathlib import Path


ROOT = Path(__file__).parents[2]


def test_runtime_artifacts_require_digest_pinned_images_and_security_gate():
    browser = (ROOT / "ops/hh-auth-browser/Dockerfile").read_text()
    orchestrator = (ROOT / "ops/hh-auth-orchestrator/Dockerfile").read_text()
    gateway = (ROOT / "ops/hh-auth-gateway/Dockerfile").read_text()
    compose = (ROOT / "ops/hh-auth-runtime.compose.yml").read_text()
    gate = (ROOT / "ops/hh-auth-security-gate.sh").read_text()

    for dockerfile in (browser, orchestrator, gateway):
        assert "ARG PYTHON_BASE_IMAGE" in dockerfile
        assert "FROM ${PYTHON_BASE_IMAGE}" in dockerfile
    assert "PYTHON_BASE_IMAGE:?" in compose
    assert "BROWSER_IMAGE:?" in compose
    assert "syft" in gate
    assert "grype" in gate
    for image in (
        "HH_BROWSER_IMAGE",
        "HH_GATEWAY_IMAGE",
        "HH_ORCHESTRATOR_IMAGE",
        "HH_EGRESS_IMAGE",
        "REDIS_IMAGE",
    ):
        assert image in gate


def test_runtime_compose_isolates_app_from_authenticated_redis():
    compose = (ROOT / "ops/hh-auth-runtime.compose.yml").read_text()
    gateway_store = compose.split("  gateway-store:", 1)[1].split(
        "\n  display-gateway:", 1
    )[0]
    orchestrator = compose.split("  privileged-orchestrator:", 1)[1].split(
        "\nnetworks:", 1
    )[0]

    assert "hh_redis_password" in gateway_store
    assert "gateway-redis" in gateway_store
    assert "orchestrator-redis" in gateway_store
    assert "app-orchestrator" not in gateway_store
    assert "app-orchestrator" in orchestrator
    assert "gateway-redis" not in orchestrator
    assert "WEB_CONCURRENCY: \"1\"" in orchestrator
    for limit in (
        "HH_EGRESS_MAX_CONNECTIONS",
        "HH_EGRESS_MAX_HEADER_BYTES",
        "HH_EGRESS_MAX_TUNNEL_SECONDS",
    ):
        assert limit in compose


def test_browser_processes_are_supervised_and_have_readiness_probe():
    dockerfile = (ROOT / "ops/hh-auth-browser/Dockerfile").read_text()
    entrypoint = (ROOT / "ops/hh-auth-browser/entrypoint.sh").read_text()
    supervisor = (ROOT / "ops/hh-auth-browser/supervisor.py").read_text()

    assert "supervisor.py" in entrypoint
    assert "HEALTHCHECK" in dockerfile
    for process in ("Xvfb", "x11vnc", "websockify", "session_agent.py"):
        assert process in supervisor
    assert "/run/hh/ready" in supervisor
