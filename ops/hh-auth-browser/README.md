# Isolated HH authorization browser

This image is the unprivileged data-plane container used by the dedicated
display orchestrator. One container is created per
`hh_authorization_sessions.id`; containers are never reused.

The orchestrator must run the image with all capabilities dropped,
`no-new-privileges`, a read-only root filesystem, writable tmpfs mounts only
for `/run/hh` and `/tmp`, a non-root user, CPU/memory/PID limits, and a private
Docker network. It must not publish ports 5900, 6080, or 8765 on the host.

The image generates both access tokens internally. The orchestrator reads them
once with `docker exec` from `/run/hh/{display,control}-token`, keeps them only
in memory, and never logs them. Raw VNC listens only on container loopback.
The public HTTPS display gateway validates the one-time fragment-derived access
token, maps it to exactly one runtime, and forwards WebSocket traffic only to
that runtime's private port 6080. The application talks to the orchestrator's
private control API; it never proxies credentials, pixels, VNC, or CDP.

Minimum hardened `docker run` controls:

```text
--rm --read-only --user 10001:10001 --cap-drop ALL
--security-opt no-new-privileges --pids-limit 128
--memory 768m --cpus 1
--tmpfs /run/hh:rw,noexec,nosuid,nodev,size=1m
--tmpfs /tmp:rw,noexec,nosuid,nodev,size=256m
--network hh-auth-private
```

The orchestrator must destroy the container on completion, revocation,
disconnect, suspension, expiry, application shutdown, or any snapshot error.
Only the purpose-bound encrypted Playwright storage state is persisted.
