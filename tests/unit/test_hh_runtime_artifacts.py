from pathlib import Path


ROOT = Path(__file__).parents[2]


def test_runtime_artifacts_require_digest_pinned_images_and_security_gate():
    browser = (ROOT / "ops/hh-auth-browser/Dockerfile").read_text()
    orchestrator = (ROOT / "ops/hh-auth-orchestrator/Dockerfile").read_text()
    gateway = (ROOT / "ops/hh-auth-gateway/Dockerfile").read_text()
    redis = (ROOT / "ops/hh-auth-redis/Dockerfile").read_text()
    compose = (ROOT / "ops/hh-auth-runtime.compose.yml").read_text()
    build = (ROOT / "ops/hh-auth-build-images.sh").read_text()
    gate = (ROOT / "ops/hh-auth-security-gate.sh").read_text()

    for dockerfile in (browser, orchestrator, gateway):
        assert "ARG PYTHON_BASE_IMAGE" in dockerfile
        assert "FROM ${PYTHON_BASE_IMAGE}" in dockerfile
    assert "ARG REDIS_BASE_IMAGE" in redis
    assert "FROM ${REDIS_BASE_IMAGE}" in redis
    assert "COPY ops/hh-auth-redis/entrypoint.sh" in redis
    assert "USER redis" in redis
    assert "build:" not in compose
    assert "up -d --build" not in compose
    assert "up -d --wait --no-build" in (
        ROOT / "ops/hh-auth-release-gate.sh"
    ).read_text()
    assert "PYTHON_BASE_IMAGE" in build
    assert "REDIS_BASE_IMAGE" in build
    assert "build_and_report hh-auth-redis" in build
    assert 'HH_RELEASE_ENV:-/etc/hh-auth/release.env' in build
    assert "${HH_BROWSER_IMAGE:?" in compose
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

    assert "hh_redis_gateway_password" in gateway_store
    assert "hh_redis_orchestrator_password" in gateway_store
    assert "gateway-redis" in gateway_store
    assert "orchestrator-redis" in gateway_store
    assert "entrypoint:" not in gateway_store
    assert "volumes:" not in gateway_store
    assert "app-orchestrator" not in compose
    assert '127.0.0.1:${HH_ORCHESTRATOR_PORT:-8099}:8099' in orchestrator
    assert "gateway-redis" not in orchestrator
    assert "WEB_CONCURRENCY: \"1\"" in orchestrator
    assert '127.0.0.1:${HH_GATEWAY_PORT:-8443}:8443' in compose
    gateway = compose.split("  display-gateway:", 1)[1].split(
        "\n  egress-proxy:", 1
    )[0]
    egress = compose.split("  egress-proxy:", 1)[1].split(
        "\n  privileged-orchestrator:", 1
    )[0]
    assert "${HH_SECRET_GID:?" in gateway_store
    assert "${HH_SECRET_GID:?" in gateway
    assert "${HH_SECRET_GID:?" in orchestrator
    assert "${HH_DOCKER_SOCKET_GID:?" in orchestrator
    assert "group_add:" not in egress
    assert "DOCKER_GID" not in compose
    for limit in (
        "HH_EGRESS_MAX_CONNECTIONS",
        "HH_EGRESS_MAX_HEADER_BYTES",
        "HH_EGRESS_MAX_HANDSHAKE_SECONDS",
        "HH_EGRESS_MAX_TUNNEL_SECONDS",
    ):
        assert limit in compose


def test_dedicated_daemon_release_gate_checks_exact_security_boundaries():
    compose = (ROOT / "ops/hh-auth-runtime.compose.yml").read_text()
    redis_entrypoint = (
        ROOT / "ops/hh-auth-redis/entrypoint.sh"
    ).read_text()
    release = (ROOT / "ops/hh-auth-release-gate.sh").read_text()
    deployment = (ROOT / "docs/hh-auth-deployment.md").read_text()
    install = (ROOT / "ops/hh-auth-install-config.sh").read_text()

    assert "DOCKER_HOST" not in compose.split("environment:", 1)[0]
    assert "user gateway" in redis_entrypoint
    assert "user orchestrator" in redis_entrypoint
    assert "user default off" in redis_entrypoint
    assert "+ttl" not in redis_entrypoint.split("--user gateway", 1)[1].split(
        "--user orchestrator", 1
    )[0]
    assert "+hget" not in redis_entrypoint.split("--user orchestrator", 1)[1]
    for check in (
        "forced cleanup retry",
        "DNS policy",
        "resource limits",
        "network membership",
        "Redis ACL",
        "raw port",
        "adjacent service",
    ):
        assert check in release
    assert 'export DOCKER_HOST="unix://${HH_ENGINE_SOCKET#unix://}"' in release
    assert '. "$runtime_env"' in release
    assert '. "$release_env"' in release
    assert release.index('. "$runtime_env"') < release.index('. "$release_env"')
    assert '--env-file "$runtime_env"' in release
    assert '--env-file "$release_env"' in release
    assert "install -o \"$service_user\"" in install
    assert "-m 0600" in install
    assert "chown" in deployment
    assert "/etc/hh-auth/release.env" in deployment
    assert "HH_CONFIG_REPLACE" in install
    assert "HH_SUBGID_FILE" in install
    assert "HH_SECRET_GID" in install
    assert "HH_SECRET_HOST_GID" in install
    assert "0640" in install
    assert "backup" in install
    assert 'test -e "$release_env"' in install
    assert "dockerd-rootless.sh" in deployment
    assert "--label hh.authorization.daemon=dedicated" in deployment
    assert "root:root" in deployment
    assert (
        "docker exec hh-privileged-orchestrator docker version"
        in release
    )
    assert "hh.authorization.daemon=dedicated" in release
    cgroup_gate = (ROOT / "ops/hh-auth-cgroup-gate.sh").read_text()
    assert "hh-auth-cgroup-gate.sh daemon" in release
    assert "hh-auth-cgroup-gate.sh browser" in release
    assert "HH_DOCKER_SYSTEMD_UNIT" in release
    for prerequisite in (
        "name=rootless",
        "CgroupVersion",
        "CgroupDriver",
        "Delegate",
    ):
        assert prerequisite in cgroup_gate
    for effective_limit in ("memory.max", "pids.max", "cpu.max"):
        assert effective_limit in cgroup_gate
    assert "--property Delegate=yes" in deployment
    assert "effective cgroup" in deployment
    orchestrator_image = (
        ROOT / "ops/hh-auth-orchestrator/Dockerfile"
    ).read_text()
    assert "docker.io" in orchestrator_image
    gateway = (ROOT / "ops/hh_auth_runtime/gateway.py").read_text()
    orchestrator_api = (
        ROOT / "ops/hh_auth_runtime/orchestrator_api.py"
    ).read_text()
    for source in (gateway, orchestrator_api):
        assert "socket_connect_timeout=" in source
        assert "socket_timeout=" in source
    assert "dedicated rootless HH Docker daemon" in deployment


def test_all_long_running_services_have_real_healthchecks():
    compose = (ROOT / "ops/hh-auth-runtime.compose.yml").read_text()
    assert compose.count("healthcheck:") == 4
    boundaries = (
        ("gateway-store", "display-gateway"),
        ("display-gateway", "egress-proxy"),
        ("egress-proxy", "privileged-orchestrator"),
        ("privileged-orchestrator", None),
    )
    for service, following in boundaries:
        section = compose.split("  %s:" % service, 1)[1]
        if following:
            section = section.split("\n  %s:" % following, 1)[0]
        else:
            section = section.split("\nnetworks:", 1)[0]
        assert "healthcheck:" in section


def test_browser_processes_are_supervised_and_have_readiness_probe():
    dockerfile = (ROOT / "ops/hh-auth-browser/Dockerfile").read_text()
    entrypoint = (ROOT / "ops/hh-auth-browser/entrypoint.sh").read_text()
    supervisor = (ROOT / "ops/hh-auth-browser/supervisor.py").read_text()

    assert "supervisor.py" in entrypoint
    assert "HEALTHCHECK" in dockerfile
    for process in ("Xvfb", "x11vnc", "websockify", "session_agent.py"):
        assert process in supervisor
    assert "/run/hh/ready" in supervisor


def test_browser_snapshot_exports_only_stable_account_identity():
    agent = (ROOT / "ops/hh-auth-browser/session_agent.py").read_text()

    assert '"account_identity": account_identity' in agent
    assert "ACCOUNT_IDENTITY_ATTRIBUTES" in agent
    assert "hhtoken" not in agent
