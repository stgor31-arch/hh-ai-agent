import os
import subprocess
import textwrap
from pathlib import Path

import pytest


ROOT = Path(__file__).parents[2]
GATE = ROOT / "ops/hh-auth-cgroup-gate.sh"


def _fake_environment(tmp_path, **overrides):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(exist_ok=True)
    docker = fake_bin / "docker"
    docker.write_text(
        textwrap.dedent(
            """\
            #!/bin/sh
            set -eu
            if test "$1" = info; then
              case "$3" in
                *SecurityOptions*) printf '%s\\n' "${FAKE_SECURITY_OPTIONS}" ;;
                *CgroupVersion*) printf '%s\\n' "${FAKE_CGROUP_VERSION}" ;;
                *CgroupDriver*) printf '%s\\n' "${FAKE_CGROUP_DRIVER}" ;;
                *) exit 91 ;;
              esac
            elif test "$1" = inspect; then
              printf '%s\\n' '{"ReadonlyRootfs":true,"Memory":805306368,"NanoCpus":1000000000,"PidsLimit":128,"CapDrop":["ALL"],"SecurityOpt":["no-new-privileges"]}'
            elif test "$1" = exec && test "$3" = cat; then
              case "$4" in
                */memory.max) printf '%s\\n' "${FAKE_MEMORY_MAX}" ;;
                */pids.max) printf '%s\\n' "${FAKE_PIDS_MAX}" ;;
                */cpu.max) printf '%s\\n' "${FAKE_CPU_MAX}" ;;
                *) exit 92 ;;
              esac
            else
              exit 93
            fi
            """
        )
    )
    docker.chmod(0o755)
    systemctl = fake_bin / "systemctl"
    systemctl.write_text(
        textwrap.dedent(
            """\
            #!/bin/sh
            set -eu
            test "$1" = --user
            if test "$2" = is-active; then
              test "$3" = --quiet
              test "$4" = hh-auth-dockerd.service
              test "${FAKE_UNIT_ACTIVE}" = yes
            elif test "$2" = show; then
              test "$3" = hh-auth-dockerd.service
              test "$4" = --property=Delegate
              test "$5" = --value
              printf '%s\\n' "${FAKE_DELEGATE}"
            else
              exit 94
            fi
            """
        )
    )
    systemctl.chmod(0o755)
    environment = os.environ.copy()
    environment.update(
        {
            "PATH": str(fake_bin) + os.pathsep + environment["PATH"],
            "FAKE_SECURITY_OPTIONS": '["name=seccomp","name=rootless"]',
            "FAKE_CGROUP_VERSION": "2",
            "FAKE_CGROUP_DRIVER": "systemd",
            "FAKE_UNIT_ACTIVE": "yes",
            "FAKE_DELEGATE": "yes",
            "FAKE_MEMORY_MAX": "805306368",
            "FAKE_PIDS_MAX": "128",
            "FAKE_CPU_MAX": "100000 100000",
        }
    )
    environment.update(overrides)
    return environment


def _run_gate(tmp_path, mode, **overrides):
    arguments = ["/bin/sh", str(GATE), mode]
    if mode == "daemon":
        arguments.append("hh-auth-dockerd.service")
    else:
        arguments.extend(
            [
                "hh-browser-runtime-test",
                "805306368",
                "128",
                "1000000000",
                "100000 100000",
            ]
        )
    return subprocess.run(
        arguments,
        cwd=ROOT,
        env=_fake_environment(tmp_path, **overrides),
        capture_output=True,
        text=True,
    )


def test_fake_rootless_systemd_daemon_and_effective_limits_pass(tmp_path):
    daemon = _run_gate(tmp_path, "daemon")
    browser = _run_gate(tmp_path, "browser")

    assert daemon.returncode == 0, daemon.stderr
    assert browser.returncode == 0, browser.stderr


def test_flags_accepted_but_effective_cgroup_unbounded_fails(tmp_path):
    result = _run_gate(tmp_path, "browser", FAKE_MEMORY_MAX="max")

    assert result.returncode != 0
    assert "memory.max" in result.stderr


@pytest.mark.parametrize(
    "override, expected_error",
    [
        ({"FAKE_MEMORY_MAX": "805306367"}, "memory.max"),
        ({"FAKE_PIDS_MAX": "127"}, "pids.max"),
        ({"FAKE_CPU_MAX": "200000 100000"}, "cpu.max"),
        ({"FAKE_PIDS_MAX": "max"}, "pids.max"),
        ({"FAKE_CPU_MAX": "max 100000"}, "cpu.max"),
    ],
)
def test_effective_cgroup_mismatch_or_unbounded_value_fails(
    tmp_path, override, expected_error
):
    result = _run_gate(tmp_path, "browser", **override)

    assert result.returncode != 0
    assert expected_error in result.stderr


@pytest.mark.parametrize(
    "override, expected_error",
    [
        ({"FAKE_SECURITY_OPTIONS": '["name=seccomp"]'}, "rootless"),
        ({"FAKE_CGROUP_VERSION": "1"}, "cgroup v2"),
        ({"FAKE_CGROUP_DRIVER": "cgroupfs"}, "systemd cgroup driver"),
        ({"FAKE_DELEGATE": "no"}, "Delegate"),
    ],
)
def test_wrong_daemon_cgroup_prerequisite_fails(
    tmp_path, override, expected_error
):
    result = _run_gate(tmp_path, "daemon", **override)

    assert result.returncode != 0
    assert expected_error in result.stderr
