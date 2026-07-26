# HH authorization deployment and release gates

Apply Alembic through `0005_hh_destroy_outbox` before enabling authorization.
The trust boundary is one dedicated rootless HH Docker daemon containing only:

1. password/ACL-protected Redis;
2. the public-display gateway;
3. the HH-only egress proxy;
4. the privileged orchestrator;
5. ephemeral isolated browser containers.

The application and adjacent services stay outside this daemon. The application
calls the authenticated orchestrator through a host-loopback published port.
The reverse proxy terminates public TLS/WSS and forwards to the gateway's
host-loopback port. Raw VNC, CDP, browser control, Redis, and the Docker socket
are never published.

The orchestrator controls only the dedicated rootless HH Docker daemon. Never
give it `/var/run/docker.sock`, another service's daemon, or a general-purpose
daemon. A compromise of the orchestrator must not grant control over adjacent
services.

## Dedicated daemon and secrets

Create a dedicated `hh-auth` service account with rootless Docker
prerequisites. Run the installer from the repository as an administrator; it
derives a dedicated container secret GID from the account's subordinate-GID
range. Host secrets are owned by `hh-auth:<mapped-subgid>` with mode `0640`;
the mode-`0700` directory prevents every other host account from traversing
them. Runtime and release environments remain `hh-auth:hh-auth` mode `0600`.
The installer performs the exact `chown` and `chmod` operations; do not replace
them with world-readable permissions.

```sh
set -eu
sudo useradd --create-home --shell /bin/bash hh-auth
sudo grep '^hh-auth:' /etc/subgid
HH_SERVICE_USER=hh-auth HH_SERVICE_GROUP=hh-auth \
  ops/hh-auth-install-config.sh
sudoedit /etc/hh-auth/runtime.env
```

The installer is create-only: it refuses to overwrite `runtime.env` or any
secret and never truncates `release.env`. Intentional rotation requires
`HH_CONFIG_REPLACE=1`; that path creates a private backup before replacing
runtime configuration and secrets, while still preserving `release.env`.

Only `hh-auth` can traverse the directory. Containers receive only the
dedicated mapped secret GID. The rootless daemon and Compose commands run as
`hh-auth`. Start a separate labeled daemon with distinct data, exec, and socket
paths:

```sh
sudo -iu hh-auth
set -eu
install -d -m 0700 "$HOME/.local/share/hh-auth-docker" \
  "$XDG_RUNTIME_DIR/hh-auth-docker"
systemd-run --user --unit hh-auth-dockerd \
  --property Restart=always --property Delegate=yes \
  dockerd-rootless.sh \
  --host "unix://$XDG_RUNTIME_DIR/hh-auth-docker/docker.sock" \
  --data-root "$HOME/.local/share/hh-auth-docker/data" \
  --exec-root "$XDG_RUNTIME_DIR/hh-auth-docker/exec" \
  --exec-opt native.cgroupdriver=systemd \
  --label hh.authorization.daemon=dedicated
export HH_ENGINE_SOCKET="$XDG_RUNTIME_DIR/hh-auth-docker/docker.sock"
export DOCKER_HOST="unix://${HH_ENGINE_SOCKET#unix://}"
docker info
test -z "$(docker ps -aq)"
```

Set `HH_DOCKER_SYSTEMD_UNIT=hh-auth-dockerd.service` in `runtime.env`. The
release gate rejects a daemon unless Docker reports rootless security mode,
cgroup v2, and the systemd cgroup driver, and the named active user unit
reports `Delegate=yes`.

Redis disables the default user. Gateway and orchestrator use different ACL
users, different secrets, the `hh:display:*` key prefix, and only the commands
required by their own atomic Lua lifecycle operations. Its entrypoint is baked
into the custom digest-scanned image; production Compose has no executable
host bind mount.

In the rootless user namespace, the host-owned daemon socket is intentionally
visible inside the orchestrator as `root:root`. Only the orchestrator receives
supplementary container group `0`; gateway, Redis, and orchestrator separately
receive the dedicated secret GID only where their declared secrets require it.
All long-running service processes remain non-root.

## Build and supply-chain gate

Run this only after the installer and after editing `runtime.env`. Production
Compose is image-only. Build and push all five local images, including the
Redis ACL/bootstrap image, install immutable digests into the existing
`release.env`, then scan every deployed image:

```sh
set -eu
export PYTHON_BASE_IMAGE='registry.example/python@sha256:<64-hex-digest>'
export REDIS_BASE_IMAGE='registry.example/redis@sha256:<64-hex-digest>'
export HH_IMAGE_REGISTRY='registry.example/hh'
export HH_IMAGE_TAG='2026-07-24.1'
export HH_RELEASE_ENV=/etc/hh-auth/release.env
ops/hh-auth-build-images.sh
cat /etc/hh-auth/release.env
set -a
. /etc/hh-auth/runtime.env
. /etc/hh-auth/release.env
set +a
SBOM_OUTPUT_DIR=artifacts/sbom ops/hh-auth-security-gate.sh
```

`syft` and `grype` are mandatory. The gate emits SPDX JSON and rejects high or
critical vulnerabilities. `PYTHON_BASE_IMAGE`, `REDIS_BASE_IMAGE`,
`REDIS_IMAGE`, `HH_BROWSER_IMAGE`, `HH_GATEWAY_IMAGE`,
`HH_ORCHESTRATOR_IMAGE`, and `HH_EGRESS_IMAGE` must all be digest references;
mutable tags fail closed. Runtime is sourced first and generated release
configuration last, so fresh immutable digests cannot be shadowed.

## Image-only production deployment

This is the final step: installer → edit runtime → build/install release →
deploy. Every Docker and Compose command must target the dedicated socket:

```sh
set -eu
cd /srv/hh-ai-agent
set -a
. /etc/hh-auth/runtime.env
. /etc/hh-auth/release.env
set +a
export DOCKER_HOST="unix://${HH_ENGINE_SOCKET#unix://}"
.venv/bin/python -m ops.hh_auth_runtime.readiness
docker compose --env-file /etc/hh-auth/runtime.env \
  --env-file /etc/hh-auth/release.env \
  -f ops/hh-auth-runtime.compose.yml config --quiet
docker compose --env-file /etc/hh-auth/runtime.env \
  --env-file /etc/hh-auth/release.env \
  -f ops/hh-auth-runtime.compose.yml up -d --wait --no-build
```

`hh-auth-gateway-redis` contains only gateway and Redis.
`hh-auth-orchestrator-redis` contains only orchestrator and Redis. The
application is on neither network. Gateway and orchestrator bind only
`127.0.0.1:${HH_GATEWAY_PORT}` and
`127.0.0.1:${HH_ORCHESTRATOR_PORT}` respectively. The reverse proxy forwards
the distinct `HH_DISPLAY_PUBLIC_ORIGIN` to the gateway loopback port.

Each authorization receives an internal network containing only its browser,
gateway, and egress proxy. The browser is non-root, read-only, cap-dropped,
no-new-privileges, PID/CPU/memory/tmpfs limited, and has no published port.
Chromium is forced through `http://egress:8080`. The proxy resolves hosts
itself, permits CONNECT port 443 only for the reviewed HH allowlist, rejects
private/link-local/metadata answers, limits concurrent connections and
aggregate headers, and applies one whole-handshake and one tunnel deadline.

## Application settings

```text
HH_AUTH_ENABLED=false
HH_DISPLAY_ORCHESTRATOR_URL=http://127.0.0.1:8099
HH_DISPLAY_PUBLIC_BASE_URL=https://hh-display.example.com
HH_DISPLAY_ORCHESTRATOR_TOKEN=<same value as HH_ORCHESTRATOR_TOKEN>
HH_AUTH_MAX_GLOBAL_SESSIONS=4
HH_AUTH_MAX_SESSIONS_PER_USER=1
HH_LOGIN_TOKEN_RETENTION_SECONDS=86400
HH_AUTH_CLEANUP_INTERVAL_SECONDS=60
HH_IDENTITY_HMAC_KEYS=v1:<base64url-encoded-32-byte-secret>
HH_IDENTITY_HMAC_ACTIVE_VERSION=v1
```

Keep `HH_AUTH_ENABLED=false` through all machine and human gates. Runtime
cleanup attempts bounded Redis revocation and Docker destruction independently:
a Redis stall leaves the durable outbox pending but cannot prevent browser and
network destruction. SQLite WAL uses an exclusive single-worker lock and
`WEB_CONCURRENCY=1`.

`HH_IDENTITY_HMAC_KEYS` is a dedicated pseudonymization keyring and must not
reuse `SESSION_ENCRYPTION_KEYS`. Encryption-key rotation therefore cannot
change HH account fingerprints. Fingerprints persist their HMAC version:
adding a new identity key and making it active affects only previously unseen
identities, while an existing trial ledger remains pinned to any matching
configured version. Authenticated login computes every retained version
candidate only in process memory, takes deterministic transaction-scoped
advisory locks for those pseudonyms, and reconciles both HH-account and trial
ledger rows before persisting one pair. This also covers the interval before a
trial ledger exists. Conflicting matches across versions stop for manual
review; they are never merged automatically.

Never remove an identity key version while
`hh_accounts.hh_identity_version` or `trial_identities.hh_identity_version`
references it; the service deliberately disables trial eligibility when it
detects such an unknown version and refuses new unpinned identity bindings.
Removing a version requires a separate, reviewed re-pseudonymization migration
with authenticated HH evidence.

Migration `0009_trial_approval` treats all pre-0009 HH hashes as legacy
session-token derivatives: it clears them, preserves trial counters in a
Telegram-bound ledger, and attaches the stable versioned fingerprint on the
next positive authenticated HH login. Do not log either the raw HH account
identifier or any HMAC key.

## Local machine-verifiable gates

The local smoke uses the actual `create_app`, orchestrator, and
`create_gateway_app` paths. A generated CA verifies HTTP-client TLS. The browser
uses a certificate SPKI pin—this is not an OS CA trust claim. It selects
portable Playwright Chromium when installed; set
`PLAYWRIGHT_CHROMIUM_EXECUTABLE` only when an explicit browser is required.
The smoke covers top-level opening, one-time access replay rejection,
cookie-backed reload and reopening from the original spent-fragment application
link, clean release, dropped-lease recovery, exact
Origin, heartbeat, revoke/expiry closure, snapshot, and cleanup retry.

```sh
PYTHONPYCACHEPREFIX=/tmp/hh-auth-pyc \
  .venv/bin/python -m ops.hh_auth_runtime.smoke

TEST_DATABASE_URL=postgresql+asyncpg://hh_test_user@127.0.0.1:55432/hh_ai_agent_test \
  PYTHONPYCACHEPREFIX=/tmp/hh-auth-pyc \
  .venv/bin/python -m pytest \
  tests/unit/test_hh_runtime.py \
  tests/unit/test_hh_runtime_api.py \
  tests/unit/test_hh_runtime_artifacts.py \
  tests/unit/test_hh_runtime_readiness.py \
  tests/integration/test_hh_runtime_smoke.py \
  tests/integration/test_hh_authorization.py \
  tests/integration/test_schema_constraints.py -q
```

## VPS and credential-dependent gates

On the target VPS, run the scanner and exact fail-closed topology/runtime gate:

```sh
set -eu
cd /srv/hh-ai-agent
set -a
. /etc/hh-auth/runtime.env
. /etc/hh-auth/release.env
set +a
export DOCKER_HOST="unix://${HH_ENGINE_SOCKET#unix://}"
.venv/bin/python -m ops.hh_auth_runtime.readiness
SBOM_OUTPUT_DIR=/var/lib/hh-auth/sbom ops/hh-auth-security-gate.sh
ops/hh-auth-release-gate.sh
curl --fail --proto '=https' --tlsv1.2 \
  https://hh-display.example.com/health
```

The release gate checks dedicated-daemon adjacent-service isolation, all four
healthchecks, Redis ACL separation/default-user denial, DNS policy, static and
per-runtime network membership, browser resource limits, raw-port isolation,
and a forced cleanup failure followed by a convergent retry. Browser
`HostConfig` remains supplementary evidence: after launching the real browser,
the gate reads the actual effective cgroup v2 `memory.max`, `pids.max`, and
`cpu.max` files inside it and rejects missing, unbounded, or mismatched limits.

Only after every command succeeds may a user perform one real HH.ru login.
Credentials and verification codes are typed only into the isolated top-level
display tab, never into the application, API, logs, tests, or support chat.
Confirm app-side completion, cookie-backed display reload, hard expiry closure,
and no stale `hh.authorization.runtime` containers. Then, and only then, set
`HH_AUTH_ENABLED=true`.
