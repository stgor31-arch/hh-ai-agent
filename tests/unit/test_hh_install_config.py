import os
import subprocess
from pathlib import Path


ROOT = Path(__file__).parents[2]
INSTALLER = ROOT / "ops/hh-auth-install-config.sh"


def _run_installer(tmp_path, *, replace=False):
    subgid = tmp_path / "subgid"
    subgid.write_text(
        "%s:%s:65536\n" % (os.environ.get("USER", "unknown"), os.getgid())
    )
    environment = os.environ.copy()
    environment.update(
        {
            "HH_CONFIG_DIR": str(tmp_path / "config"),
            "HH_CONFIG_REPLACE": "1" if replace else "0",
            "HH_RUNTIME_TEMPLATE": str(
                ROOT / "ops/hh-auth-runtime.env.example"
            ),
            "HH_SECRET_GID": "1",
            "HH_SERVICE_USER": os.environ.get("USER", ""),
            "HH_SERVICE_GROUP": str(os.getgid()),
            "HH_SUBGID_FILE": str(subgid),
            "HH_SUDO": "",
        }
    )
    return subprocess.run(
        [str(INSTALLER)],
        cwd=ROOT,
        env=environment,
        text=True,
        capture_output=True,
    )


def test_installer_refuses_overwrite_and_never_truncates_release_env(tmp_path):
    first = _run_installer(tmp_path)
    assert first.returncode == 0, first.stderr
    config = tmp_path / "config"
    runtime = config / "runtime.env"
    release = config / "release.env"
    runtime.write_text(runtime.read_text() + "\nPRESERVE_RUNTIME=yes\n")
    release.write_text("REDIS_IMAGE=preserve-this-release\n")

    refused = _run_installer(tmp_path)

    assert refused.returncode != 0
    assert "refusing to overwrite" in refused.stderr
    assert "PRESERVE_RUNTIME=yes" in runtime.read_text()
    assert release.read_text() == "REDIS_IMAGE=preserve-this-release\n"


def test_explicit_replace_backs_up_runtime_but_preserves_release_env(tmp_path):
    assert _run_installer(tmp_path).returncode == 0
    config = tmp_path / "config"
    runtime = config / "runtime.env"
    release = config / "release.env"
    runtime.write_text(runtime.read_text() + "\nOLD_RUNTIME=yes\n")
    release.write_text("HH_BROWSER_IMAGE=preserve-release\n")

    replaced = _run_installer(tmp_path, replace=True)

    assert replaced.returncode == 0, replaced.stderr
    assert "OLD_RUNTIME=yes" not in runtime.read_text()
    backups = list(config.glob("backup-*"))
    assert len(backups) == 1
    assert "OLD_RUNTIME=yes" in (backups[0] / "runtime.env").read_text()
    assert release.read_text() == "HH_BROWSER_IMAGE=preserve-release\n"
    for secret in (
        "redis-gateway-password",
        "redis-orchestrator-password",
        "gateway-cookie-key",
    ):
        path = config / secret
        assert path.stat().st_mode & 0o777 == 0o640
