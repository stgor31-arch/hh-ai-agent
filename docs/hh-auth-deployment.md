# HH authorization deployment

Apply Alembic revision `0004_hh_auth_generations` before enabling the
routes. Build the browser image from `ops/hh-auth-browser` and deploy a
separately privileged orchestrator on a private network. The application
service itself must not have access to the Docker socket.

Required settings:

```text
HH_AUTH_ENABLED=true
HH_DISPLAY_ORCHESTRATOR_URL=https://hh-orchestrator.internal.example
HH_DISPLAY_PUBLIC_BASE_URL=https://hh-display.example.com
HH_DISPLAY_ORCHESTRATOR_TOKEN=<at least 32 random characters>
HH_AUTH_MAX_GLOBAL_SESSIONS=4
HH_AUTH_MAX_SESSIONS_PER_USER=1
HH_LOGIN_TOKEN_RETENTION_SECONDS=86400
HH_AUTH_CLEANUP_INTERVAL_SECONDS=60
```

The public application and display origins must use HTTPS with no path,
userinfo, query, or fragment. The orchestrator URL may use HTTP only on
loopback. TLS termination for both public origins must set HSTS; the display
gateway must reject unknown, expired, completed, or revoked runtime tokens.

The application reserves capacity under a PostgreSQL advisory lock, records a
hashed nonce and monotonic account generation, and accepts a snapshot only
when the authorization row, tenant, generation, expiry, and nonce still match.
Disconnect and suspension increment the generation before destroying the
runtime, so an in-flight snapshot cannot restore revoked state.

Before rollout, run:

```text
alembic upgrade head
TEST_DATABASE_URL=postgresql+asyncpg://..._test \
  python -m pytest tests/integration/test_hh_authorization.py \
  tests/integration/test_schema_constraints.py -q
python -m pytest -q
```

Do not enable `HH_AUTH_ENABLED` unless the browser image, private orchestrator,
public HTTPS display gateway, token redaction, container limits, and expiry
reaper have all been smoke-tested together.
