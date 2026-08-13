import logging
import os
import subprocess
import sys
from pathlib import Path

import yaml

from app.workers.heartbeats import EventLoopHeartbeat
from app.workers.cleanup import cleanup_owned


REPO_ROOT = Path(__file__).resolve().parents[2]


def _import_run_bot(monkeypatch):
    values = {
        "DATABASE_URL": "postgresql+asyncpg://u:p@db/app",
        "REDIS_URL": "redis://redis:6379/0",
        "TG_BOT_TOKEN": "1:secret",
        "PUBLIC_BASE_URL": "https://example.test",
        "SESSION_ENCRYPTION_KEYS": (
            "v1:YWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWE"
        ),
        "SESSION_ENCRYPTION_ACTIVE_VERSION": "v1",
        "HH_IDENTITY_HMAC_KEYS": (
            "v1:aWlpaWlpaWlpaWlpaWlpaWlpaWlpaWlpaWlpaWlpaWk"
        ),
        "HH_IDENTITY_HMAC_ACTIVE_VERSION": "v1",
        "TRIAL_IDENTITY_RETENTION_DAYS": "365",
        "SUBSCRIPTION_PRICE_STARS": "41",
        "REGULAR_PRICE_STARS": "83",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    return __import__("importlib").import_module("ops.run_bot")


def test_compose_separates_outbound_apps_from_internal_datastores():
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text())
    services = compose["services"]

    for name in ("api", "bot", "search-worker", "submission-worker"):
        assert {"backend", "outbound"} <= set(services[name]["networks"])
    for name in ("postgres", "redis", "ollama"):
        assert services[name]["networks"] == ["backend"]
        assert "ports" not in services[name]
    assert compose["networks"]["backend"]["internal"] is True
    assert (compose["networks"]["outbound"] or {}).get("internal") is not True
    assert "env_file" not in compose["x-app"]
    for key in (
        "DATABASE_URL",
        "TG_BOT_TOKEN",
        "SESSION_ENCRYPTION_KEYS",
        "HH_IDENTITY_HMAC_KEYS",
        "INTERNAL_HEALTH_TOKEN",
        "ROBOKASSA_PASSWORD1",
        "ROBOKASSA_PASSWORD2",
        "HH_DISPLAY_ORCHESTRATOR_TOKEN",
    ):
        assert compose["x-app"]["environment"][key] == ""


def test_compose_mounts_only_role_required_secrets_and_protects_tls_key():
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text())
    services = compose["services"]

    def sources(service):
        return {item["source"] for item in service.get("secrets", ())}

    assert sources(services["search-worker"]) == {
        "database_url",
        "session_encryption_keys",
    }
    assert sources(services["submission-worker"]) == {
        "database_url",
        "telegram_bot_token",
        "session_encryption_keys",
    }
    assert sources(services["scheduler"]) == {"database_url"}
    assert "robokassa_password1" not in sources(services["search-worker"])
    assert "telegram_bot_token" not in sources(services["search-worker"])
    assert services["nginx"]["secrets"] == [
        {
            "source": "tls_key",
            "target": "privkey.pem",
            "uid": "101",
            "gid": "101",
            "mode": 0o400,
        },
        {
            "source": "tls_cert",
            "target": "fullchain.pem",
            "uid": "101",
            "gid": "101",
            "mode": 0o444,
        },
    ]
    assert not any(
        item["source"] in {"tls_key", "tls_cert"}
        for name, service in services.items()
        if name != "nginx"
        for item in service.get("secrets", ())
    )
    assert services["nginx"]["entrypoint"] == ["/nginx-entrypoint.sh"]
    assert any(
        item["target"] == "/nginx-entrypoint.sh"
        and item["uid"] == "101"
        and item["mode"] == 0o555
        for item in services["nginx"]["configs"]
    )


class _ExpiringRedis:
    def __init__(self):
        self.deadline = 0
        self.value = None

    async def set(self, key, value, ex, nx=False):
        self.key = key
        self.value = value
        self.deadline = __import__("time").monotonic() + ex

    async def delete(self, key):
        self.value = None

    def current(self):
        if __import__("time").monotonic() >= self.deadline:
            return None
        return self.value


def test_wedged_worker_event_loop_cannot_refresh_heartbeat():
    async def scenario():
        redis = _ExpiringRedis()
        heartbeat = EventLoopHeartbeat(
            redis,
            "search-worker",
            interval_seconds=0.01,
            ttl_seconds=0.04,
        )
        await heartbeat.start()
        assert redis.current() == "ok"
        # Simulates SIGSTOP/event-loop wedging: no coroutine can acknowledge.
        __import__("time").sleep(0.06)
        assert redis.current() is None
        await heartbeat.stop()

    __import__("asyncio").run(scenario())


def test_heartbeat_refresh_failure_is_observed_and_stop_is_non_poisoning(caplog):
    class FailingRedis(_ExpiringRedis):
        def __init__(self):
            super().__init__()
            self.set_calls = 0
            self.delete_calls = 0

        async def set(self, key, value, ex, nx=False):
            self.set_calls += 1
            if self.set_calls > 1:
                raise RuntimeError("redis://user:secret@private/credential")
            await super().set(key, value, ex, nx)

        async def delete(self, key):
            self.delete_calls += 1
            raise ConnectionError("password=private")

    async def scenario():
        redis = FailingRedis()
        heartbeat = EventLoopHeartbeat(
            redis, "search-worker", interval_seconds=0.01, ttl_seconds=0.03
        )
        await heartbeat.start()
        await __import__("asyncio").sleep(0.04)
        assert redis.current() is None
        await heartbeat.stop()
        await heartbeat.stop()
        assert redis.delete_calls == 1

    with caplog.at_level(logging.ERROR, logger="app.workers.heartbeats"):
        __import__("asyncio").run(scenario())
    assert "RuntimeError" in caplog.text
    assert "ConnectionError" in caplog.text
    assert "secret" not in caplog.text
    assert "password" not in caplog.text


def test_owned_cleanup_runs_all_steps_once_and_preserves_cancellation():
    calls = []

    async def cancelled():
        calls.append("cancelled")
        raise __import__("asyncio").CancelledError()

    async def browser():
        calls.append("browser")

    async def bot():
        calls.append("bot")

    async def scenario():
        try:
            await cleanup_owned(cancelled, browser, bot)
        except __import__("asyncio").CancelledError:
            return
        raise AssertionError("primary cancellation was not preserved")

    __import__("asyncio").run(scenario())
    assert calls == ["cancelled", "browser", "bot"]


def test_actual_bot_main_closes_owned_session_once_on_cancellation(monkeypatch):
    required_environment = {
        "DATABASE_URL": "postgresql+asyncpg://u:p@db/app",
        "REDIS_URL": "redis://redis:6379/0",
        "TG_BOT_TOKEN": "1:secret",
        "PUBLIC_BASE_URL": "https://example.test",
        "SESSION_ENCRYPTION_KEYS": (
            "v1:YWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWE"
        ),
        "SESSION_ENCRYPTION_ACTIVE_VERSION": "v1",
        "HH_IDENTITY_HMAC_KEYS": (
            "v1:aWlpaWlpaWlpaWlpaWlpaWlpaWlpaWlpaWlpaWlpaWk"
        ),
        "HH_IDENTITY_HMAC_ACTIVE_VERSION": "v1",
        "TRIAL_IDENTITY_RETENTION_DAYS": "365",
        "SUBSCRIPTION_PRICE_STARS": "41",
        "REGULAR_PRICE_STARS": "83",
    }
    for key, value in required_environment.items():
        monkeypatch.setenv(key, value)
    run_bot = _import_run_bot(monkeypatch)

    class Registry:
        def register(self, callback):
            self.callback = callback

    class Session:
        def __init__(self):
            self.close_calls = 0

        async def close(self):
            self.close_calls += 1

    class Dispatcher:
        def __init__(self):
            self.startup = Registry()
            self.shutdown = Registry()

        async def start_polling(self, bot, **kwargs):
            assert kwargs["close_bot_session"] is False
            raise __import__("asyncio").CancelledError()

    bot = type("Bot", (), {"session": Session()})()
    monkeypatch.setattr(run_bot, "create_bot", lambda: bot)
    monkeypatch.setattr(run_bot, "create_dispatcher", Dispatcher)
    monkeypatch.setattr(run_bot, "configure_logging", lambda: None)

    async def scenario():
        try:
            await run_bot.main()
        except __import__("asyncio").CancelledError:
            pass

    __import__("asyncio").run(scenario())
    assert bot.session.close_calls == 1


def test_bot_preserves_polling_error_when_session_close_also_fails(
    monkeypatch, caplog
):
    class Registry:
        def register(self, callback):
            self.callback = callback

    class Session:
        close_calls = 0

        async def close(self):
            self.close_calls += 1
            raise ValueError("token=secondary-private")

    class Dispatcher:
        startup = Registry()
        shutdown = Registry()

        async def start_polling(self, bot, **kwargs):
            raise RuntimeError("polling-primary")

    run_bot = _import_run_bot(monkeypatch)

    bot = type("Bot", (), {"session": Session()})()
    monkeypatch.setattr(run_bot, "create_bot", lambda: bot)
    monkeypatch.setattr(run_bot, "create_dispatcher", Dispatcher)
    monkeypatch.setattr(run_bot, "configure_logging", lambda: None)
    with caplog.at_level(logging.ERROR, logger="ops.run_bot"):
        with __import__("pytest").raises(RuntimeError, match="polling-primary"):
            __import__("asyncio").run(run_bot.main())
    assert bot.session.close_calls == 1
    assert "ValueError" in caplog.text
    assert "secondary-private" not in caplog.text


def test_bot_preserves_polling_cancellation_when_session_close_fails(
    monkeypatch,
):
    class Registry:
        def register(self, callback):
            self.callback = callback

    class Session:
        close_calls = 0

        async def close(self):
            self.close_calls += 1
            raise RuntimeError("secondary")

    class Dispatcher:
        startup = Registry()
        shutdown = Registry()

        async def start_polling(self, bot, **kwargs):
            raise __import__("asyncio").CancelledError()

    run_bot = _import_run_bot(monkeypatch)

    bot = type("Bot", (), {"session": Session()})()
    monkeypatch.setattr(run_bot, "create_bot", lambda: bot)
    monkeypatch.setattr(run_bot, "create_dispatcher", Dispatcher)
    monkeypatch.setattr(run_bot, "configure_logging", lambda: None)
    with __import__("pytest").raises(__import__("asyncio").CancelledError):
        __import__("asyncio").run(run_bot.main())
    assert bot.session.close_calls == 1


def test_bot_surfaces_session_close_error_when_polling_succeeds(monkeypatch):
    class Registry:
        def register(self, callback):
            self.callback = callback

    class Session:
        close_calls = 0

        async def close(self):
            self.close_calls += 1
            raise LookupError("close-primary")

    class Dispatcher:
        startup = Registry()
        shutdown = Registry()

        async def start_polling(self, bot, **kwargs):
            return None

    run_bot = _import_run_bot(monkeypatch)
    bot = type("Bot", (), {"session": Session()})()
    monkeypatch.setattr(run_bot, "create_bot", lambda: bot)
    monkeypatch.setattr(run_bot, "create_dispatcher", Dispatcher)
    monkeypatch.setattr(run_bot, "configure_logging", lambda: None)

    with __import__("pytest").raises(LookupError, match="close-primary"):
        __import__("asyncio").run(run_bot.main())
    assert bot.session.close_calls == 1


def test_heartbeat_delete_cancellation_runs_later_cleanup_then_rethrows():
    class Redis(_ExpiringRedis):
        async def delete(self, key):
            raise __import__("asyncio").CancelledError()

    calls = []

    async def scenario():
        heartbeat = EventLoopHeartbeat(Redis(), "bot")
        await heartbeat.start()

        async def later_cleanup():
            calls.append("later")

        await cleanup_owned(heartbeat.stop, later_cleanup)

    with __import__("pytest").raises(__import__("asyncio").CancelledError):
        __import__("asyncio").run(scenario())
    assert calls == ["later"]


def test_nginx_preflight_rejects_symlink_and_writable_key(tmp_path):
    script = REPO_ROOT / "ops/nginx-entrypoint.sh"
    key = tmp_path / "key"
    cert = tmp_path / "cert"
    config = tmp_path / "nginx.conf"
    for path in (key, cert, config):
        path.write_text("not-a-private-key-value")
    key.chmod(0o600)
    cert.chmod(0o444)
    config.chmod(0o444)
    env = {
        **os.environ,
        "NGINX_KEY_FILE": str(key),
        "NGINX_CERT_FILE": str(cert),
        "NGINX_CONFIG_FILE": str(config),
        "NGINX_EXPECTED_UID": str(os.getuid()),
        "NGINX_EXPECTED_GID": str(os.getgid()),
        "NGINX_DRY_RUN": "1",
    }
    writable = subprocess.run(
        [str(script)], env=env, text=True, capture_output=True, check=False
    )
    assert writable.returncode != 0
    assert "private key permissions" in writable.stderr
    assert "not-a-private-key-value" not in writable.stderr

    key.chmod(0o400)
    wrong_owner = subprocess.run(
        [str(script)],
        env={**env, "NGINX_EXPECTED_UID": str(os.getuid() + 1)},
        text=True,
        capture_output=True,
        check=False,
    )
    assert wrong_owner.returncode != 0
    assert "permissions or ownership" in wrong_owner.stderr

    key.chmod(0o000)
    unreadable = subprocess.run(
        [str(script)], env=env, text=True, capture_output=True, check=False
    )
    assert unreadable.returncode != 0
    assert (
        "unreadable" in unreadable.stderr
        or "permissions or ownership" in unreadable.stderr
    )

    key.chmod(0o400)
    valid = subprocess.run(
        [str(script)], env=env, text=True, capture_output=True, check=False
    )
    assert valid.returncode == 0

    key.unlink()
    key.symlink_to(cert)
    symlink = subprocess.run(
        [str(script)], env=env, text=True, capture_output=True, check=False
    )
    assert symlink.returncode != 0
    assert "regular non-symlink" in symlink.stderr


def test_heartbeat_wrapper_does_not_run_independent_redis_sidecar():
    wrapper = (REPO_ROOT / "ops/run-with-heartbeat.sh").read_text()

    assert "python -m ops.heartbeat" not in wrapper


def test_every_enabled_worker_starts_heartbeat_from_its_event_loop():
    sources = {
        "search-worker": REPO_ROOT / "app/workers/settings.py",
        "submission-worker": REPO_ROOT / "app/workers/submission_jobs.py",
        "scheduler": REPO_ROOT / "app/workers/deployment.py",
        "bot": REPO_ROOT / "ops/run_bot.py",
    }

    for service_name, path in sources.items():
        source = path.read_text()
        assert "start_worker_heartbeat" in source
        assert 'start_worker_heartbeat(' in source
        assert '"%s"' % service_name in source
        assert "stop_worker_heartbeat" in source


def test_ai_worker_is_disabled_until_real_consumer_is_wired():
    service = yaml.safe_load(
        (REPO_ROOT / "docker-compose.yml").read_text()
    )["services"]["ai-worker"]

    assert service["profiles"] == ["task14-ai"]
    assert "run-with-heartbeat.sh" not in service["command"]


def test_docker_build_and_runtime_use_same_python_abi_image():
    dockerfile = (REPO_ROOT / "Dockerfile").read_text().splitlines()
    images = [line.split()[1] for line in dockerfile if line.startswith("FROM ")]

    assert len(images) == 2
    assert images[0] == images[1]
    assert "playwright/python:v1.60.0-" in images[0]


def _write_executable(path, content):
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


def test_heartbeat_is_not_started_when_worker_exits_before_readiness(tmp_path):
    bin_dir = tmp_path / "bin"
    ready_dir = tmp_path / "ready"
    bin_dir.mkdir()
    log = tmp_path / "calls"
    _write_executable(
        bin_dir / "python",
        "#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$CALL_LOG\"\nexit 0\n",
    )
    _write_executable(bin_dir / "worker", "#!/bin/sh\nexit 17\n")
    env = {
        **os.environ,
        "PATH": "%s:%s" % (bin_dir, os.environ["PATH"]),
        "READY_DIR": str(ready_dir),
        "CALL_LOG": str(log),
        "READINESS_TIMEOUT_SECONDS": "2",
    }

    result = subprocess.run(
        [str(REPO_ROOT / "ops/run-with-heartbeat.sh"), "search-worker", "worker"],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert not log.exists()


def test_wrapper_propagates_ready_worker_exit_without_sidecar(tmp_path):
    bin_dir = tmp_path / "bin"
    ready_dir = tmp_path / "ready"
    bin_dir.mkdir()
    ready_dir.mkdir()
    _write_executable(
        bin_dir / "worker",
        (
            "#!/bin/sh\n: > \"$READY_DIR/search-worker.ready\"\n"
            "exit 9\n"
        ),
    )
    started = __import__("time").monotonic()
    result = subprocess.run(
        [str(REPO_ROOT / "ops/run-with-heartbeat.sh"), "search-worker", "worker"],
        env={
            **os.environ,
            "PATH": "%s:%s" % (bin_dir, os.environ["PATH"]),
            "READY_DIR": str(ready_dir),
            "READINESS_TIMEOUT_SECONDS": "10",
        },
        text=True,
        capture_output=True,
        check=False,
        timeout=5,
    )

    assert result.returncode == 9
    assert __import__("time").monotonic() - started < 5
    assert "heartbeat process failed" not in result.stderr


def test_restore_fails_when_maintenance_database_is_production(tmp_path):
    identity = tmp_path / "identity"
    identity.write_text("fake", encoding="utf-8")
    identity.chmod(0o400)
    pgpass = tmp_path / "pgpass"
    pgpass.write_text("*:*:*:user:fake", encoding="utf-8")
    pgpass.chmod(0o400)
    result = subprocess.run(
        [str(REPO_ROOT / "ops/restore-check.sh")],
        env={
            **os.environ,
            "BACKUP_DIR": str(tmp_path),
            "BACKUP_ROOT": str(tmp_path),
            "AGE_IDENTITY_FILE": str(identity),
            "PGHOST": "db",
            "PGPORT": "5432",
            "PGUSER": "user",
            "PGPASSFILE": str(pgpass),
            "PRODUCTION_DATABASE": "hh",
            "PGMAINTENANCE": "hh",
        },
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert "maintenance database" in result.stderr
    assert "restore_verified" not in result.stdout


def test_restore_cleanup_failure_never_reports_success(tmp_path):
    bin_dir = tmp_path / "bin"
    backups = tmp_path / "backups"
    bin_dir.mkdir()
    backups.mkdir()
    os.symlink(sys.executable, bin_dir / "python")
    identity = tmp_path / "identity"
    identity.write_text("fake", encoding="utf-8")
    identity.chmod(0o400)
    pgpass = tmp_path / "pgpass"
    pgpass.write_text("*:*:*:user:fake", encoding="utf-8")
    pgpass.chmod(0o400)
    encrypted = backups / "hh-verified.dump.age"
    encrypted.write_text("encrypted", encoding="utf-8")
    (backups / "hh-verified.dump.age.verified").write_text("ok")
    for name, body in {
        "age": '#!/bin/sh\nwhile [ "$#" -gt 0 ]; do if [ "$1" = "--output" ]; then shift; : > "$1"; fi; shift; done\n',
        "pg_restore": "#!/bin/sh\nexit 0\n",
        "createdb": "#!/bin/sh\nexit 0\n",
        "psql": "#!/bin/sh\ncat >/dev/null\nexit 0\n",
        "dropdb": "#!/bin/sh\nexit 9\n",
        "sleep": "#!/bin/sh\nexit 0\n",
    }.items():
        _write_executable(bin_dir / name, body)
    result = subprocess.run(
        [str(REPO_ROOT / "ops/restore-check.sh")],
        env={
            **os.environ,
            "PATH": "%s:%s" % (bin_dir, os.environ["PATH"]),
            "BACKUP_DIR": str(backups),
            "BACKUP_ROOT": str(backups),
            "AGE_IDENTITY_FILE": str(identity),
            "PGHOST": "db",
            "PGPORT": "5432",
            "PGUSER": "user",
            "PGPASSFILE": str(pgpass),
            "PRODUCTION_DATABASE": "hh",
            "PGMAINTENANCE": "postgres",
        },
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert "restore_verified" not in result.stdout
    assert "cleanup failed" in result.stderr


def test_backup_uses_collision_resistant_names_and_keeps_verified_artifacts(
    tmp_path
):
    bin_dir = tmp_path / "bin"
    backups = tmp_path / "backups"
    bin_dir.mkdir()
    backups.mkdir()
    for name in ("identity", "recipient", "pgpass"):
        secret = tmp_path / name
        secret.write_text("fake", encoding="utf-8")
        secret.chmod(0o400)
    scripts = {
        "flock": "#!/bin/sh\nexit 0\n",
        "date": "#!/bin/sh\nprintf '20260730T120000Z\\n'\n",
        "pg_dump": (
            "#!/bin/sh\nfor value do case \"$value\" in --file=*) "
            "target=${value#--file=};; esac; done\n: > \"$target\"\n"
        ),
        "pg_restore": "#!/bin/sh\nexit 0\n",
        "age": (
            "#!/bin/sh\noutput=\ninput=\nwhile [ \"$#\" -gt 0 ]; do "
            "case \"$1\" in --output) shift; output=$1;; "
            "--encrypt|--decrypt) ;; --recipients-file|--identity) shift;; "
            "*) input=$1;; esac; shift; done\ncp \"$input\" \"$output\"\n"
        ),
        "sync": "#!/bin/sh\nexit 0\n",
    }
    for name, body in scripts.items():
        _write_executable(bin_dir / name, body)
    os.symlink(sys.executable, bin_dir / "python")
    env = {
        **os.environ,
        "PATH": "%s:%s" % (bin_dir, os.environ["PATH"]),
        "BACKUP_DIR": str(backups),
        "BACKUP_ROOT": str(backups),
        "AGE_IDENTITY_FILE": str(tmp_path / "identity"),
        "AGE_RECIPIENT_FILE": str(tmp_path / "recipient"),
        "PGPASSFILE": str(tmp_path / "pgpass"),
        "PGHOST": "db",
        "PGPORT": "5432",
        "PGUSER": "user",
        "PRODUCTION_DATABASE": "hh",
    }

    first = subprocess.run(
        [str(REPO_ROOT / "ops/backup.sh")],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    second = subprocess.run(
        [str(REPO_ROOT / "ops/backup.sh")],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert first.returncode == second.returncode == 0
    encrypted = sorted(backups.glob("hh-*.dump.age"))
    assert len(encrypted) == 2
    assert encrypted[0].name != encrypted[1].name
    assert all(Path(str(path) + ".verified").is_file() for path in encrypted)
