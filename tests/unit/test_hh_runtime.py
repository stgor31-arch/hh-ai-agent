import ipaddress
import tempfile
from datetime import datetime, timedelta, timezone

import pytest

from ops.hh_auth_runtime.engine import DockerRuntimeEngine, RuntimeLaunchRequest
from ops.hh_auth_runtime.gateway_store import (
    GatewayTokenExpired,
    GatewayTokenReplay,
    InMemoryGatewayRegistry,
    RedisGatewayRegistry,
)
from ops.hh_auth_runtime.orchestrator import (
    InMemoryRuntimeEngine,
    PrivilegedOrchestrator,
    RuntimeLedger,
)
from ops.hh_auth_runtime.policy import EgressPolicy


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.0.0.1",
        "172.16.0.1",
        "192.168.0.1",
        "169.254.169.254",
        "100.64.0.1",
        "::1",
        "fe80::1",
    ],
)
def test_egress_policy_rejects_private_link_local_metadata_and_host(address):
    policy = EgressPolicy(("hh.ru", ".hh.ru", ".hhcdn.ru"))

    assert policy.allows("api.hh.ru", ipaddress.ip_address(address)) is False


def test_egress_policy_allows_only_configured_hh_public_endpoints():
    policy = EgressPolicy(("hh.ru", ".hh.ru", ".hhcdn.ru"))

    assert policy.allows("api.hh.ru", ipaddress.ip_address("93.184.216.34"))
    assert policy.allows("cdn.hhcdn.ru", ipaddress.ip_address("93.184.216.34"))
    assert not policy.allows("evil.example", ipaddress.ip_address("93.184.216.34"))
    assert not policy.allows("fakehh.ru", ipaddress.ip_address("93.184.216.34"))


@pytest.mark.asyncio
async def test_gateway_access_token_is_single_use_expiring_and_independently_revocable():
    registry = InMemoryGatewayRegistry()
    now = datetime.now(timezone.utc)
    await registry.register(
        "runtime-1",
        "display-access-token-with-entropy",
        "ws://browser-runtime-1:6080/websockify?token=internal",
        now + timedelta(minutes=15),
    )

    grant = (
        await registry.redeem(
        "runtime-1", "display-access-token-with-entropy", now
        )
    ).grant
    target = await registry.authorize("runtime-1", grant, now)
    assert target.target.startswith("ws://browser-runtime-1:6080/")
    with pytest.raises(GatewayTokenReplay):
        await registry.redeem(
            "runtime-1", "display-access-token-with-entropy", now
        )

    await registry.revoke("runtime-1")
    with pytest.raises(GatewayTokenExpired):
        await registry.authorize("runtime-1", grant, now)


@pytest.mark.asyncio
async def test_gateway_allows_one_live_connection_and_revocation_invalidates_it():
    registry = InMemoryGatewayRegistry(
        grant_factory=lambda: "grant", lease_seconds=2
    )
    now = datetime.now(timezone.utc)
    await registry.register(
        "runtime-1",
        "display-access-token-with-entropy",
        "ws://browser-runtime-1:6080/websockify?token=internal",
        now + timedelta(minutes=1),
    )
    redeemed = await registry.redeem(
        "runtime-1", "display-access-token-with-entropy", now
    )
    grant = redeemed.grant
    await registry.acquire_connection("runtime-1", grant, "lease-1", now)
    with pytest.raises(Exception, match="already active"):
        await registry.acquire_connection("runtime-1", grant, "lease-2", now)
    await registry.revoke("runtime-1")
    with pytest.raises(GatewayTokenExpired):
        await registry.validate_connection(
            "runtime-1", grant, "lease-1", now
        )


@pytest.mark.asyncio
async def test_gateway_lease_heartbeat_renews_and_crash_recovers_after_short_ttl():
    registry = InMemoryGatewayRegistry(
        grant_factory=lambda: "grant", lease_seconds=2
    )
    now = datetime.now(timezone.utc)
    await registry.register(
        "runtime-1",
        "display-access-token-with-entropy",
        "ws://browser-runtime-1:6080/websockify?token=internal",
        now + timedelta(minutes=1),
    )
    grant = (
        await registry.redeem(
            "runtime-1", "display-access-token-with-entropy", now
        )
    ).grant
    await registry.acquire_connection("runtime-1", grant, "lease-1", now)
    await registry.renew_connection(
        "runtime-1", grant, "lease-1", now + timedelta(seconds=1)
    )
    with pytest.raises(Exception, match="already active"):
        await registry.acquire_connection(
            "runtime-1", grant, "lease-2", now + timedelta(seconds=2)
        )

    resumed = await registry.acquire_connection(
        "runtime-1", grant, "lease-2", now + timedelta(seconds=4)
    )

    assert resumed.target.startswith("ws://browser-runtime-1:6080/")
    assert resumed.expires_at == now + timedelta(minutes=1)


@pytest.mark.asyncio
async def test_redis_revoke_is_atomic_and_preserves_existing_ttl():
    class Redis:
        def __init__(self):
            self.calls = []

        async def eval(self, *args):
            self.calls.append(args)
            return 120

    redis = Redis()
    registry = RedisGatewayRegistry(redis)

    await registry.revoke("runtime-1")

    assert len(redis.calls) == 1
    script, key_count, key = redis.calls[0]
    assert key_count == 1 and key == "hh:display:runtime-1"
    assert "'revoked', '1'" in script
    assert "'lease_id', ''" in script
    assert "TTL" in script
    assert "EXPIRE" not in script


@pytest.mark.asyncio
async def test_redis_revalidates_target_returned_by_atomic_lease_script():
    class Redis:
        async def eval(self, *_args):
            return [
                b"ws://gateway-store:6379/control",
                str(int((datetime.now(timezone.utc) + timedelta(minutes=1)).timestamp())),
            ]

    registry = RedisGatewayRegistry(Redis(), lease_seconds=2)
    with pytest.raises(ValueError, match="display target"):
        await registry.acquire_connection(
            "runtime-1", "grant", "lease", datetime.now(timezone.utc)
        )


def test_runtime_ledger_locks_file_to_one_worker_and_sets_busy_timeout():
    with tempfile.TemporaryDirectory() as directory:
        path = "%s/state.db" % directory
        first = RuntimeLedger(path)
        assert first._connection.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        with pytest.raises(RuntimeError, match="active worker"):
            RuntimeLedger(path)
        first.close()
        replacement = RuntimeLedger(path)
        replacement.close()


@pytest.mark.asyncio
async def test_create_redeem_snapshot_destroy_and_hard_ttl_reaper_is_failure_isolated():
    now = datetime.now(timezone.utc)
    registry = InMemoryGatewayRegistry()
    engine = InMemoryRuntimeEngine()
    ledger = RuntimeLedger(":memory:")
    orchestrator = PrivilegedOrchestrator(
        engine,
        registry,
        ledger,
        public_display_origin="https://display.example.test",
        runtime_id_factory=iter(("runtime-1", "runtime-2")).__next__,
        access_token_factory=lambda: "display-access-token-with-entropy",
    )

    first = await orchestrator.create(
        authorization_session_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
        user_id="bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
        generation=1,
        expires_at=now + timedelta(seconds=1),
        now=now,
    )
    grant = (
        await registry.redeem(
        first.runtime_id, "display-access-token-with-entropy", now
        )
    ).grant
    assert (await registry.authorize(first.runtime_id, grant, now)).target
    snapshot = await orchestrator.snapshot(first.runtime_id, now=now)
    assert snapshot["current_url"] == "https://hh.ru/applicant/resumes"

    second = await orchestrator.create(
        authorization_session_id="cccccccc-cccc-4ccc-8ccc-cccccccccccc",
        user_id="dddddddd-dddd-4ddd-8ddd-dddddddddddd",
        generation=1,
        expires_at=now + timedelta(seconds=1),
        now=now,
    )
    engine.fail_destroy_once.add(first.runtime_id)
    result = await orchestrator.reap(now=now + timedelta(seconds=2))

    assert result == {"due": 2, "destroyed": 1, "pending": 1}
    assert ledger.get(first.runtime_id).status == "destroy_pending"
    assert ledger.get(second.runtime_id).status == "destroyed"
    assert await registry.is_revoked(first.runtime_id)
    assert await registry.is_revoked(second.runtime_id)

    result = await orchestrator.reap(now=now + timedelta(seconds=3))
    assert result == {"due": 1, "destroyed": 1, "pending": 0}
    assert ledger.get(first.runtime_id).status == "destroyed"


@pytest.mark.asyncio
async def test_destroy_and_reap_attempt_engine_when_gateway_revoke_hangs():
    class HangingGateway(InMemoryGatewayRegistry):
        async def revoke(self, runtime_id):
            del runtime_id
            await __import__("asyncio").Event().wait()

        async def reap(self, now):
            del now
            await __import__("asyncio").Event().wait()

    now = datetime.now(timezone.utc)
    gateway = HangingGateway()
    engine = InMemoryRuntimeEngine()
    ledger = RuntimeLedger(":memory:")
    orchestrator = PrivilegedOrchestrator(
        engine,
        gateway,
        ledger,
        public_display_origin="https://display.example.test",
        runtime_id_factory=iter(("runtime-1", "runtime-2")).__next__,
        access_token_factory=lambda: "display-access-token-with-entropy",
        gateway_timeout=0.01,
    )
    for user, authorization in (
        ("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"),
        ("dddddddd-dddd-4ddd-8ddd-dddddddddddd", "cccccccc-cccc-4ccc-8ccc-cccccccccccc"),
    ):
        await orchestrator.create(
            authorization_session_id=authorization,
            user_id=user,
            generation=1,
            expires_at=now + timedelta(seconds=1),
            now=now,
        )

    acknowledged = await orchestrator.destroy("runtime-1")
    result = await orchestrator.reap(now=now + timedelta(seconds=2))

    assert acknowledged is False
    assert {"runtime-1", "runtime-2"} <= set(engine.destroyed)
    assert result == {"due": 2, "destroyed": 0, "pending": 2}
    assert ledger.get("runtime-1").status == "destroy_pending"
    assert ledger.get("runtime-2").status == "destroy_pending"


def test_docker_engine_launch_enforces_internal_network_and_hardening():
    engine = DockerRuntimeEngine(
        browser_image="registry.example/hh-browser@sha256:" + "a" * 64,
        gateway_container="hh-display-gateway",
        egress_proxy_container="hh-egress-proxy",
    )
    request = RuntimeLaunchRequest(
        runtime_id="runtime-1",
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=15),
    )

    commands = engine.build_launch_commands(request)
    rendered = [" ".join(command) for command in commands]

    assert any("network create --internal hh-auth-runtime-1" in row for row in rendered)
    run = next(row for row in rendered if " run " in " %s " % row)
    assert "--cap-drop ALL" in run
    assert "--security-opt no-new-privileges" in run
    assert "--read-only" in run
    assert "--user 10001:10001" in run
    assert "--network hh-auth-runtime-1" in run
    assert "HH_BROWSER_PROXY=http://egress:8080" in run
    assert "--publish" not in run and "-p " not in run
    assert "/var/run/docker.sock" not in run
    connect_rows = [row for row in rendered if " network connect " in " %s " % row]
    assert any(
        row.endswith("hh-auth-runtime-1 hh-egress-proxy")
        for row in connect_rows
    )
    assert any(
        row.endswith("hh-auth-runtime-1 hh-display-gateway")
        for row in connect_rows
    )
    compile(engine.snapshot_program(), "<snapshot-program>", "exec")


@pytest.mark.asyncio
async def test_docker_destroy_treats_not_found_as_success_and_retries_partial_cleanup():
    engine = DockerRuntimeEngine(
        browser_image="registry.example/hh-browser@sha256:" + "a" * 64,
        gateway_container="hh-display-gateway",
        egress_proxy_container="hh-egress-proxy",
    )
    calls = []
    first_network_remove = True
    network_exists = True
    attached = {"hh-display-gateway", "hh-egress-proxy"}

    async def fake_run(command, check=True):
        nonlocal first_network_remove, network_exists
        del check
        calls.append(command)
        if command[1:3] == ["container", "ls"]:
            return "", 0
        if command[1:3] == ["network", "ls"]:
            return ("network-id" if network_exists else ""), 0
        if command[1:3] == ["network", "inspect"]:
            return "\n".join(sorted(attached)), 0
        if command[1:3] == ["network", "disconnect"]:
            attached.discard(command[-1])
            return "", 0
        if command[1:3] == ["network", "rm"] and first_network_remove:
            first_network_remove = False
            return "", 1
        if command[1:3] == ["network", "rm"]:
            network_exists = False
            return "", 0
        return "", 0

    engine._run = fake_run
    with pytest.raises(RuntimeError, match="cleanup incomplete"):
        await engine.destroy("runtime-1")
    await engine.destroy("runtime-1")
    await engine.destroy("runtime-1")
    assert sum(command[1:3] == ["network", "rm"] for command in calls) == 2
