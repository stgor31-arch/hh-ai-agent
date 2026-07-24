#!/bin/sh
set -eu

# Fail-closed production checks: adjacent service isolation, Redis ACL,
# DNS policy, resource limits, network membership, raw port exposure, and a
# forced cleanup retry.

runtime_env=${HH_RUNTIME_ENV_FILE:-/etc/hh-auth/runtime.env}
release_env=${HH_RELEASE_ENV_FILE:-/etc/hh-auth/release.env}
config_dir=$(dirname "$runtime_env")
test "$(dirname "$release_env")" = "$config_dir"
test ! -L "$config_dir"
test "$(stat -c %a "$config_dir")" = 700
test "$(stat -c %u "$config_dir")" = "$(id -u)"
test -r "$runtime_env"
test -r "$release_env"
test ! -L "$runtime_env"
test ! -L "$release_env"
test "$(stat -c %a "$runtime_env")" = 600
test "$(stat -c %a "$release_env")" = 600
test "$(stat -c %u "$runtime_env")" = "$(id -u)"
test "$(stat -c %u "$release_env")" = "$(id -u)"
set -a
. "$runtime_env"
. "$release_env"
set +a

: "${HH_ENGINE_SOCKET:?set dedicated rootless daemon socket}"
: "${HH_DOCKER_SYSTEMD_UNIT:?set dedicated rootless daemon systemd unit}"
: "${HH_ORCHESTRATOR_TOKEN:?set orchestrator token}"
: "${REDIS_IMAGE:?set digest-pinned custom Redis image}"
: "${HH_REDIS_GATEWAY_PASSWORD_FILE:?set gateway Redis password file}"
: "${HH_REDIS_ORCHESTRATOR_PASSWORD_FILE:?set orchestrator Redis password file}"
: "${HH_GATEWAY_COOKIE_KEY_FILE:?set gateway cookie key file}"

export DOCKER_HOST="unix://${HH_ENGINE_SOCKET#unix://}"
compose='ops/hh-auth-runtime.compose.yml'
orchestrator_url="http://127.0.0.1:${HH_ORCHESTRATOR_PORT:-8099}"
runtime_id=''
blocker='hh-release-gate-blocker'

cleanup() {
  docker rm -f "$blocker" >/dev/null 2>&1 || true
  if test -n "$runtime_id"; then
    curl --silent --show-error --request DELETE \
      --header "Authorization: Bearer $HH_ORCHESTRATOR_TOKEN" \
      "$orchestrator_url/v1/hh-sessions/$runtime_id" >/dev/null || true
  fi
}
trap cleanup EXIT INT TERM

# Rootless subordinate-GID mapping: host files remain private while the three
# exact containers receive only the mapped in-container secret group.
subgid_entry=$(awk -F: -v user="$(id -un)" \
  '$1 == user {print $2 ":" $3; exit}' /etc/subgid)
test "$HH_SUBGID_START:$HH_SUBGID_COUNT" = "$subgid_entry"
test "$HH_SECRET_HOST_GID" = \
  "$((HH_SUBGID_START + HH_SECRET_GID - 1))"
test "$HH_DOCKER_SOCKET_GID" = 0
for secret in \
  "$HH_REDIS_GATEWAY_PASSWORD_FILE" \
  "$HH_REDIS_ORCHESTRATOR_PASSWORD_FILE" \
  "$HH_GATEWAY_COOKIE_KEY_FILE"
do
  test ! -L "$secret"
  test "$(stat -c %a "$secret")" = 640
  test "$(stat -c %u "$secret")" = "$(id -u)"
  test "$(stat -c %g "$secret")" = "$HH_SECRET_HOST_GID"
  test "$(wc -c < "$secret")" -ge 32
done

docker info --format '{{json .Labels}}' | \
  jq -e 'index("hh.authorization.daemon=dedicated") != null' >/dev/null
ops/hh-auth-cgroup-gate.sh daemon "$HH_DOCKER_SYSTEMD_UNIT"
PYTHONPATH=.:app .venv/bin/python -m ops.hh_auth_runtime.readiness >/dev/null
docker compose --env-file "$runtime_env" --env-file "$release_env" \
  -f "$compose" config --quiet
docker compose --env-file "$runtime_env" --env-file "$release_env" \
  -f "$compose" up -d --wait --no-build

# adjacent service isolation: the dedicated daemon must host only this stack.
expected=$(printf '%s\n' hh-display-gateway hh-egress-proxy hh-gateway-store \
  hh-privileged-orchestrator | sort)
actual=$(docker ps --format '{{.Names}}' | sort)
test "$actual" = "$expected"
docker exec hh-privileged-orchestrator docker version >/dev/null
test "$(docker exec hh-privileged-orchestrator \
  stat -c '%u:%g' /run/hh-engine/docker.sock)" = "0:0"
docker exec hh-privileged-orchestrator docker info \
  --format '{{json .Labels}}' | \
  jq -e 'index("hh.authorization.daemon=dedicated") != null' >/dev/null

# Redis ACL: distinct users work only with their own strong secret, while the
# default user and commands outside the narrow key/command ACL fail.
gateway_password=$(cat "$HH_REDIS_GATEWAY_PASSWORD_FILE")
orchestrator_password=$(cat "$HH_REDIS_ORCHESTRATOR_PASSWORD_FILE")
test "$(docker exec -e REDISCLI_AUTH="$gateway_password" hh-gateway-store \
  redis-cli --user gateway --raw ping)" = PONG
test "$(docker exec -e REDISCLI_AUTH="$orchestrator_password" hh-gateway-store \
  redis-cli --user orchestrator --raw ping)" = PONG
docker exec hh-gateway-store redis-cli ping 2>&1 | grep -Eq 'NOAUTH|AUTH'
docker exec -e REDISCLI_AUTH="$gateway_password" hh-gateway-store \
  redis-cli --user gateway CONFIG GET '*' 2>&1 | grep -q NOPERM

# Static network membership: the application is outside this daemon and Redis
# is reachable only over its two service-specific internal networks.
test "$(docker network inspect hh-auth-gateway-redis \
  --format '{{range .Containers}}{{println .Name}}{{end}}' | sort)" = \
  "$(printf '%s\n' hh-display-gateway hh-gateway-store | sort)"
test "$(docker network inspect hh-auth-orchestrator-redis \
  --format '{{range .Containers}}{{println .Name}}{{end}}' | sort)" = \
  "$(printf '%s\n' hh-gateway-store hh-privileged-orchestrator | sort)"

# DNS policy: public HH addresses pass; loopback/private/metadata and unrelated
# hosts fail before the release creates a browser.
PYTHONPATH=.:app .venv/bin/python - <<'PY'
import ipaddress
from ops.hh_auth_runtime.policy import EgressPolicy
p = EgressPolicy(("hh.ru", ".hh.ru", ".hhcdn.ru"))
assert p.allows("api.hh.ru", ipaddress.ip_address("93.184.216.34"))
for address in ("127.0.0.1", "10.0.0.1", "169.254.169.254"):
    assert not p.allows("api.hh.ru", ipaddress.ip_address(address))
assert not p.allows("evil.example", ipaddress.ip_address("93.184.216.34"))
PY

expires_at=$(PYTHONPATH=.:app .venv/bin/python - <<'PY'
from datetime import datetime, timedelta, timezone
print((datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat())
PY
)
created=$(curl --fail --silent --show-error \
  --header "Authorization: Bearer $HH_ORCHESTRATOR_TOKEN" \
  --header 'Content-Type: application/json' \
  --data "{\"authorization_session_id\":\"aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa\",\"user_id\":\"bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb\",\"generation\":1,\"expires_at\":\"$expires_at\"}" \
  "$orchestrator_url/v1/hh-sessions")
runtime_id=$(printf '%s' "$created" | jq -er .runtime_id)
browser="hh-browser-$runtime_id"
network="hh-auth-$runtime_id"

# HostConfig flags are supplementary evidence; the fail-closed gate also reads
# the actual effective cgroup v2 files from the real launched browser.
ops/hh-auth-cgroup-gate.sh browser "$browser" \
  805306368 128 1000000000 '100000 100000'
test -z "$(docker port "$browser")"
test "$(docker network inspect "$network" \
  --format '{{range .Containers}}{{println .Name}}{{end}}' | sort)" = \
  "$(printf '%s\n' "$browser" hh-display-gateway hh-egress-proxy | sort)"

# forced cleanup retry: a deliberate blocker makes the first network removal
# fail, but engine destruction still removes the browser and the next retry
# converges after the blocker is removed.
docker run -d --name "$blocker" --network "$network" --entrypoint sh \
  "$REDIS_IMAGE" -c 'sleep 300' >/dev/null
first=$(curl --fail --silent --show-error --request DELETE \
  --header "Authorization: Bearer $HH_ORCHESTRATOR_TOKEN" \
  "$orchestrator_url/v1/hh-sessions/$runtime_id")
test "$(printf '%s' "$first" | jq -er .acknowledged)" = false
test -z "$(docker ps --quiet --filter "name=^/${browser}$")"
docker rm -f "$blocker" >/dev/null
second=$(curl --fail --silent --show-error --request DELETE \
  --header "Authorization: Bearer $HH_ORCHESTRATOR_TOKEN" \
  "$orchestrator_url/v1/hh-sessions/$runtime_id")
test "$(printf '%s' "$second" | jq -er .acknowledged)" = true
runtime_id=''
test -z "$(docker network ls --quiet --filter "name=^${network}$")"

actual=$(docker ps --format '{{.Names}}' | sort)
test "$actual" = "$expected"
curl --fail --silent --show-error \
  "http://127.0.0.1:${HH_GATEWAY_PORT:-8443}/health" >/dev/null
echo "HH dedicated-daemon release gate: PASS"
