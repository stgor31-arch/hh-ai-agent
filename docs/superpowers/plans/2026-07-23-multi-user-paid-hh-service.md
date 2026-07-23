# Multi-user Paid HH.ru Service Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Convert the current single-user local HH.ru agent into a closed, multi-user VPS service with Telegram onboarding, versioned search settings, per-user status statistics, isolated HH.ru sessions, approval-only responses, a three-card trial, Telegram Stars, and standalone Robokassa billing.

**Architecture:** Build a modular monolith with a FastAPI account/auth service, an aiogram bot, PostgreSQL repositories, Redis/ARQ jobs, isolated Playwright workers, and a shared entitlement service. Keep the current vacancy parsing and submission logic behind tenant-aware adapters until it is fully migrated; no task may weaken the explicit Telegram approval gate.

**Tech Stack:** Python 3.9-compatible application code, FastAPI, aiogram 3, SQLAlchemy 2, Alembic, PostgreSQL 16, Redis 7, ARQ, Playwright Chromium, cryptography AES-GCM encryption, Ollama, pypdf, Jinja2, Docker Compose, pytest and pytest-asyncio.

## Global Constraints

- The bot is closed; access requires a single-use administrator invitation.
- Every tenant-owned row and operation requires internal `user_id`; Telegram usernames are never authorization identifiers.
- One user may have at most three active search profiles.
- Search runs approximately every 30 minutes with jitter and per-account rate limits.
- The trial permits exactly three successfully delivered vacancy cards and up to three explicitly approved real responses.
- A response is submitted only after the vacancy owner presses `✅ Отправить отклик`.
- `submitted` requires positive HH.ru confirmation; approval or HTTP success alone is insufficient.
- HH.ru passwords, SMS codes, cookies, Telegram tokens, resumes and letters must not appear in logs.
- Stored HH.ru browser sessions and sensitive resume artifacts are encrypted at rest.
- Telegram sells the digital subscription only with Stars; Robokassa checkout exists only on the standalone HTTPS account site.
- Robokassa activation requires a verified ResultURL notification; SuccessURL redirection never grants access.
- Subscription duration is 30 days, renewed manually, with reminders at 3 days, 1 day and expiry.
- Launch reference pricing is `~~700 ₽~~ 290 ₽`; the first 100 paid users retain launch eligibility only while renewing before expiry.
- All timestamps are stored in UTC; the default display timezone is `Europe/Moscow`.
- Existing unrelated working-tree changes, runtime databases, `.env`, `state.json`, CAPTCHA images and `.DS_Store` files must not be staged.
- Automated HH.ru use risk, privacy terms, offer, refund rules and self-employed receipt procedure must be reviewed and configured before production.

---

## File Structure

Create the following focused application package while keeping legacy modules available during migration:

```text
app/
  __init__.py
  config.py                    # validated environment configuration
  db.py                        # async SQLAlchemy engine/session lifecycle
  models.py                    # PostgreSQL ORM models and constraints
  enums.py                     # durable state enums
  security.py                  # token hashing and versioned encryption
  repositories/
    users.py                   # invitations, users, consent and access
    profiles.py                # profiles, immutable versions and drafts
    vacancies.py               # tenant-aware vacancy/event state
    billing.py                 # payments, subscriptions and refunds
  services/
    entitlements.py            # trial and paid-access decisions
    status.py                  # today/all-time counters and health derivation
    profile_editor.py          # validated chat editing state machine
    hh_sessions.py             # one-time login links and encrypted sessions
    search.py                  # due-profile discovery orchestration
    submissions.py             # approval-only atomic submission claims
    resumes.py                 # HH resume selection, PDF and confirmed summary
    notifications.py           # durable Telegram delivery
  bot/
    factory.py                 # bot/dispatcher construction
    keyboards.py               # persistent menu and callback keyboards
    middleware.py              # invited-user and tenant context
    onboarding.py              # invitation, consent and HH setup
    status_handlers.py         # Status menu
    settings_handlers.py       # profile list/edit/confirm flow
    vacancy_handlers.py        # cards and approval callbacks
    billing_handlers.py        # Stars, account link and payment support
    admin_handlers.py          # invitations, suspension and health
  web/
    app.py                     # FastAPI composition and health
    auth_routes.py             # one-time HH browser authentication
    billing_routes.py          # standalone account and Robokassa endpoints
    templates/
      account.html
      payment_result.html
  workers/
    settings.py                # ARQ configuration
    scheduler.py               # due searches and reminders
    search_jobs.py             # isolated browser search jobs
    submission_jobs.py         # approved response jobs
    ai_jobs.py                 # summary/relevance/letter jobs
alembic.ini
alembic/
  env.py
  versions/
docker-compose.yml
Dockerfile
ops/
  nginx.conf
  backup.sh
  restore-check.sh
tests/
  unit/
  integration/
```

Legacy `ai_analyzer.py`, `hh_client.py` and `vacancy_rules.py` remain the initial parsing/AI adapters. `main.py`, `tg_bot.py` and `database.py` are retired only after the migration and parity task passes.

---

### Task 1: Application Foundation, Configuration and Service Health

**Files:**
- Create: `app/__init__.py`
- Create: `app/config.py`
- Create: `app/db.py`
- Create: `app/web/app.py`
- Create: `tests/unit/test_config.py`
- Create: `tests/unit/test_health.py`
- Modify: `requirements.txt`

**Interfaces:**
- Produces: `Settings`, `get_settings()`, `session_scope()`, `create_app()`
- Consumes: environment variables only; no legacy global configuration

- [ ] **Step 1: Write failing configuration tests**

```python
def test_settings_reject_missing_session_key(monkeypatch):
    monkeypatch.delenv("SESSION_ENCRYPTION_KEYS", raising=False)
    with pytest.raises(ValidationError):
        Settings(
            database_url="postgresql+asyncpg://u:p@db/app",
            redis_url="redis://redis:6379/0",
            telegram_bot_token="1:secret",
            public_base_url="https://example.test",
        )

def test_settings_accept_versioned_keys():
    settings = Settings(
        database_url="postgresql+asyncpg://u:p@db/app",
        redis_url="redis://redis:6379/0",
        telegram_bot_token="1:secret",
        public_base_url="https://example.test",
        session_encryption_keys="v1:ZmFrZS1rZXktZm9yLXRlc3Rz",
    )
    assert settings.search_interval_seconds == 1800
    assert settings.default_timezone == "Europe/Moscow"
```

- [ ] **Step 2: Run the tests and verify the import failure**

Run: `.venv/bin/python -m pytest tests/unit/test_config.py -v`

Expected: FAIL because `app.config.Settings` does not exist.

- [ ] **Step 3: Add pinned-compatible dependencies and validated settings**

Add bounded dependencies:

```text
fastapi>=0.115,<1
uvicorn[standard]>=0.30,<1
sqlalchemy[asyncio]>=2.0.36,<3
asyncpg>=0.29,<1
alembic>=1.14,<2
redis>=5.2,<6
arq>=0.26,<1
cryptography>=44,<46
pydantic-settings>=2.7,<3
httpx>=0.28,<1
jinja2>=3.1,<4
python-multipart>=0.0.20,<1
pypdf>=5,<6
```

Implement `Settings` with these required fields: `DATABASE_URL`, `REDIS_URL`,
`TG_BOT_TOKEN`, `PUBLIC_BASE_URL`, `SESSION_ENCRYPTION_KEYS`; and these defaults:
`SEARCH_INTERVAL_SECONDS=1800`, `DEFAULT_TIMEZONE=Europe/Moscow`,
`MAX_ACTIVE_PROFILES=3`, `TRIAL_CARD_LIMIT=3`, `TRIAL_RESPONSE_LIMIT=3`.

- [ ] **Step 4: Add database lifecycle and health endpoint**

```python
@asynccontextmanager
async def session_scope():
    async with async_session_factory() as session:
        async with session.begin():
            yield session

def create_app() -> FastAPI:
    app = FastAPI(title="HH Approval Service")

    @app.get("/health")
    async def health() -> dict:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        redis = Redis.from_url(get_settings().redis_url)
        await redis.ping()
        return {"ok": True, "database": "ok", "redis": "ok"}

    return app
```

- [ ] **Step 5: Run focused tests**

Run: `.venv/bin/python -m pytest tests/unit/test_config.py tests/unit/test_health.py -v`

Expected: PASS.

- [ ] **Step 6: Commit only foundation files**

```bash
git add requirements.txt app/__init__.py app/config.py app/db.py app/web/app.py tests/unit/test_config.py tests/unit/test_health.py
git commit -m "feat: add multi-user service foundation"
```

---

### Task 2: Tenant Schema, Migrations and Security Primitives

**Files:**
- Create: `app/enums.py`
- Create: `app/models.py`
- Create: `app/security.py`
- Create: `alembic.ini`
- Create: `alembic/env.py`
- Create: `alembic/versions/0001_multi_user_core.py`
- Create: `tests/unit/test_security.py`
- Create: `tests/integration/test_schema_constraints.py`

**Interfaces:**
- Produces: `encrypt_bytes(user_id, plaintext) -> str`, `decrypt_bytes(user_id, envelope) -> bytes`, `hash_token(token) -> str`
- Produces ORM entities named in design section 10
- Consumes: `Settings.session_encryption_keys`

- [ ] **Step 1: Write failing encryption and tenant-constraint tests**

```python
def test_encrypted_envelope_is_bound_to_user():
    envelope = encrypt_bytes("user-a", b"cookie-state")
    assert decrypt_bytes("user-a", envelope) == b"cookie-state"
    with pytest.raises(InvalidToken):
        decrypt_bytes("user-b", envelope)

async def test_profile_requires_owner(db_session):
    db_session.add(SearchProfile(user_id=uuid.uuid4(), name="Sales"))
    with pytest.raises(IntegrityError):
        await db_session.commit()
```

- [ ] **Step 2: Verify tests fail**

Run: `.venv/bin/python -m pytest tests/unit/test_security.py tests/integration/test_schema_constraints.py -v`

Expected: FAIL because security functions and models are absent.

- [ ] **Step 3: Implement versioned authenticated encryption**

Use AES-GCM with a 32-byte decoded key. Bind ciphertext to `user_id` as associated
data. Envelope format is `version.base64url(nonce+ciphertext)`. `hash_token()` is
`sha256(token.encode()).hexdigest()`; raw invitation/login tokens are never stored.

- [ ] **Step 4: Create the complete core schema migration**

Create UUID-primary-key tables:
`users`, `invitations`, `hh_accounts`, `resumes`, `search_profiles`,
`search_profile_versions`, `search_profile_drafts`, `vacancies`,
`submission_attempts`, `subscriptions`, `payments`, `audit_events`,
`notifications`.

Required database constraints:

```python
UniqueConstraint("telegram_id", name="uq_users_telegram_id")
UniqueConstraint("provider", "provider_charge_id", name="uq_payment_charge")
UniqueConstraint("user_id", "hh_vacancy_id", "resume_id", name="uq_user_vacancy_resume")
```

Enforce the three-profile rule transactionally in the profile repository with a
per-user PostgreSQL advisory transaction lock because it spans rows; test
concurrent activation under PostgreSQL.

- [ ] **Step 5: Run migration and constraint tests**

Run: `docker compose run --rm api alembic upgrade head`

Expected: migration `0001_multi_user_core` applies successfully.

Run: `.venv/bin/python -m pytest tests/unit/test_security.py tests/integration/test_schema_constraints.py -v`

Expected: PASS.

- [ ] **Step 6: Commit schema and security**

```bash
git add app/enums.py app/models.py app/security.py alembic.ini alembic tests/unit/test_security.py tests/integration/test_schema_constraints.py
git commit -m "feat: add tenant schema and encrypted secrets"
```

---

### Task 3: Closed Invitations, Users and Consent Onboarding

**Files:**
- Create: `app/repositories/users.py`
- Create: `app/bot/factory.py`
- Create: `app/bot/middleware.py`
- Create: `app/bot/onboarding.py`
- Create: `app/bot/keyboards.py`
- Create: `tests/unit/test_invitations.py`
- Create: `tests/unit/test_onboarding.py`

**Interfaces:**
- Produces: `create_invitation(admin_user_id, expires_at) -> str`
- Produces: `redeem_invitation(raw_token, telegram_id) -> User`
- Produces: `TenantContextMiddleware`
- Consumes: `hash_token`, `User`, `Invitation`, `AuditEvent`

- [ ] **Step 1: Write failing invitation tests**

```python
async def test_invitation_is_single_use(user_repo):
    token = await user_repo.create_invitation(admin_user_id, expires_at)
    first = await user_repo.redeem_invitation(token, telegram_id=100)
    assert first.telegram_id == 100
    with pytest.raises(InvitationUnavailable):
        await user_repo.redeem_invitation(token, telegram_id=200)

async def test_uninvited_start_does_not_create_user(bot_harness):
    reply = await bot_harness.message(telegram_id=404, text="/start")
    assert "приглашение" in reply.text.lower()
    assert await bot_harness.user_count() == 0
```

- [ ] **Step 2: Verify failure**

Run: `.venv/bin/python -m pytest tests/unit/test_invitations.py tests/unit/test_onboarding.py -v`

Expected: FAIL because invitation repository and handlers are absent.

- [ ] **Step 3: Implement atomic invitation redemption**

Lock the invitation row with `SELECT ... FOR UPDATE`; require unused, unexpired
token; create or authorize exactly one Telegram user; set `redeemed_at` and
`redeemed_by_user_id` in the same transaction; append an audit event.

- [ ] **Step 4: Implement resumable onboarding**

States are `INVITED`, `TERMS_PENDING`, `HH_PENDING`, `RESUME_PENDING`,
`PROFILE_PENDING`, `READY`. Store accepted offer/privacy/consent version and UTC
timestamp. `/start` resumes the first incomplete state. Middleware rejects tenant
commands for suspended, deleted or unauthorized Telegram IDs.

- [ ] **Step 5: Run tests**

Run: `.venv/bin/python -m pytest tests/unit/test_invitations.py tests/unit/test_onboarding.py -v`

Expected: PASS, including concurrent redemption and consent-version tests.

- [ ] **Step 6: Commit onboarding**

```bash
git add app/repositories/users.py app/bot/factory.py app/bot/middleware.py app/bot/onboarding.py app/bot/keyboards.py tests/unit/test_invitations.py tests/unit/test_onboarding.py
git commit -m "feat: add invitation-only Telegram onboarding"
```

---

### Task 4: Versioned Search Profiles and Chat Editing

**Files:**
- Create: `app/repositories/profiles.py`
- Create: `app/services/profile_editor.py`
- Create: `app/bot/settings_handlers.py`
- Create: `tests/unit/test_profile_repository.py`
- Create: `tests/unit/test_profile_editor.py`
- Create: `tests/unit/test_settings_handlers.py`

**Interfaces:**
- Produces: `list_profiles(user_id)`, `begin_edit(user_id, profile_id, field)`, `confirm_draft(user_id, profile_id) -> SearchProfileVersion`
- Produces: `validate_salary`, `resolve_hh_area`, `normalize_queries`
- Consumes: tenant middleware and resume ownership

- [ ] **Step 1: Write failing version/draft tests**

```python
async def test_draft_does_not_change_active_version(profile_repo):
    profile = await profile_repo.create(user_id, "Sales", base_values)
    await profile_repo.save_draft(user_id, profile.id, {"minimum_salary_rub": 350000})
    assert (await profile_repo.current_version(user_id, profile.id)).minimum_salary_rub == 290000
    new_version = await profile_repo.confirm_draft(user_id, profile.id)
    assert new_version.version == 2
    assert new_version.minimum_salary_rub == 350000

async def test_fourth_active_profile_is_rejected(profile_repo):
    for index in range(3):
        await profile_repo.create(user_id, "p%d" % index, base_values)
    with pytest.raises(ProfileLimitReached):
        await profile_repo.create(user_id, "fourth", base_values)
```

- [ ] **Step 2: Verify failure**

Run: `.venv/bin/python -m pytest tests/unit/test_profile_repository.py tests/unit/test_profile_editor.py -v`

Expected: FAIL.

- [ ] **Step 3: Implement immutable profile versions and draft expiry**

`confirm_draft()` locks the profile, validates ownership, writes the next integer
version, updates `current_version_id`, clears the draft and schedules the next
search. Drafts expire after seven days of inactivity. Deletion sets `archived_at`
and preserves version rows referenced by vacancies.

- [ ] **Step 4: Implement field-by-field Telegram handlers**

Persistent menu contains `📊 Статус`, `⚙️ Настройки поиска`, `💳 Подписка`,
`❓ Помощь`. Settings callbacks include `profile:{id}`, `edit:{id}:{field}`,
`save:{id}:{draft_version}`, `cancel:{id}:{draft_version}`. Reject stale draft
versions and redisplay current state without writing.

- [ ] **Step 5: Run settings tests**

Run: `.venv/bin/python -m pytest tests/unit/test_profile_repository.py tests/unit/test_profile_editor.py tests/unit/test_settings_handlers.py -v`

Expected: PASS for salary, HH area, query deduplication, resume ownership, pause,
resume, copy, archive, cancel, stale callbacks and restart recovery.

- [ ] **Step 6: Commit settings**

```bash
git add app/repositories/profiles.py app/services/profile_editor.py app/bot/settings_handlers.py tests/unit/test_profile_repository.py tests/unit/test_profile_editor.py tests/unit/test_settings_handlers.py
git commit -m "feat: add versioned search settings menu"
```

---

### Task 5: Durable Status Metrics and Health Menu

**Files:**
- Create: `app/services/status.py`
- Create: `app/bot/status_handlers.py`
- Create: `tests/unit/test_status_metrics.py`
- Create: `tests/unit/test_status_handlers.py`

**Interfaces:**
- Produces: `build_user_status(user_id, now_utc) -> UserStatus`
- Produces: `derive_search_condition(entitlement, hh_state, profiles, worker_health) -> SearchCondition`
- Consumes: vacancy events, notifications, profiles, subscriptions, HH account and Redis worker heartbeat

- [ ] **Step 1: Write failing metric tests**

```python
async def test_status_separates_delivery_approval_and_submission(status_service):
    await seed_events(found=4, delivered=3, approved=2, submitted=1, skipped=1, failed=1)
    status = await status_service.build_user_status(user_id, utc_now)
    assert status.all_time.found == 4
    assert status.all_time.delivered == 3
    assert status.all_time.approved == 2
    assert status.all_time.submitted == 1

async def test_today_uses_user_timezone(status_service):
    await seed_found(datetime(2026, 7, 22, 21, 30, tzinfo=timezone.utc))
    status = await status_service.build_user_status(
        user_id, datetime(2026, 7, 23, 9, tzinfo=timezone.utc)
    )
    assert status.today.found == 1  # 00:30 in Europe/Moscow
```

- [ ] **Step 2: Verify failure**

Run: `.venv/bin/python -m pytest tests/unit/test_status_metrics.py -v`

Expected: FAIL.

- [ ] **Step 3: Implement durable aggregates and condition precedence**

Query UTC ranges derived with `zoneinfo.ZoneInfo(user.timezone)`. Count distinct
durable event identities, never retry attempts. Precedence is:

```python
if entitlement.blocked or no_active_profiles or hh_state == "disconnected" or workers_down:
    return SearchCondition.STOPPED
if hh_state in {"reauth_required", "captcha"} or degraded_dependency or profile_errors:
    return SearchCondition.ATTENTION
return SearchCondition.RUNNING
```

- [ ] **Step 4: Render the confirmed Russian status card**

Render condition, HH connection, active profile count, last/next search,
subscription/trial and the six `Сегодня / за всё время` counters. Escape all
database text and authorize by middleware user context.

- [ ] **Step 5: Run status tests**

Run: `.venv/bin/python -m pytest tests/unit/test_status_metrics.py tests/unit/test_status_handlers.py -v`

Expected: PASS for UTC boundaries, timezone change, restart durability, tenant
isolation and green/yellow/red combinations.

- [ ] **Step 6: Commit status menu**

```bash
git add app/services/status.py app/bot/status_handlers.py tests/unit/test_status_metrics.py tests/unit/test_status_handlers.py
git commit -m "feat: add per-user search status metrics"
```

---

### Task 6: One-time HH.ru Authorization and Encrypted Sessions

**Files:**
- Create: `app/services/hh_sessions.py`
- Create: `app/web/auth_routes.py`
- Create: `tests/unit/test_hh_session_tokens.py`
- Create: `tests/integration/test_hh_authorization.py`

**Interfaces:**
- Produces: `issue_login_link(user_id) -> str`, `consume_login_token(raw_token) -> user_id`
- Produces: `save_verified_storage_state(user_id, state_json)`, `load_storage_state(user_id) -> dict`
- Consumes: encryption primitives, HH account repository, public base URL

- [ ] **Step 1: Write failing token and isolation tests**

```python
async def test_login_token_is_single_use_and_expires(hh_sessions):
    link, raw = await hh_sessions.issue_login_link(user_id)
    assert await hh_sessions.consume_login_token(raw) == user_id
    with pytest.raises(LoginTokenUnavailable):
        await hh_sessions.consume_login_token(raw)

async def test_storage_state_is_not_saved_without_authenticated_marker(hh_sessions):
    with pytest.raises(HHAuthenticationIncomplete):
        await hh_sessions.complete_login(user_id, page_without_profile, raw_state)
```

- [ ] **Step 2: Verify failure**

Run: `.venv/bin/python -m pytest tests/unit/test_hh_session_tokens.py tests/integration/test_hh_authorization.py -v`

Expected: FAIL.

- [ ] **Step 3: Implement 15-minute hashed tokens**

Generate 32 random bytes with `secrets.token_urlsafe(32)`, store only SHA-256,
bind to `user_id`, consume under row lock, reject reused/expired tokens and record
audit events.

- [ ] **Step 4: Implement isolated interactive Playwright login**

Create a fresh browser context without any other user's state. Navigate to HH.ru,
allow the user to interact through the protected session page, detect a verified
authenticated marker, save `storage_state()` encrypted with user-bound associated
data, and close the context. Never proxy or log credential field values.

- [ ] **Step 5: Implement reconnect and CAPTCHA states**

Invalid saved sessions become `reauth_required`; explicit CAPTCHA becomes
`captcha`; only that user's jobs pause. Generate a new link from Telegram.
Disconnect destroys encrypted state and pauses owned profiles.

- [ ] **Step 6: Run HH session tests**

Run: `.venv/bin/python -m pytest tests/unit/test_hh_session_tokens.py tests/integration/test_hh_authorization.py -v`

Expected: PASS for isolation, authenticated marker, expiry, reuse, reconnect,
CAPTCHA and redacted logs.

- [ ] **Step 7: Commit HH authorization**

```bash
git add app/services/hh_sessions.py app/web/auth_routes.py tests/unit/test_hh_session_tokens.py tests/integration/test_hh_authorization.py
git commit -m "feat: add isolated HH account authorization"
```

---

### Task 7: Resume Selection, PDF Summary and Evidence-only AI

**Files:**
- Create: `app/services/resumes.py`
- Create: `app/workers/ai_jobs.py`
- Create: `tests/unit/test_resumes.py`
- Create: `tests/unit/test_ai_jobs.py`
- Modify: `ai_analyzer.py`

**Interfaces:**
- Produces: `list_hh_resumes(user_id)`, `parse_pdf(file_bytes) -> str`, `propose_summary(user_id, resume_id) -> CandidateSummary`
- Produces: `generate_letter(summary, vacancy) -> str`
- Consumes: encrypted artifact storage, Ollama adapter, selected user-owned resume

- [ ] **Step 1: Write failing ownership and evidence tests**

```python
async def test_user_cannot_select_another_users_resume(resume_service):
    with pytest.raises(ResumeNotOwned):
        await resume_service.select_resume(user_a, resume_of_user_b)

async def test_letter_rejects_fact_not_in_confirmed_summary(ai_service):
    with pytest.raises(UngroundedLetter):
        await ai_service.generate_letter(summary_without_metric, vacancy, model_claiming_40_percent)
```

- [ ] **Step 2: Verify failure**

Run: `.venv/bin/python -m pytest tests/unit/test_resumes.py tests/unit/test_ai_jobs.py -v`

Expected: FAIL.

- [ ] **Step 3: Implement HH resume list and bounded PDF parsing**

Permit PDF only, maximum 10 MiB and 30 pages. Extract text with `pypdf`, normalize
control characters, encrypt retained artifacts, and store a content digest.
Never make PDF upload mandatory when HH resume extraction is sufficient.

- [ ] **Step 4: Implement confirmed structured summary**

Summary schema contains `roles`, `employers`, `skills`, `achievements`,
`languages`, `preferences`, and evidence fragments. Store model proposal separately;
only a user-confirmed version can drive matching or letters.

- [ ] **Step 5: Harden AI adapter**

Return structured JSON for relevance and letter evidence IDs. Validate every
claim against confirmed evidence before rendering the Russian letter. Model
timeouts, invalid JSON or ungrounded claims mark the job failed; no fallback
letter is generated.

- [ ] **Step 6: Run AI/resume tests and commit**

Run: `.venv/bin/python -m pytest tests/unit/test_resumes.py tests/unit/test_ai_jobs.py tests/test_ai_analyzer.py -v`

Expected: PASS.

```bash
git add app/services/resumes.py app/workers/ai_jobs.py tests/unit/test_resumes.py tests/unit/test_ai_jobs.py ai_analyzer.py
git commit -m "feat: add tenant resumes and evidenced letters"
```

---

### Task 8: Multi-user Scheduler and Isolated Vacancy Discovery

**Files:**
- Create: `app/services/search.py`
- Create: `app/workers/settings.py`
- Create: `app/workers/scheduler.py`
- Create: `app/workers/search_jobs.py`
- Create: `app/repositories/vacancies.py`
- Create: `tests/unit/test_scheduler.py`
- Create: `tests/integration/test_search_isolation.py`
- Modify: `hh_client.py`
- Modify: `vacancy_rules.py`

**Interfaces:**
- Produces: `enqueue_due_profiles(now_utc)`, `run_profile_search(user_id, profile_version_id)`
- Produces: tenant-aware vacancy repository and durable event recording
- Consumes: encrypted HH state, immutable profile version, legacy HH parsing adapter

- [ ] **Step 1: Write failing scheduling and isolation tests**

```python
async def test_scheduler_enqueues_each_due_profile_once(redis, repository):
    await seed_due_profile(user_id, profile_version_id)
    await asyncio.gather(enqueue_due_profiles(now), enqueue_due_profiles(now))
    assert await queued_job_count(profile_version_id) == 1

async def test_search_context_never_reuses_another_users_state(search_worker):
    await search_worker.run_profile_search(user_a, version_a)
    await search_worker.run_profile_search(user_b, version_b)
    assert browser_context_states == [encrypted_state_a, encrypted_state_b]
```

- [ ] **Step 2: Verify failure**

Run: `.venv/bin/python -m pytest tests/unit/test_scheduler.py tests/integration/test_search_isolation.py -v`

Expected: FAIL.

- [ ] **Step 3: Implement due scheduling with jitter and leases**

Use a Redis uniqueness key `search:{profile_version_id}:{scheduled_slot}` with TTL
greater than the job timeout. Calculate next run as 1800 seconds plus deterministic
per-profile jitter in `[-180, 180]`. Lease abandoned jobs back to the queue; cap
concurrent browser contexts through ARQ worker settings.

- [ ] **Step 4: Adapt HH client to accept explicit context**

Remove module-level `STATE_FILE` use from the worker path. `HHClient` receives a
Playwright context and immutable search values. Discovery returns extracted
records and never calls the submission method.

- [ ] **Step 5: Add tenant deduplication and event recording**

Upsert on `(user_id, hh_vacancy_id, resume_id)`. Store `profile_version_id`.
Record distinct found, filtered, delivered and failure events. Repeated searches
do not create duplicate cards or consume trial quota.

- [ ] **Step 6: Run search suites and commit**

Run: `.venv/bin/python -m pytest tests/unit/test_scheduler.py tests/integration/test_search_isolation.py tests/test_hh_client.py tests/test_vacancy_rules.py -v`

Expected: PASS and discovery-only tests prove no submit call.

```bash
git add app/services/search.py app/workers/settings.py app/workers/scheduler.py app/workers/search_jobs.py app/repositories/vacancies.py tests/unit/test_scheduler.py tests/integration/test_search_isolation.py hh_client.py vacancy_rules.py
git commit -m "feat: add isolated multi-user vacancy search"
```

---

### Task 9: Vacancy Cards, Trial Accounting and Approval-only Submission

**Files:**
- Create: `app/services/entitlements.py`
- Create: `app/services/notifications.py`
- Create: `app/services/submissions.py`
- Create: `app/bot/vacancy_handlers.py`
- Create: `app/workers/submission_jobs.py`
- Create: `tests/unit/test_trial_entitlements.py`
- Create: `tests/unit/test_vacancy_callbacks.py`
- Create: `tests/integration/test_submission_gate.py`

**Interfaces:**
- Produces: `can_deliver_card(user_id)`, `record_card_delivery(vacancy_id, telegram_message_id)`
- Produces: `approve_vacancy(user_id, vacancy_id)`, `claim_approved_submission(vacancy_id)`
- Consumes: confirmed summary/letter, user ownership, paid or trial entitlement

- [ ] **Step 1: Write failing trial and approval tests**

```python
async def test_failed_delivery_does_not_consume_trial(entitlements):
    await entitlements.reserve_trial_card(user_id, vacancy_id)
    await entitlements.release_failed_delivery(user_id, vacancy_id)
    assert await entitlements.remaining_trial_cards(user_id) == 3

async def test_other_user_cannot_approve_vacancy(submission_service):
    with pytest.raises(VacancyNotOwned):
        await submission_service.approve_vacancy(user_b, vacancy_of_user_a)

async def test_discovery_never_submits(hh_adapter):
    await run_profile_search(user_id, profile_version_id)
    hh_adapter.submit.assert_not_called()
```

- [ ] **Step 2: Verify failure**

Run: `.venv/bin/python -m pytest tests/unit/test_trial_entitlements.py tests/unit/test_vacancy_callbacks.py tests/integration/test_submission_gate.py -v`

Expected: FAIL.

- [ ] **Step 3: Implement atomic three-card trial**

Reserve under user row lock, deliver card, then atomically mark delivered and
increment the trial card count. Release reservation on Telegram failure. Trial
identity is unique by Telegram user and hashed HH identity; reconnecting the same
HH account does not create another trial.

- [ ] **Step 4: Implement owner-bound callbacks and submission claims**

Callback payload includes opaque vacancy UUID, not HH credentials. Verify sender,
tenant ownership, current `pending` state and entitlement. `approved ->
submitting` is one atomic update. A second callback or worker observes the current
state and performs no HH action.

- [ ] **Step 5: Require HH success evidence**

Submission worker loads the user's encrypted state, selected resume and stored
letter; rechecks vacancy availability; submits once; records sanitized evidence.
Only evidence matcher success writes `submitted`. Failure writes one terminal
user-visible error event and a retry classification.

- [ ] **Step 6: Run workflow tests and commit**

Run: `.venv/bin/python -m pytest tests/unit/test_trial_entitlements.py tests/unit/test_vacancy_callbacks.py tests/integration/test_submission_gate.py tests/test_tg_bot.py -v`

Expected: PASS for three-card concurrency, rejected/repeated/unauthorized callbacks,
restart recovery, notification retry and one confirmed submission.

```bash
git add app/services/entitlements.py app/services/notifications.py app/services/submissions.py app/bot/vacancy_handlers.py app/workers/submission_jobs.py tests/unit/test_trial_entitlements.py tests/unit/test_vacancy_callbacks.py tests/integration/test_submission_gate.py
git commit -m "feat: add trial and approval-only submissions"
```

---

### Task 10: Unified Subscription Domain and Telegram Stars

**Files:**
- Create: `app/repositories/billing.py`
- Create: `app/bot/billing_handlers.py`
- Create: `tests/unit/test_subscription_domain.py`
- Create: `tests/unit/test_stars_payments.py`

**Interfaces:**
- Produces: `quote_renewal(user_id, provider) -> RenewalQuote`
- Produces: `apply_payment(payment_event) -> Subscription`
- Produces: `apply_refund(provider, charge_id) -> Subscription`
- Consumes: first-100 promotion count and existing entitlement end

- [ ] **Step 1: Write failing entitlement tests**

```python
async def test_payment_extends_current_period(billing):
    await seed_subscription(user_id, ends_at=datetime(2026, 8, 1, tzinfo=timezone.utc))
    quote = await billing.quote_renewal(user_id, Provider.STARS)
    assert quote.starts_at == datetime(2026, 8, 1, tzinfo=timezone.utc)
    assert quote.ends_at == datetime(2026, 8, 31, tzinfo=timezone.utc)

async def test_duplicate_successful_payment_is_idempotent(billing):
    await asyncio.gather(apply(stars_event), apply(stars_event))
    assert await payment_count(stars_event.charge_id) == 1
    assert await subscription_days(user_id) == 30
```

- [ ] **Step 2: Verify failure**

Run: `.venv/bin/python -m pytest tests/unit/test_subscription_domain.py tests/unit/test_stars_payments.py -v`

Expected: FAIL.

- [ ] **Step 3: Implement quotes, promotion and overlap prevention**

Lock subscription and payment rows. Quote exactly 30 calendar days from
`max(now, current_ends_at)`. Record provider, currency, gross amount and quoted
dates. Allocate one of the first 100 launch slots only on the first successful
paid event. Preserve launch price only when renewal succeeds before expiry.

- [ ] **Step 4: Implement Stars invoice validation**

Use `XTR`, omit provider token, create a random single-use invoice payload and
store its hash. Validate `pre_checkout_query` within 10 seconds. Activate only on
`successful_payment` with matching payload, amount, currency, Telegram user and
unused charge ID. Implement `/paysupport` and `refundStarPayment`.

- [ ] **Step 5: Implement reminders**

Scheduler creates durable notifications at 3 days, 1 day and expiry. Uniqueness
key `(subscription_id, reminder_kind, ends_at)` prevents duplicates after restart.

- [ ] **Step 6: Run payment tests and commit**

Run: `.venv/bin/python -m pytest tests/unit/test_subscription_domain.py tests/unit/test_stars_payments.py -v`

Expected: PASS for renewal, first-100 boundary, lapse pricing, duplicates, refund,
reminders and concurrent providers.

```bash
git add app/repositories/billing.py app/bot/billing_handlers.py tests/unit/test_subscription_domain.py tests/unit/test_stars_payments.py
git commit -m "feat: add subscriptions and Telegram Stars"
```

---

### Task 11: Standalone Robokassa Account and Billing

**Files:**
- Create: `app/web/billing_routes.py`
- Create: `app/web/templates/account.html`
- Create: `app/web/templates/payment_result.html`
- Create: `app/services/robokassa.py`
- Create: `tests/unit/test_robokassa_signatures.py`
- Create: `tests/integration/test_robokassa_flow.py`

**Interfaces:**
- Produces: `create_robokassa_order(user_id) -> CheckoutOrder`
- Produces: `verify_result_notification(form) -> VerifiedRobokassaPayment`
- Consumes: unified billing repository and authenticated standalone account session

- [ ] **Step 1: Write failing signature and activation tests**

```python
def test_result_signature_rejects_changed_amount(robokassa):
    signed = fixture_result(out_sum="290.00", inv_id="42")
    signed["OutSum"] = "291.00"
    with pytest.raises(InvalidRobokassaSignature):
        robokassa.verify_result_notification(signed)

async def test_success_redirect_does_not_activate_subscription(client):
    response = await client.get("/billing/robokassa/success?InvId=42&OutSum=290.00")
    assert response.status_code == 200
    assert await payment_status(42) == "pending"
```

- [ ] **Step 2: Verify failure**

Run: `.venv/bin/python -m pytest tests/unit/test_robokassa_signatures.py tests/integration/test_robokassa_flow.py -v`

Expected: FAIL.

- [ ] **Step 3: Implement independent account authentication and order page**

Issue a short-lived, single-use account token from `/subscription`; exchange it
for an HTTPS-only, Secure, SameSite=Lax session cookie. The normal browser page
shows current entitlement, Stars reference and Robokassa RUB checkout. It is not
a Telegram Mini App and contains the configured offer/refund/privacy links.

- [ ] **Step 4: Implement Robokassa checkout and ResultURL**

Create integer `InvId`, exact `OutSum="290.00"`, `Description`, and tenant-safe
`Shp_order` identifier. Use the merchant-configured SHA-256 algorithm and Password
#1 for checkout, Password #2 for ResultURL; sort custom `Shp_` parameters
lexicographically exactly as required by Robokassa. Test mode uses separate test
passwords and `IsTest=1`.

ResultURL must:

```python
verified = robokassa.verify_result_notification(await request.form())
payment = await billing.apply_payment(verified)
return PlainTextResponse("OK%d" % verified.inv_id)
```

Compare `Decimal` amount, expected order, RUB currency, user and unpaid state
before activation. SuccessURL and FailURL display status only.

- [ ] **Step 5: Add service receipt metadata**

Send an invoice item named `Доступ к сервису поиска вакансий на 30 дней`,
quantity `1`, payment object `service`, payment method configured for the
operator's Robokassa/self-employed setup. Persist returned receipt reference.
Block production configuration until the operator's actual receipt workflow and
legal documents are supplied and reviewed.

- [ ] **Step 6: Run Robokassa tests and commit**

Run: `.venv/bin/python -m pytest tests/unit/test_robokassa_signatures.py tests/integration/test_robokassa_flow.py -v`

Expected: PASS for signature tampering, duplicate ResultURL, wrong amount/order,
test passwords, redirect non-activation, refund and cross-provider overlap.

```bash
git add app/web/billing_routes.py app/web/templates/account.html app/web/templates/payment_result.html app/services/robokassa.py tests/unit/test_robokassa_signatures.py tests/integration/test_robokassa_flow.py
git commit -m "feat: add standalone Robokassa subscriptions"
```

---

### Task 12: Administrator Controls, Support and Data Deletion

**Files:**
- Create: `app/bot/admin_handlers.py`
- Create: `app/services/account_deletion.py`
- Create: `tests/unit/test_admin_handlers.py`
- Create: `tests/integration/test_account_deletion.py`

**Interfaces:**
- Produces: invitation creation, suspension, safe retry and health handlers
- Produces: `request_deletion(user_id)`, `confirm_deletion(user_id, token)`
- Consumes: configured admin Telegram IDs, audit repository, retention policy

- [ ] **Step 1: Write failing authorization and deletion tests**

```python
async def test_non_admin_cannot_create_invite(bot_harness):
    reply = await bot_harness.message(normal_user_id, "/admin_invite")
    assert "недоступна" in reply.text.lower()

async def test_confirmed_deletion_removes_sensitive_artifacts(deletion_service):
    token = await deletion_service.request_deletion(user_id)
    await deletion_service.confirm_deletion(user_id, token)
    assert await encrypted_hh_state(user_id) is None
    assert await resume_artifact(user_id) is None
```

- [ ] **Step 2: Verify failure**

Run: `.venv/bin/python -m pytest tests/unit/test_admin_handlers.py tests/integration/test_account_deletion.py -v`

Expected: FAIL.

- [ ] **Step 3: Implement admin allowlist and safe operations**

Compare numeric Telegram ID against configured administrator IDs. Admin views show
only user ID, Telegram ID, service state, entitlement state, HH health and error
codes. They never reveal cookies, resume text or letters. Retrying a job requires
an idempotency key and an eligible failed state.

- [ ] **Step 4: Implement two-step `/delete_me`**

Generate a 15-minute confirmation token. On confirmation, pause profiles, revoke
account links, delete encrypted HH/PDF artifacts, anonymize user content, and
retain only legally required payment/audit fields for the configured retention
period. Record completion without sensitive payload.

- [ ] **Step 5: Run tests and commit**

Run: `.venv/bin/python -m pytest tests/unit/test_admin_handlers.py tests/integration/test_account_deletion.py -v`

Expected: PASS.

```bash
git add app/bot/admin_handlers.py app/services/account_deletion.py tests/unit/test_admin_handlers.py tests/integration/test_account_deletion.py
git commit -m "feat: add admin controls and account deletion"
```

---

### Task 13: Docker Compose, Monitoring, Backups and VPS Release Gate

**Files:**
- Create: `Dockerfile`
- Create: `docker-compose.yml`
- Create: `ops/nginx.conf`
- Create: `ops/backup.sh`
- Create: `ops/restore-check.sh`
- Create: `.env.example`
- Create: `tests/integration/test_observability.py`
- Modify: `.gitignore`

**Interfaces:**
- Produces: `api`, `bot`, `scheduler`, `search-worker`, `submission-worker`, `ai-worker`, `postgres`, `redis`, `ollama`, `nginx`
- Consumes: production secrets and mounted encrypted artifact/backup volumes

- [ ] **Step 1: Write failing observability checks**

```python
async def test_health_reports_worker_heartbeat(client, redis):
    await redis.set("heartbeat:search-worker", "ok", ex=30)
    health = (await client.get("/health")).json()
    assert health["workers"]["search-worker"] == "ok"

def test_secret_files_are_ignored(repo_root):
    ignored = git_check_ignore(".env", "state.json", "backups/test.dump")
    assert all(ignored)
```

- [ ] **Step 2: Verify failure**

Run: `.venv/bin/python -m pytest tests/integration/test_observability.py -v`

Expected: FAIL.

- [ ] **Step 3: Add non-root containers and health checks**

Build Python/Playwright image as non-root user. Compose health checks cover
PostgreSQL, Redis, API and worker heartbeats. Apply CPU/memory limits and cap
Playwright worker concurrency. Nginx exposes only HTTPS, `/health`,
`/hh/connect/*`, `/account/*` and Robokassa callback routes.

- [ ] **Step 4: Add backup and restore verification**

`backup.sh` uses `pg_dump --format=custom`, encrypts with an age recipient supplied
through a secret file, writes to a dated backup volume and deletes only backups
older than configured retention after a successful new backup. `restore-check.sh`
restores the latest backup into an isolated database and runs invariant queries
without touching production.

- [ ] **Step 5: Add production gates and redaction tests**

Startup refuses production mode when using test payment credentials, missing legal
document URLs, missing encryption key rotation, HTTP public URL, disabled backups
or placeholder operator values. Structured logging redacts fields matching token,
cookie, authorization, resume, letter and storage-state keys.

- [ ] **Step 6: Verify compose and commit**

Run: `docker compose config --quiet`

Expected: exit 0.

Run: `docker compose up -d postgres redis && docker compose run --rm api alembic upgrade head`

Expected: services healthy and migration succeeds.

Run: `.venv/bin/python -m pytest tests/integration/test_observability.py -v`

Expected: PASS.

```bash
git add Dockerfile docker-compose.yml ops .env.example .gitignore tests/integration/test_observability.py
git commit -m "ops: add secure VPS service stack"
```

---

### Task 14: Legacy Migration, Full Verification and Pilot Runbook

**Files:**
- Create: `app/migrate_legacy.py`
- Create: `tests/integration/test_legacy_migration.py`
- Create: `docs/pilot-runbook.md`
- Modify: `README.md`
- Modify: `main.py`
- Modify: `tg_bot.py`
- Modify: `database.py`

**Interfaces:**
- Produces: idempotent migration of the current owner, resume settings and vacancy history
- Produces: production entrypoints for API, bot and workers
- Consumes: all prior task interfaces

- [ ] **Step 1: Write failing legacy migration test**

```python
async def test_legacy_migration_is_idempotent(legacy_sqlite, postgres):
    await migrate_legacy(legacy_sqlite, postgres, owner_telegram_id=127956843)
    await migrate_legacy(legacy_sqlite, postgres, owner_telegram_id=127956843)
    assert await postgres.scalar(select(func.count(User.id))) == 1
    assert await unique_vacancy_count(postgres) == legacy_unique_vacancy_count
```

- [ ] **Step 2: Verify failure**

Run: `.venv/bin/python -m pytest tests/integration/test_legacy_migration.py -v`

Expected: FAIL.

- [ ] **Step 3: Implement dry-run and idempotent migration**

Require explicit owner Telegram ID. Import the existing owner as an authorized
launch user, convert static search configuration into immutable profile version 1,
and import vacancy states without ever re-queueing `submitted` or `rejected`
records. `--dry-run` prints counts and invariants without writes. Back up SQLite
and PostgreSQL before live migration.

- [ ] **Step 4: Switch entrypoints without deleting rollback path**

`main.py` prints a migration notice and invokes the new bot entrypoint only when
`APP_MODE=multi_user`; legacy mode remains runnable during the pilot. Do not delete
legacy modules until two successful pilot weeks and a separately approved cleanup.

- [ ] **Step 5: Write the pilot runbook**

Include exact procedures for:

1. backup and restore check;
2. test invitation and consent;
3. isolated HH login for two accounts;
4. three-card trial boundary;
5. settings edit while search runs;
6. status today/all-time verification;
7. Stars test payment, real payment and refund;
8. Robokassa test payment, real payment and refund;
9. forced worker crash and queue recovery;
10. expired HH session and CAPTCHA notification;
11. account deletion;
12. rollback to the backed-up release.

- [ ] **Step 6: Run the complete verification gate**

Run:

```bash
.venv/bin/python -m pytest -v
.venv/bin/python -m compileall -q app ai_analyzer.py hh_client.py vacancy_rules.py
docker compose config --quiet
docker compose run --rm api alembic upgrade head
docker compose run --rm api alembic downgrade -1
docker compose run --rm api alembic upgrade head
```

Expected: all tests PASS, compile exits 0, Compose validates, and migration
upgrade/downgrade/upgrade succeeds.

- [ ] **Step 7: Perform controlled pilot acceptance**

Run the documented pilot with 5-10 invited users. Do not expand invitations until:
tenant-isolation tests pass, every response is approval-gated, backups restore,
payment/refund evidence exists for both providers, logs are redacted, and the
operator has configured reviewed offer/privacy/consent/receipt procedures.

- [ ] **Step 8: Commit migration and runbook**

```bash
git add app/migrate_legacy.py tests/integration/test_legacy_migration.py docs/pilot-runbook.md README.md main.py tg_bot.py database.py
git commit -m "feat: complete multi-user service migration"
```

---

## Plan Review Gates

After every task:

1. run the focused tests listed in that task;
2. inspect `git diff --check` and `git status --short`;
3. request a requirements review for the task deliverable;
4. request a code-quality review only after the requirements review passes;
5. commit only files listed by the task;
6. preserve unrelated local changes.

After Tasks 5, 9, 11 and 14, run the entire suite because those tasks cross
multiple state machines.

## Recommended Execution Order

Tasks 1-5 produce a usable closed multi-user Telegram shell with the confirmed
Status and Search Settings menus. Tasks 6-9 add isolated HH.ru operation and the
approval-only trial. Tasks 10-11 add the two payment channels. Tasks 12-14 add
administration, safe VPS operation, migration and the controlled pilot.

Do not deploy a paid production service before Task 14 acceptance gates pass.
