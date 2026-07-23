# Multi-user paid HH.ru Telegram service

## 1. Goal and product boundary

Turn the existing single-user local agent into a closed, multi-user Telegram
service running continuously on a VPS. Each authorized user connects their own
HH.ru account, configures up to three searches, receives only their own vacancy
cards, and decides separately whether each response should be submitted.

The service remains approval-only. Discovery and letter generation must never
submit an HH.ru response. Submission is permitted only after the owner of that
vacancy presses `✅ Отправить отклик`.

The initial launch is a controlled pilot for 5-10 people, followed by a gradual
rollout to the first 100 invited users. The service must disclose that automated
use may be restricted by HH.ru rules and that users are responsible for reviewing
each vacancy and letter before approval.

## 2. Access model

The bot is closed. An administrator creates a single-use invitation code or link.
The first eligible Telegram account that redeems it becomes an authorized user;
the code is then invalidated. A user is identified by immutable internal `user_id`
and their Telegram account ID. Telegram usernames are display-only identifiers.

The administrator can:

- create and revoke invitations;
- suspend or restore a user;
- inspect service, subscription, HH-session, and worker status;
- pause a user's searches;
- view operational errors without seeing passwords, SMS codes, cookies, or full
  resume contents.

Every user-owned database record includes `user_id`. Repository and service-layer
queries must require that tenant key. Telegram callbacks additionally verify that
the callback sender owns the referenced vacancy.

## 3. User onboarding

The Telegram onboarding is a resumable state machine:

1. `/start` explains the service, approval-only behavior, trial, subscription,
   data processing, and HH.ru automation risk.
2. The user redeems an invitation and accepts the terms and privacy consent.
3. The bot activates a one-time trial allowance of three delivered vacancy cards
   and up to three explicitly approved real responses.
4. The user presses `Подключить HH.ru` and receives a short-lived, single-use HTTPS
   authorization link.
5. In an isolated browser session, the user enters their HH.ru credentials and
   verification code directly into HH.ru. The service never asks for or stores
   the password or verification code.
6. After verified authentication, the service encrypts and stores that user's
   browser session and closes the temporary interactive browser.
7. The bot lists resumes available in the user's HH.ru account. The user selects
   one and may additionally upload a PDF.
8. The service derives a structured candidate summary, shows it to the user, and
   requires confirmation before letter generation is enabled.
9. The user creates and confirms between one and three search profiles.
10. Search starts and the bot shows `/status`, `/settings`, and subscription
    controls.

HH authorization requires an external browser. Users who choose Robokassa also
open the standalone account and checkout pages in a normal browser; Stars buyers
remain inside Telegram. All other setup and daily operation happen in Telegram.

## 4. Search profiles

Each user can have at most three active profiles. The Telegram wizard collects:

- target job titles and search phrases;
- HH.ru region;
- minimum monthly income in RUB;
- whether vacancies without stated income should be included;
- acceptable work formats;
- selected resume;
- optional role, industry, schedule, and cover-letter preferences.

The bot displays a normalized summary before activation. Settings can be paused,
edited, duplicated, or deleted without affecting other profiles. A profile version
is stored with each evaluated vacancy so later setting changes do not rewrite the
historical decision basis.

## 5. Vacancy and response workflow

Active profiles are scheduled approximately every 30 minutes with randomized
jitter so users do not query HH.ru simultaneously. Per-account concurrency and
request rate are bounded. Search failures are retried with backoff.

For each result the service:

1. deduplicates it by user, HH vacancy ID, and selected resume;
2. applies the user's deterministic filters;
3. evaluates relevance against the confirmed candidate summary;
4. generates an evidence-grounded cover letter;
5. stores the complete pending record;
6. sends a Telegram card containing title, employer, salary, location/work format,
   relevance explanation, direct link, and cover letter.

The card offers `✅ Отправить отклик` and `❌ Пропустить`. A decision removes the
buttons and displays the durable state. Before submission, a worker atomically
claims the record and revalidates ownership, subscription/trial entitlement,
vacancy availability, selected resume, and the absence of a prior submission.
Only HH.ru success evidence changes the state to `submitted`.

An eligible trial card counts only after Telegram confirms successful delivery.
A delivery failure or a vacancy found unusable before delivery does not consume
the limit. Each of the three delivered trial cards can be approved for a real
response. After the third card, new search delivery and new response submissions
are paused until payment; already completed decisions remain in history.

Trial eligibility is checked against both Telegram identity and a one-way identity
fingerprint derived from the connected HH.ru account. Reconnecting the same HH.ru
account from another Telegram account does not create another trial. Raw HH.ru
identity data is not exposed in administrator screens or logs.

## 6. Resume and AI behavior

The primary resume source is the resume selected from HH.ru. An optional PDF may
add details that are absent from the selected HH presentation. Parsed text and the
derived summary are isolated by `user_id` and encrypted at rest where stored.

The generated summary must be confirmed by the user. Cover letters may use only
confirmed facts. The model must not invent employers, metrics, skills, language
levels, salary expectations, or personal details. A model failure fails closed:
no generic letter is substituted and no response is submitted.

The model provider is accessed behind an internal interface. The pilot may use a
VPS-hosted Ollama worker; the interface permits migration to a separate inference
host without changing Telegram or search workflows.

## 7. Subscription, trial, and promotion

The commercial model is a manually renewed 30-day subscription.

- Reference regular price: `700 ₽`.
- Launch offer: `290 ₽` for 30 days for the first 100 paid users.
- The interface may render the offer as `~~700 ₽~~ 290 ₽`, explicitly labelled
  as the launch price.
- A launch user retains the launch entitlement while renewing before the current
  paid period expires. If it expires, the next purchase uses the then-current
  configured price.
- Reminders are sent three days before, one day before, and on the expiry date.
- Expiry pauses discovery, delivery, and new submissions, while retaining settings
  and history under the data-retention policy.

The service supports two payment channels that grant the same entitlement:

1. **Telegram Stars:** the bot may sell the digital subscription only through a
   native Stars invoice. It shows `290 ₽` as a reference price and the actual
   payable Stars amount before confirmation. `subscription_price_stars` and
   `regular_price_stars` are administrator-controlled values so the operator can
   adjust for Telegram economics without a software release.
2. **Robokassa on the standalone website:** an authenticated user may purchase the
   subscription for `290 ₽` by card or SBP on the service's independent HTTPS
   account page. Robokassa checkout is not embedded as a Telegram Mini App and is
   not presented as a non-Stars invoice inside the bot. The website has its own
   offer acceptance, order creation, payment status, and support path.

The account page may be reached independently in a normal browser. Telegram can
show a neutral link to the user's standalone account, but the product must not
claim that an external checkout is exempt from Telegram's rules. Telegram's
published policy says an external portal does not remove the Stars requirement
for digital services sold inside a bot, so the Robokassa route has a residual
platform-policy risk that must be reviewed again before launch.

Both channels write immutable payment records with provider, provider charge ID,
currency, gross amount, order, entitlement dates, and refund state. A purchase
extends the current paid period rather than overlapping or replacing it. Before
creating an invoice or order, the service shows the resulting entitlement dates
and prevents accidental duplicate purchase for the same intended period.

Stars access activates only after a verified Telegram `successful_payment` update
matching a server-created, single-use invoice payload. Robokassa access activates
only after a signed server-to-server notification is independently verified
against the expected order, amount, currency, and unpaid state. A browser redirect
or HTTP success alone never activates access. Provider events and invoice/order
payloads are idempotent.

The service supports `/paysupport`, provider-specific refunds, and entitlement
revocation or recalculation after a confirmed refund. A payment is refunded only
through its original provider; cross-provider refunds are prohibited.

As a self-employed operator, the owner must record taxable receipts and provide
the required receipt to the customer. The production payment flow must expose the
actual settlement data needed for this process and deliver the receipt link when
available. Production release is blocked until the operator's real legal details,
receipt procedure, refund policy, offer, privacy notice, and consent text have
been reviewed and configured. The software must not invent these details.

## 8. HH.ru authentication and recovery

Each authorization link contains a random one-time token stored only as a hash,
expires after 15 minutes, and is bound to the requesting Telegram user. The page
uses HTTPS and an isolated Playwright context. On successful login, the service
verifies an authenticated HH.ru marker before saving the session.

Saved browser state is encrypted with a versioned server key that is not stored in
the database or repository. Each user has an independent context and session
record. Sessions, cookies, passwords, and verification codes are never written to
logs.

If HH.ru requires reauthentication or an explicit CAPTCHA, only that user's jobs
pause. The bot reports the condition and offers a new connection link. The service
does not bypass CAPTCHA. Other users continue normally.

Disconnecting HH.ru destroys the stored browser session and pauses profiles. The
user may request complete account deletion through `/delete_me`; deletion requires
confirmation and removes user content after retaining only records that the
operator is legally required to retain.

## 9. Architecture

Use a modular monolith deployed on one VPS for the first release:

- **Telegram bot:** onboarding, settings, cards, decisions, payments, support,
  and admin commands.
- **Internal API and account site:** short-lived HH authorization endpoints,
  authenticated billing/account pages, Robokassa return and webhook endpoints,
  and health endpoints.
- **Scheduler:** creates due search, reminder, and maintenance jobs.
- **Search workers:** isolated Playwright contexts for discovery and extraction.
- **Submission workers:** consume only explicitly approved records.
- **AI worker:** resume summarization, relevance assessment, and letter generation.
- **PostgreSQL:** durable users, tenant data, profiles, vacancies, decisions,
  entitlements, payments, invitations, and audit events.
- **Redis:** bounded job queues, locks, rate limits, and short-lived state.
- **Encrypted object storage or VPS volume:** optional PDFs and encrypted browser
  sessions, referenced by tenant-scoped database records.

Components run as separate containers under Docker Compose but remain one codebase
and one release. Worker counts can be changed independently. Browser and AI workers
can later move to separate hosts without changing the data contracts.

## 10. Core data model

The minimum durable entities are:

- `users`: Telegram identity, access state, invite, consent versions, trial state;
- `hh_accounts`: encrypted session reference, connection health, HH identity hash;
- `resumes`: HH resume identity, display metadata, confirmed candidate summary;
- `search_profiles`: tenant settings, active flag, current version, next-run time;
- `search_profile_versions`: immutable confirmed versions used by vacancy records;
- `search_profile_drafts`: one resumable, unconfirmed edit per user and profile;
- `vacancies`: HH identity, profile version, extracted data, evaluation, letter,
  delivery and decision state;
- `submission_attempts`: atomic claim, HH evidence, error class, timestamps;
- `subscriptions`: entitlement class, start, expiry, promotional eligibility;
- `payments`: provider, Telegram or Robokassa charge identifiers, currency, gross
  amount, invoice/order payload, entitlement dates, receipt reference, and status;
- `invitations`: hashed single-use token, expiry, issuer and redemption;
- `audit_events`: security and state changes without sensitive payloads;
- `notifications`: durable outbound messages and retry state.

Database constraints enforce tenant ownership, unique payment identifiers, one
vacancy decision per user/resume combination, and no duplicate successful HH.ru
submission.

## 11. Reliability, security, and operations

- Secrets are supplied through VPS secret files or environment injection, never
  committed to Git.
- Tenant-owned sensitive fields and browser state are encrypted at rest.
- HTTPS terminates at a reverse proxy; authorization tokens are short-lived.
- Queue jobs are idempotent, have bounded retries, and move to a dead-letter state
  with an administrator alert after exhaustion.
- A lease timeout returns abandoned work to the queue after worker failure.
- Telegram delivery, payment, and HH submission require positive provider evidence;
  an HTTP success code alone is insufficient.
- Logs use correlation IDs and redact tokens, cookies, resumes, letters, and PII.
- PostgreSQL and encrypted user artifacts are backed up daily. Restore is tested
  before pilot expansion.
- Monitoring covers API health, queue age, worker availability, login failures,
  CAPTCHA, payment errors, backup freshness, and subscription reminders.
- Resource quotas limit concurrent browsers, profiles, PDF size, message size,
  and AI work per user.

## 12. Telegram commands

After onboarding, the bot displays a persistent main menu:

- `📊 Статус`;
- `⚙️ Настройки поиска`;
- `💳 Подписка`;
- `❓ Помощь`.

The corresponding slash commands remain available for accessibility and recovery.

User commands:

- `/start` — onboarding or current entry point;
- `/help` — explanation and support path;
- `/status` — HH connection, profile, trial/subscription, and queue status;
- `/settings` — manage resumes and up to three search profiles;
- `/subscription` — current entitlement, native Stars renewal, and a neutral link
  to the standalone account page;
- `/paysupport` — payment and refund support;
- `/delete_me` — confirmed disconnect and data deletion request.

Administrator commands are restricted to configured Telegram IDs and cover
invitations, user suspension, operational status, and safe job retry. They do not
expose stored credentials or full sensitive content.

### 12.1 Status menu

`📊 Статус` and `/status` display only the requesting user's data:

- overall search condition;
- HH.ru connection condition;
- number of active profiles out of three;
- last completed and next planned search times;
- trial or subscription condition and expiry;
- counters for today and for all time.

The counters are:

- **found:** unique vacancies discovered and durably recorded;
- **sent to Telegram:** vacancy cards positively acknowledged as delivered;
- **approved:** unique owner approval decisions accepted by the service;
- **responses submitted:** submissions positively confirmed by HH.ru;
- **skipped:** unique owner rejection decisions;
- **errors:** terminal user-visible failures, counted once per vacancy operation,
  not individual retry attempts.

The display must not infer submission from approval. `responses submitted` can be
lower than `approved`. Counts are derived from durable state and event timestamps,
not in-process counters, so restarts do not reset them.

System condition is calculated as:

- `🟢 Поиск работает` when at least one profile is active, entitlement permits
  search, HH.ru is connected, and required search workers are healthy;
- `🟡 Требуется внимание` when service remains reachable but reauthentication,
  CAPTCHA, a degraded dependency, or a profile-specific problem blocks some work;
- `🔴 Поиск остановлен` when all profiles are paused, entitlement is absent or
  expired, HH.ru is disconnected, or search workers are unavailable.

If the entire bot service is offline it cannot answer `/status`; external
monitoring must alert the administrator. The menu therefore reports application
health, not a guarantee that an unreachable bot can report its own outage.

All events are stored in UTC. Each user has an IANA timezone, defaulting to
`Europe/Moscow`. `Today` means midnight through the current instant in that user
timezone; `all time` covers the user's retained history. Day-boundary calculations
must remain correct across timezone changes.

### 12.2 Search settings menu

`⚙️ Настройки поиска` and `/settings` list up to three profiles with their name,
active/paused state, and last modification time. Selecting a profile shows:

- search queries and target titles;
- HH.ru region;
- minimum monthly income in RUB;
- whether vacancies without stated salary are included;
- acceptable work formats;
- selected resume;
- additional preferences;
- current immutable version and last modification time.

Each field has a separate edit action. The bot asks one focused question, validates
the answer, shows the proposed value, and offers `✅ Сохранить` and `Отмена`.
Confirmed settings remain active while a draft is edited. Saving creates a new
immutable profile version and applies it starting with the next search. Cancelling
discards the draft. Drafts survive a process restart but expire after seven days
of inactivity.

Validation requires a positive RUB salary value, an HH.ru region selected from
verified search results, unique normalized queries, an existing user-owned resume,
and no more than three active profiles. A profile may be paused, resumed, copied,
or deleted. Deletion requires separate confirmation and archives the profile so
historical vacancy records retain their original version reference.

Changing a profile or resume does not rewrite already prepared cards or letters.
Stale or repeated callbacks return the current state and must not duplicate a
version, decision, notification, or search job.

## 13. Testing and acceptance criteria

The release requires automated tests for:

1. tenant isolation across every read, callback, queue job, and admin action;
2. invitation redemption and unauthorized `/start` behavior;
3. resumable onboarding and versioned consent;
4. three-card trial accounting, including delivery failures and concurrency;
5. Stars invoice and Robokassa order integrity, signed provider notifications,
   duplicate updates, cross-provider overlap prevention, provider-specific refunds,
   promotion eligibility, reminders, expiry, and manual renewal;
6. profile limits and deterministic vacancy deduplication;
7. evidence-only letters and model failure closing safely;
8. approval-only submission, repeated callbacks, concurrent workers, and HH.ru
   success verification;
9. isolated session encryption, expiry, reconnect, CAPTCHA, and deletion;
10. worker crash recovery, bounded retries, notification retry, backup and restore;
11. log redaction and absence of cross-user information in Telegram messages;
12. status counters for today and all time, timezone boundaries, durable restart
    behavior, and strict separation of found, delivered, approved, submitted,
    skipped, and failed events;
13. green, yellow, and red status derivation for subscription, HH.ru, profile,
    CAPTCHA, dependency, and worker-health combinations;
14. field-by-field profile editing, validation, cancellation, confirmation,
    seven-day draft expiry, immutable versions, concurrent search safety, profile
    limits, archival deletion, and stale or repeated callbacks.

Before general availability, run an end-to-end pilot with 5-10 invited users,
test Telegram Stars and Robokassa in their supported test environments, perform a
controlled real payment and refund through each provider, restore a backup, expire
and reconnect an HH.ru session, and verify that no response can be sent without
the owning user's explicit approval.

## 14. Delivery phases

1. **Foundation:** PostgreSQL tenant model, invitations, Telegram onboarding,
   consent, configuration, and migration from the single-user assumptions.
2. **Per-user HH:** secure authorization link, encrypted sessions, resume choice,
   and isolated browser workers.
3. **Search and approval:** profiles, scheduler, vacancy cards, trial limits, and
   approval-only submission.
4. **Payments:** Telegram Stars, standalone Robokassa checkout, unified
   entitlements, promotion, reminders, support, provider-specific refund handling,
   and operator receipt workflow.
5. **Operations:** Docker Compose deployment, monitoring, backups, restore test,
   rate limits, and administrator controls.
6. **Pilot and expansion:** 5-10 users, defect and load review, then controlled
   invitation rollout to the first 100 users.

## 15. Out of scope for the first release

- public registration without an invitation;
- automatic submission without per-vacancy approval;
- automatic CAPTCHA bypass;
- employer-chat reading or automated replies;
- more than three active profiles per user;
- automatic recurring charges;
- native mobile applications or a general-purpose web dashboard;
- microservice decomposition or multi-region deployment;
- promises of uninterrupted HH.ru compatibility when the site changes.

## 16. Authoritative payment and tax references

- Telegram Bot Payments for Digital Goods and Services:
  <https://core.telegram.org/bots/payments-stars>
- Robokassa agreement and tariffs for self-employed merchants:
  <https://robokassa.com/media/dogovori/main_docs/dogovor_robokassa.pdf>
- Federal Tax Service guidance for Professional Income Tax receipts:
  <https://npd.nalog.ru/faq/>

These external rules must be rechecked before production launch because payment
platform and tax requirements can change.
