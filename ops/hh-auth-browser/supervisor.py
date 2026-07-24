#!/usr/bin/env python3
"""Fail-fast supervisor for the four browser data-plane processes."""

import os
import signal
import socket
import subprocess
import sys
import time


COMMANDS = [
    ["Xvfb", ":99", "-screen", "0", "1440x900x24", "-nolisten", "tcp"],
    ["x11vnc", "-display", ":99", "-localhost", "-forever", "-shared", "-nopw", "-quiet"],
    [
        "websockify",
        "--web=/usr/share/novnc",
        "--token-plugin=TokenFile",
        "--token-source=/run/hh/websockify.tokens",
        "0.0.0.0:6080",
    ],
    ["python", "/opt/hh-browser/session_agent.py"],
]


def _wait_display(deadline):
    while time.monotonic() < deadline:
        if os.path.exists("/tmp/.X11-unix/X99"):
            return
        time.sleep(0.05)
    raise RuntimeError("Xvfb readiness timeout")


def _wait_port(port, deadline):
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.05)
    raise RuntimeError("port %d readiness timeout" % port)


def main():
    processes = []
    stopping = False

    def stop(_signal=None, _frame=None):
        nonlocal stopping
        if stopping:
            return
        stopping = True
        for process in reversed(processes):
            if process.poll() is None:
                process.terminate()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        processes.append(subprocess.Popen(COMMANDS[0]))
        _wait_display(time.monotonic() + 10)
        for command in COMMANDS[1:]:
            processes.append(subprocess.Popen(command))
        _wait_port(5900, time.monotonic() + 10)
        _wait_port(6080, time.monotonic() + 10)
        _wait_port(8765, time.monotonic() + 20)
        with open("/run/hh/ready", "w", encoding="ascii") as marker:
            marker.write("ready\n")
        while not stopping:
            for process in processes:
                code = process.poll()
                if code is not None:
                    raise RuntimeError(
                        "supervised process exited: %s (%d)"
                        % (process.args[0], code)
                    )
            time.sleep(0.2)
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        try:
            os.unlink("/run/hh/ready")
        except FileNotFoundError:
            pass
        stop()
        deadline = time.monotonic() + 5
        for process in processes:
            if process.poll() is None:
                try:
                    process.wait(max(0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    process.kill()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
