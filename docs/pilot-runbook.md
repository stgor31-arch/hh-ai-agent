# Multi-user HH service pilot runbook

This runbook is an operator checklist. Stop at the first failed gate. Never
expand invitations based only on process health or a browser redirect.

## Release prerequisites

- Reviewed offer, privacy, consent, refund and receipt procedures are published.
- Trial-identity retention duration is explicitly approved by Russian counsel.
- Telegram Stars and Robokassa production credentials are mounted as scoped
  secret files; Robokassa activation uses ResultURL evidence only.
- Public DNS/TLS is valid. PostgreSQL, Redis and Ollama have no published ports.
- Docker/Compose, `age`, backup recipient and an isolated restore database are ready.
- Record release SHA, Compose project name and rollback SHA in the pilot log.

## 1. Backup and restore check

1. Stop new invitations and record queue depths.
2. Create a verified SQLite backup without overwrite:
   `python -c "import database; database.backup_legacy_database('agent.db','backups/agent-before-pilot.db')"`.
3. Run `ops/backup.sh` using the production read-only secret mounts.
4. Run `ops/restore-check.sh`. Require `restore_verified`; cleanup failure is a failure.
5. Record encrypted backup filename, checksum and restore-check timestamp. Never
   delete the last known-good backup.

## 2. Legacy dry-run and migration

1. Stop bot, scheduler and all workers; keep only PostgreSQL available. Record
   that no external HH/Telegram operation is in flight.
2. Run `python -m app.migrate_legacy --sqlite agent.db --owner-telegram-id <ID>`.
3. Compare dry-run counts with SQLite and inspect status totals; output must not
   contain descriptions, letters, cookies or Telegram tokens.
4. Back up PostgreSQL and retain its immutable reference.
5. Apply once with `--apply --sqlite-backup <verified.db>
   --postgres-backup-reference <reference>`, then run the same command again.
6. Require one owner, one inactive version-1 profile and unchanged unique vacancy
   count. `submitted`/`rejected` stay terminal; `submitting` is not requeued.

## 3. Invitation and consent

1. Create one short-lived invitation as an allowlisted numeric admin.
2. Redeem it from a fresh Telegram account; replay and cross-user reuse must fail.
3. Accept the exact current offer/privacy/consent versions.
4. Verify the admin view exposes only bounded IDs/states/error codes.

## 4. Isolated HH login for two accounts

1. Invite two test owners and start both HH login flows concurrently.
2. Complete SMS/email login manually in their separate browser runtimes.
3. Verify each owner sees only their resumes and settings; swap/replay links and
   cookies and require rejection.
4. Disconnect one account and confirm the other remains connected.

## 5. Three-card trial boundary

1. Use a fresh stable HH identity and no paid subscription.
2. Run search until exactly three cards are positively acknowledged by Telegram.
3. Require a fourth candidate to remain undelivered and counters to show 3.
4. Reconnect/rotate Telegram or HH session and confirm the trial does not reset.

## 6. Settings edit during search

1. Start a search using profile version N.
2. In Telegram change titles, salary, area and include-without-salary policy.
3. Confirm immutable version N+1 is created atomically.
4. The running job must retain N; the next job must use N+1 without mixing fields.

## 7. Status today/all-time

1. Compare Telegram status with database counts for found, delivered, approved,
   submitted, rejected and failed vacancies.
2. Check today using the owner's timezone and all-time independently.
3. Stop a worker heartbeat and require detailed internal health to become stale;
   public `/health` must reveal only minimal readiness.

## 8. Approval-only submission

1. Deliver two cards. Reject one and verify no HH request is made.
2. Press `✅ Отправить отклик` once on the other; duplicate callbacks must not
   create a second submission.
3. Mark submitted only after positive HH UI evidence. CAPTCHA requires positive
   CAPTCHA UI evidence; a missing vacancy description is not CAPTCHA.

## 9. Telegram Stars payment and refund

1. Use Telegram's test environment first; test payments must never grant a
   production entitlement.
2. Make one real Stars payment, replay pre-checkout/success updates and require one
   payment/subscription period.
3. Refund it and require durable provider evidence and entitlement reconciliation.

## 10. Robokassa payment and refund

1. Test signed checkout/ResultURL with test credentials; test mode must not grant
   production access.
2. Make one real 290 RUB payment. SuccessURL alone must not activate; only verified
   ResultURL may do so.
3. Replay and race callbacks; require one payment/audit/subscription.
4. Perform and reconcile a refund, preserving `refund_pending` until evidence exists.

## 11. Crash, expired HH session and CAPTCHA

1. Terminate each worker during a claimed job and restart it. Require lease recovery
   without duplicate cards or submissions.
2. Expire one HH session and require only that owner to enter reauthorization.
3. Present a positive CAPTCHA marker and require owner-only pause/notification.
4. Confirm other tenants and payment reconciliation continue.

## 12. Account deletion and rollback

1. Start `/delete_me`, verify the 15-minute hashed single-use confirmation and
   cross-user/replay rejection.
2. Confirm while HH runtime exists. Completion is allowed only after positive
   runtime absence; interrupted deletion must remain resumable.
3. Verify HH/resume/letter/session artifacts and Telegram linkage are removed;
   only legally approved minimized finance/audit and finite anti-abuse digest remain.
4. For rollback: stop invitations and workers, capture logs/queue depths, restore the
   recorded encrypted PostgreSQL backup, redeploy the recorded rollback SHA, set
   `APP_MODE=legacy` only for the original owner if required, and smoke Telegram/HH.
5. Document incident, restored backup and data written after the rollback point.

## Expansion gate

Invite 5–10 users only after all sections pass with evidence. Do not expand until
tenant isolation, approval gating, both provider payment/refund evidence, redacted
logs, encrypted restore and rollback have been demonstrated. Keep legacy rollback
for two successful pilot weeks; deletion requires separate approval afterward.
