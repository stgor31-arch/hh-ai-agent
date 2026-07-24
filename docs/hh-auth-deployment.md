# HH authorization deployment and release gates

Apply Alembic through revision `0005_hh_destroy_outbox` before enabling HH
authorization. The runtime is four separately deployed boundaries:

1. the application is control-plane only and calls the authenticated private
   orchestrator API;
2. `privileged-orchestrator` is the only service with Docker Engine access and
   implements create, snapshot, destroy, hard TTL, and durable retry;
3. `display-gateway` redeems a one-time token, stores only its hash in Redis,
   issues an HttpOnly grant, and relays opaque noVNC WebSocket bytes;
4. `egress-proxy` is the only browser path to the Internet and permits CONNECT
   port 443 only for the configured HH identity/static hostname allowlist.
5. Redis is password-authenticated from a Docker secret and multi-homed onto
   two isolated networks. The application network has no route to Redis.

Raw VNC, CDP, browser control port 8765, Redis, the orchestrator, and the engine
socket must never be published. The application must never join a per-runtime
browser network or receive credentials, pixels, keyboard events, VNC, or CDP.

## Build and supply-chain gate

Every base and deployed image is mandatory and digest-pinned. Build/push the
four local images, resolve their registry digests, then scan those four plus
Redis:

```sh
export PYTHON_BASE_IMAGE='registry.example/python@sha256:<64-hex-digest>'
docker build \
  --build-arg PYTHON_BASE_IMAGE="$PYTHON_BASE_IMAGE" \
  -f ops/hh-auth-browser/Dockerfile \
  -t registry.example/hh-browser:release .
docker push registry.example/hh-browser:release
export HH_BROWSER_IMAGE='registry.example/hh-browser@sha256:<resolved-digest>'
export HH_GATEWAY_IMAGE='registry.example/hh-auth-gateway@sha256:<resolved-digest>'
export HH_ORCHESTRATOR_IMAGE='registry.example/hh-auth-orchestrator@sha256:<resolved-digest>'
export HH_EGRESS_IMAGE='registry.example/hh-auth-egress@sha256:<resolved-digest>'
export REDIS_IMAGE='registry.example/redis@sha256:<resolved-digest>'
SBOM_OUTPUT_DIR=artifacts/sbom ops/hh-auth-security-gate.sh
```

The security gate requires `syft` and `grype`, emits SPDX JSON, and fails on
high-or-critical vulnerabilities. CI/release must not supply mutable tags to
any base or deployed image variable.

## Runtime composition

Copy `ops/hh-auth-runtime.env.example` to a root-readable deployment secret
file, create the Redis password secret, replace every placeholder, and validate
before starting:

```sh
sudo install -d -m 0700 /etc/hh-auth
openssl rand -base64 48 | sudo tee /etc/hh-auth/redis-password >/dev/null
sudo chmod 0600 /etc/hh-auth/redis-password
docker compose --env-file /etc/hh-auth/runtime.env \
  -f ops/hh-auth-runtime.compose.yml config --quiet
set -a
. /etc/hh-auth/runtime.env
set +a
PUBLIC_BASE_URL=https://accounts.example.com \
  .venv/bin/python -m ops.hh_auth_runtime.readiness
docker compose --env-file /etc/hh-auth/runtime.env \
  -f ops/hh-auth-runtime.compose.yml up -d --build --wait
```

`HH_APP_CONTROL_NETWORK` joins only the application and orchestrator.
`gateway-redis` joins only gateway and Redis; `orchestrator-redis` joins only
orchestrator and Redis. `HH_PUBLIC_EDGE_NETWORK` is shared only with the TLS
reverse proxy.
The reverse proxy must terminate HTTPS/WSS for `HH_DISPLAY_PUBLIC_ORIGIN`, set
HSTS, and forward only to `display-gateway:8443`. The public display origin and
application origin must be distinct.

Run the complete display stack on a dedicated rootless Docker daemon containing
no unrelated workloads. `HH_ENGINE_SOCKET` must point to that daemon's private
Unix socket; mounting `/var/run/docker.sock` is prohibited. Only
`privileged-orchestrator` receives this socket, as `/run/hh-engine/docker.sock`,
and its injected engine accepts only fixed create/snapshot/destroy operations.

The orchestrator creates one `--internal` network per authorization, attaches
only that browser plus the gateway and egress proxy, applies non-root,
read-only, cap-drop, no-new-privileges, PID/CPU/memory/tmpfs controls, and never
publishes a browser port. Chromium is forced to `http://egress:8080`; the proxy
resolves each hostname itself and denies non-allowlisted names plus loopback,
RFC1918, carrier-grade NAT, link-local, multicast, reserved, and metadata
addresses. Any required new HH hostname must be reviewed and added explicitly
to `HH_EGRESS_ALLOWLIST`; broad Internet suffixes are prohibited.

## Application settings

```text
HH_AUTH_ENABLED=true
HH_DISPLAY_ORCHESTRATOR_URL=http://hh-privileged-orchestrator:8099
HH_DISPLAY_PUBLIC_BASE_URL=https://hh-display.example.com
HH_DISPLAY_ORCHESTRATOR_TOKEN=<same random value as HH_ORCHESTRATOR_TOKEN>
HH_AUTH_MAX_GLOBAL_SESSIONS=4
HH_AUTH_MAX_SESSIONS_PER_USER=1
HH_LOGIN_TOKEN_RETENTION_SECONDS=86400
HH_AUTH_CLEANUP_INTERVAL_SECONDS=60
```

The application records `destroy_pending` transactionally for completed,
failed, expired, revoked, disconnected, and suspended sessions. It retries
until the orchestrator acknowledges the request. The orchestrator first
revokes the independent gateway record, then destroys the container/network;
its SQLite WAL outbox and hard TTL reaper continue after application or
orchestrator restarts. The SQLite ledger holds an exclusive worker lock and
the service must run with `WEB_CONCURRENCY=1`. One cleanup failure does not stop
other runtimes.

## Machine-verifiable pre-release gates

The local smoke creates a temporary CA, verifies TLS against that CA, runs the
actual `create_app` and `create_gateway_app` factories, and drives installed
Chrome through Playwright. It verifies the explicit top-level display tab,
strict CSP/framing, exact WebSocket Origin, one live connection, opaque relay,
active revoke/expiry closure, and idempotent destroy retry:

```sh
PYTHONPYCACHEPREFIX=/tmp/hh-auth-pyc \
  .venv/bin/python -m ops.hh_auth_runtime.smoke

TEST_DATABASE_URL=postgresql+asyncpg://hh_test_user@127.0.0.1:55432/hh_ai_agent_test \
  PYTHONPYCACHEPREFIX=/tmp/hh-auth-pyc \
  .venv/bin/python -m pytest \
  tests/unit/test_hh_runtime.py \
  tests/unit/test_hh_runtime_api.py \
  tests/unit/test_hh_runtime_artifacts.py \
  tests/integration/test_hh_runtime_smoke.py \
  tests/integration/test_hh_authorization.py \
  tests/integration/test_schema_constraints.py -q
```

On the deployment host additionally verify image build/health, DNS policy,
container limits, absence of published browser ports, expiry reaping, forced
destroy retry, TLS/WSS headers, and adjacent-service isolation.

Exact fail-closed VPS gate (replace the two public URLs only):

```sh
set -eu
cd /srv/hh-ai-agent
set -a
. /etc/hh-auth/runtime.env
set +a
export PUBLIC_BASE_URL=https://accounts.example.com
.venv/bin/python -m ops.hh_auth_runtime.readiness
SBOM_OUTPUT_DIR=/var/lib/hh-auth/sbom ops/hh-auth-security-gate.sh
docker compose --env-file /etc/hh-auth/runtime.env \
  -f ops/hh-auth-runtime.compose.yml config --quiet
docker compose --env-file /etc/hh-auth/runtime.env \
  -f ops/hh-auth-runtime.compose.yml up -d --build --wait
docker inspect hh-display-gateway hh-egress-proxy \
  hh-privileged-orchestrator --format '{{.Name}} {{.State.Health.Status}}'
test -z "$(docker ps --filter label=hh.authorization.runtime \
  --format '{{.Ports}}' | grep -v '^$' || true)"
curl --fail --proto '=https' --tlsv1.2 \
  https://hh-display.example.com/health
```

Do not enable `HH_AUTH_ENABLED=true` until all commands above pass and a human
has completed one real HH login in the isolated top-level display tab, confirmed
the app-side completion flow, then verified expiry closes the tab session and
`docker ps --filter label=hh.authorization.runtime` returns no stale runtime.

The only intentionally remaining release gate is a user-assisted real HH.ru
login with real credentials on the target VPS. Credentials and verification
codes must be typed only into the isolated noVNC browser. They must never be
entered into the application, orchestrator API, logs, tests, or support chat.
