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

## Build and supply-chain gate

Production Compose is image-only. Build and push the four local images
separately, capture immutable registry digests, then scan those images plus
Redis:

```sh
set -eu
export PYTHON_BASE_IMAGE='registry.example/python@sha256:<64-hex-digest>'
export HH_IMAGE_REGISTRY='registry.example/hh'
export HH_IMAGE_TAG='2026-07-24.1'
ops/hh-auth-build-images.sh > /tmp/hh-auth-image-digests.env
cat /tmp/hh-auth-image-digests.env
set -a
. /tmp/hh-auth-image-digests.env
. /etc/hh-auth/runtime.env
set +a
SBOM_OUTPUT_DIR=artifacts/sbom ops/hh-auth-security-gate.sh
```

`syft` and `grype` are mandatory. The gate emits SPDX JSON and rejects high or
critical vulnerabilities. `PYTHON_BASE_IMAGE`, `REDIS_IMAGE`,
`HH_BROWSER_IMAGE`, `HH_GATEWAY_IMAGE`, `HH_ORCHESTRATOR_IMAGE`, and
`HH_EGRESS_IMAGE` must all be digest references; mutable tags fail closed.

## Dedicated daemon and secrets

The service account must already have rootless Docker prerequisites. Start a
separate daemon with distinct data, exec, and socket paths:

```sh
set -eu
install -d -m 0700 "$HOME/.local/share/hh-auth-docker" \
  "$XDG_RUNTIME_DIR/hh-auth-docker"
systemd-run --user --unit hh-auth-dockerd --property Restart=always \
  dockerd-rootless.sh \
  --host "unix://$XDG_RUNTIME_DIR/hh-auth-docker/docker.sock" \
  --data-root "$HOME/.local/share/hh-auth-docker/data" \
  --exec-root "$XDG_RUNTIME_DIR/hh-auth-docker/exec"
export HH_ENGINE_SOCKET="$XDG_RUNTIME_DIR/hh-auth-docker/docker.sock"
export DOCKER_HOST="unix://${HH_ENGINE_SOCKET#unix://}"
docker info
test -z "$(docker ps -aq)"
```

Create distinct mode-0600 secrets. Copy
`ops/hh-auth-runtime.env.example` to `/etc/hh-auth/runtime.env` and replace
every placeholder:

```sh
sudo install -d -m 0700 /etc/hh-auth
openssl rand -base64 48 | sudo tee /etc/hh-auth/redis-gateway-password >/dev/null
openssl rand -base64 48 | sudo tee /etc/hh-auth/redis-orchestrator-password >/dev/null
openssl rand -base64 48 | sudo tee /etc/hh-auth/gateway-cookie-key >/dev/null
sudo chmod 0600 /etc/hh-auth/redis-gateway-password \
  /etc/hh-auth/redis-orchestrator-password /etc/hh-auth/gateway-cookie-key
```

Redis disables the default user. Gateway and orchestrator use different ACL
users, different secrets, the `hh:display:*` key prefix, and only the commands
required by atomic Lua lifecycle operations.

## Image-only production deployment

Every Docker and Compose command must target the dedicated socket:

```sh
set -eu
cd /srv/hh-ai-agent
set -a
. /etc/hh-auth/runtime.env
set +a
export DOCKER_HOST="unix://${HH_ENGINE_SOCKET#unix://}"
export PUBLIC_BASE_URL=https://accounts.example.com
.venv/bin/python -m ops.hh_auth_runtime.readiness
docker compose --env-file /etc/hh-auth/runtime.env \
  -f ops/hh-auth-runtime.compose.yml config --quiet
docker compose --env-file /etc/hh-auth/runtime.env \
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
```

Keep `HH_AUTH_ENABLED=false` through all machine and human gates. Runtime
cleanup attempts bounded Redis revocation and Docker destruction independently:
a Redis stall leaves the durable outbox pending but cannot prevent browser and
network destruction. SQLite WAL uses an exclusive single-worker lock and
`WEB_CONCURRENCY=1`.

## Local machine-verifiable gates

The local smoke uses the actual `create_app`, orchestrator, and
`create_gateway_app` paths. A generated CA verifies HTTP-client TLS. The browser
uses a certificate SPKI pin—this is not an OS CA trust claim. It selects
portable Playwright Chromium when installed; set
`PLAYWRIGHT_CHROMIUM_EXECUTABLE` only when an explicit browser is required.
The smoke covers top-level opening, one-time access replay rejection,
cookie-backed reload/reopen, clean release, dropped-lease recovery, exact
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
set +a
export DOCKER_HOST="unix://${HH_ENGINE_SOCKET#unix://}"
export PUBLIC_BASE_URL=https://accounts.example.com
.venv/bin/python -m ops.hh_auth_runtime.readiness
SBOM_OUTPUT_DIR=/var/lib/hh-auth/sbom ops/hh-auth-security-gate.sh
ops/hh-auth-release-gate.sh
curl --fail --proto '=https' --tlsv1.2 \
  https://hh-display.example.com/health
```

The release gate checks dedicated-daemon adjacent-service isolation, all four
healthchecks, Redis ACL separation/default-user denial, DNS policy, static and
per-runtime network membership, browser resource limits, raw-port isolation,
and a forced cleanup failure followed by a convergent retry.

Only after every command succeeds may a user perform one real HH.ru login.
Credentials and verification codes are typed only into the isolated top-level
display tab, never into the application, API, logs, tests, or support chat.
Confirm app-side completion, cookie-backed display reload, hard expiry closure,
and no stale `hh.authorization.runtime` containers. Then, and only then, set
`HH_AUTH_ENABLED=true`.
