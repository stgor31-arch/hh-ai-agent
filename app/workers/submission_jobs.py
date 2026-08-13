"""Isolated approval-only HH submission worker and its narrow browser adapter."""

import os

from arq import Retry, func
from arq.connections import RedisSettings
from arq.cron import cron
from sqlalchemy import and_, func as sql_func, or_, select

from app.enums import NotificationState, SubmissionState, VacancyState
from app.hh_auth_markers import (
    AUTHENTICATED_ACCOUNT_SELECTORS,
    AUTHENTICATED_RESUME_SELECTORS,
    CAPTCHA_SELECTORS,
    REAUTH_SELECTORS,
)
from app.models import Notification, SubmissionAttempt, Vacancy

from app.services.entitlements import EntitlementService
from app.services.notifications import AiogramTelegramSender, NotificationService
from app.services.submissions import (
    HHSubmissionEvidence,
    SubmissionDeferred,
    SubmissionService,
)


class HHSubmissionUnavailable(RuntimeError):
    """The approved action cannot be safely executed or positively verified."""


class HHSubmissionAuthRequired(HHSubmissionUnavailable):
    """Positive HH UI evidence requires owner-only CAPTCHA or reauthentication."""

    def __init__(self, reason):
        if reason not in ("captcha", "reauth_required"):
            raise ValueError("unsupported HH authorization reason")
        super().__init__(reason)
        self.reason = reason


async def run_approved_submission(ctx, user_id, vacancy_id):
    """Claim one approved vacancy before any HH response capability is created."""

    service = ctx["submission_service"]
    claim = await service.claim_approved_submission(
        user_id,
        vacancy_id,
        lease_seconds=ctx.get("submission_claim_seconds", 300),
    )
    if isinstance(claim, SubmissionDeferred):
        raise Retry(defer=claim.retry_after_seconds)
    if claim is None:
        return None

    browser_context = None
    snapshot = None
    try:
        material = await service.load_submission_material(claim)
        snapshot = await ctx["submission_hh_sessions"].load_storage_snapshot(
            claim.user_id
        )
        browser_context = await ctx["submission_browser"].new_context(
            storage_state=snapshot.storage_state
        )
        adapter = ctx["submission_adapter_factory"](browser_context)
        if claim.recovery:
            async with service.hold_submission_boundary(
                claim.user_id
            ) as connection:
                evidence = await adapter.check_success_evidence(material)
                if evidence is None:
                    await service.fail_submission(
                        claim,
                        "submission_recovery_unconfirmed",
                        retry_classification="manual_review",
                        connection=connection,
                    )
                    return False
                await service.complete_submission(
                    claim, evidence, connection=connection
                )
                return True
        else:
            available = await adapter.recheck_available(material)
            if available is not True:
                await service.fail_submission(
                    claim,
                    "vacancy_unavailable",
                    retry_classification="terminal",
                )
                return False
            async with service.hold_submission_boundary(
                claim.user_id
            ) as connection:
                if not await service.recheck_claim_entitlement(
                    claim, connection=connection
                ):
                    await service.fail_submission(
                        claim,
                        "entitlement_expired",
                        retry_classification="terminal",
                        connection=connection,
                    )
                    return False
                evidence = await adapter.submit_once(material)
                if evidence is None:
                    await service.fail_submission(
                        claim,
                        "submission_unconfirmed",
                        retry_classification="manual_review",
                        connection=connection,
                    )
                    return False
                await service.complete_submission(
                    claim, evidence, connection=connection
                )
                return True
    except Exception as exc:
        # A stale/terminal claim may already have been resolved by the branch above.
        from app.services.submissions import SubmissionClaimLost

        if isinstance(exc, SubmissionClaimLost):
            raise
        if isinstance(exc, HHSubmissionAuthRequired) and snapshot is not None:
            paused = await ctx["submission_hh_sessions"].pause_owner(
                claim.user_id,
                exc.reason,
                expected_generation=snapshot.session_generation,
                expected_ciphertext_hash=snapshot.session_ciphertext_hash,
            )
            if not paused:
                await service.defer_submission(
                    claim, "stale_hh_auth_evidence"
                )
                return False
            code = (
                "hh_captcha"
                if exc.reason == "captcha"
                else "hh_reauth_required"
            )
        else:
            code = (
                "hh_submission_unavailable"
                if isinstance(exc, HHSubmissionUnavailable)
                else "submission_worker_failed"
            )
        try:
            await service.fail_submission(
                claim, code, retry_classification="manual_review"
            )
        except SubmissionClaimLost:
            raise
        return False
    finally:
        if browser_context is not None:
            await browser_context.close()


async def enqueue_approved_submissions(ctx):
    """Recover every durable approval even if the Telegram process restarted."""

    session_factory = ctx["submission_session_factory"]
    async with session_factory() as session:
        rows = list(
            (
                await session.execute(
                    select(
                        SubmissionAttempt.user_id,
                        SubmissionAttempt.vacancy_id,
                    )
                    .where(
                        or_(
                            SubmissionAttempt.state
                            == SubmissionState.APPROVED,
                            (
                                SubmissionAttempt.state
                                == SubmissionState.SUBMITTING
                            )
                            & (
                                SubmissionAttempt.claim_expires_at
                                <= sql_func.clock_timestamp()
                            ),
                        )
                    )
                    .order_by(
                        SubmissionAttempt.approved_at,
                        SubmissionAttempt.id,
                    )
                    .limit(100)
                )
            ).all()
        )
    queued = 0
    for user_id, vacancy_id in rows:
        job = await ctx["redis"].enqueue_job(
            "run_approved_submission",
            str(user_id),
            str(vacancy_id),
            _job_id="submission:%s" % vacancy_id,
            _queue_name=SubmissionWorkerSettings.queue_name,
        )
        queued += int(job is not None)
    return queued


async def run_notification_delivery(ctx, user_id, notification_id):
    """Deliver one owner-bound durable Telegram notification."""

    return await ctx["notification_service"].deliver_notification(
        user_id, notification_id
    )


async def enqueue_due_notifications(ctx):
    """Create cards for PREPARED vacancies and recover every due notification."""

    session_factory = ctx["submission_session_factory"]
    service = ctx["notification_service"]
    async with session_factory() as session:
        prepared = list(
            (
                await session.execute(
                    select(Vacancy.user_id, Vacancy.id)
                    .outerjoin(
                        Notification,
                        and_(
                            Notification.user_id == Vacancy.user_id,
                            Notification.vacancy_id == Vacancy.id,
                            Notification.kind == "vacancy_card",
                        ),
                    )
                    .where(
                        Vacancy.state == VacancyState.PREPARED,
                        Vacancy.letter_text_encrypted.is_not(None),
                        Notification.id.is_(None),
                    )
                    .order_by(Vacancy.created_at, Vacancy.id)
                    .limit(100)
                )
            ).all()
        )
    for user_id, vacancy_id in prepared:
        try:
            await service.queue_vacancy_card(user_id, vacancy_id)
        except LookupError:
            continue

    async with session_factory() as session:
        due = list(
            (
                await session.execute(
                    select(Notification.user_id, Notification.id)
                    .where(
                        or_(
                            and_(
                                Notification.status
                                == NotificationState.PENDING,
                                or_(
                                    Notification.next_attempt_at.is_(None),
                                    Notification.next_attempt_at
                                    <= sql_func.clock_timestamp(),
                                ),
                            ),
                            and_(
                                Notification.status
                                == NotificationState.SENDING,
                                Notification.next_attempt_at
                                <= sql_func.clock_timestamp(),
                            ),
                            and_(
                                Notification.status
                                == NotificationState.DELIVERY_UNCERTAIN,
                                Notification.telegram_message_id.is_not(None),
                            ),
                        )
                    )
                    .order_by(Notification.created_at, Notification.id)
                    .limit(100)
                )
            ).all()
        )
    queued = 0
    for user_id, notification_id in due:
        job = await ctx["redis"].enqueue_job(
            "run_notification_delivery",
            str(user_id),
            str(notification_id),
            _job_id="notification:%s" % notification_id,
            _queue_name=SubmissionWorkerSettings.queue_name,
        )
        queued += int(job is not None)
    return queued


class PlaywrightHHSubmissionAdapter:
    """Submission-only capability; discovery never receives this object."""

    DESCRIPTION_SELECTOR = 'div[data-qa="vacancy-description"]'
    RESPONSE_LINK_SELECTOR = 'a[data-qa="vacancy-response-link-top"]'
    RESUME_ITEMS_SELECTOR = '[data-resume-id]'
    LETTER_INPUT_SELECTOR = (
        'textarea[data-qa="vacancy-response-popup-form-letter-input"]'
    )
    SUBMIT_SELECTOR = 'button[data-qa*="vacancy-response-submit"]:visible'
    SUCCESS_SELECTOR = '[data-qa="vacancy-response-success"]'
    ALREADY_SELECTOR = 'text="Вы уже откликнулись"'
    UNAVAILABLE_SELECTORS = (
        '[data-qa="vacancy-not-found"]',
        'text="Вакансия в архиве"',
        'text="Вакансия закрыта"',
    )

    def __init__(self, context):
        self._context = context
        self._page = None

    async def _get_page(self):
        if self._page is None:
            self._page = await self._context.new_page()
        return self._page

    async def recheck_available(self, material):
        page = await self._get_page()
        await page.goto(material.hh_url, wait_until="domcontentloaded")
        await self._raise_auth_problem(page)
        for selector in self.UNAVAILABLE_SELECTORS:
            if await self._visible(page.locator(selector).first):
                return False
        if await self._visible(page.locator(self.DESCRIPTION_SELECTOR).first):
            return True
        raise HHSubmissionUnavailable(
            "HH vacancy availability was not positively established"
        )

    async def check_success_evidence(self, material):
        page = await self._get_page()
        await page.goto(material.hh_url, wait_until="domcontentloaded")
        await self._raise_auth_problem(page)
        return await self._evidence(page)

    async def submit_once(self, material):
        page = await self._get_page()
        existing = await self._evidence(page)
        if existing is not None:
            return existing
        response = page.locator(self.RESPONSE_LINK_SELECTOR).first
        if not await self._visible(response):
            raise HHSubmissionUnavailable("HH response control is unavailable")
        await response.click()
        resume = None
        for candidate in await page.locator(self.RESUME_ITEMS_SELECTOR).all():
            if await candidate.get_attribute("data-resume-id") == material.hh_resume_id:
                resume = candidate
                break
        if resume is None or not await self._visible(resume):
            raise HHSubmissionUnavailable("selected HH resume is unavailable")
        await resume.click()
        if await resume.get_attribute("aria-selected") != "true":
            raise HHSubmissionUnavailable("selected HH resume was not confirmed")
        letter = page.locator(self.LETTER_INPUT_SELECTOR).first
        if not await self._visible(letter):
            raise HHSubmissionUnavailable("HH cover-letter control is unavailable")
        await letter.fill(material.letter_text)
        submit = page.locator(self.SUBMIT_SELECTOR).first
        if not await self._visible(submit):
            raise HHSubmissionUnavailable("HH submit control is unavailable")
        await submit.click()
        for _ in range(2):
            evidence = await self._evidence(page)
            if evidence is not None:
                return evidence
            for selector in (self.SUCCESS_SELECTOR, self.ALREADY_SELECTOR):
                try:
                    await page.locator(selector).first.wait_for(
                        state="visible", timeout=5_000
                    )
                except Exception:
                    continue
                evidence = await self._evidence(page)
                if evidence is not None:
                    return evidence
        return None

    async def _evidence(self, page):
        success = page.locator(self.SUCCESS_SELECTOR).first
        if await self._visible(success):
            response_id = await success.get_attribute("data-response-id")
            return HHSubmissionEvidence(
                evidence_type="success_marker",
                marker="vacancy-response-success",
                response_id=response_id,
            )
        already = page.locator(self.ALREADY_SELECTOR).first
        if await self._visible(already):
            return HHSubmissionEvidence(
                evidence_type="already_responded",
                marker="already-responded",
            )
        return None

    async def _raise_auth_problem(self, page):
        if await self._any_visible(page, CAPTCHA_SELECTORS):
            raise HHSubmissionAuthRequired("captcha")
        if await self._any_visible(page, REAUTH_SELECTORS):
            raise HHSubmissionAuthRequired("reauth_required")
        account = await self._any_visible(
            page, AUTHENTICATED_ACCOUNT_SELECTORS
        )
        resumes = await self._any_visible(
            page, AUTHENTICATED_RESUME_SELECTORS
        )
        if not account or not resumes:
            # Missing generic page content is not promoted to an auth failure.
            return False
        return True

    async def _any_visible(self, page, selectors):
        for selector in selectors:
            if await self._visible(page.locator(selector).first):
                return True
        return False

    @staticmethod
    async def _visible(locator):
        try:
            return await locator.is_visible()
        except Exception:
            return False


async def _launch_submission_browser():
    from playwright.async_api import async_playwright

    playwright = await async_playwright().start()
    try:
        browser = await playwright.chromium.launch(headless=True)
    except BaseException:
        await playwright.stop()
        raise
    return playwright, browser


async def startup(ctx):
    settings = ctx.get("submission_settings")
    session_factory = ctx.get("submission_session_factory")
    if session_factory is None:
        from app.db import async_session_factory

        session_factory = async_session_factory
    if settings is None:
        from app.config import get_settings

        settings = get_settings()
    browser_factory = (
        ctx.get("submission_browser_factory") or _launch_submission_browser
    )
    playwright, browser = await browser_factory()
    from app.services.hh_sessions import HHSessions

    telegram_sender = ctx.get("submission_telegram_sender")
    telegram_bot = None
    if telegram_sender is None:
        from aiogram import Bot

        telegram_bot = Bot(token=settings.telegram_bot_token)
        telegram_sender = AiogramTelegramSender(telegram_bot)
    entitlements = EntitlementService(
        session_factory,
        trial_card_limit=getattr(settings, "trial_card_limit", 3),
    )
    ctx.update(
        {
            "submission_session_factory": session_factory,
            "submission_service": SubmissionService(session_factory),
            "submission_hh_sessions": HHSessions(
                session_factory, public_base_url=settings.public_base_url
            ),
            "submission_browser": browser,
            "submission_adapter_factory": PlaywrightHHSubmissionAdapter,
            "submission_claim_seconds": SubmissionWorkerSettings.job_timeout,
            "notification_service": NotificationService(
                session_factory, entitlements, telegram_sender
            ),
            "_submission_telegram_bot": telegram_bot,
            "_submission_playwright": playwright,
            "_submission_browser": browser,
        }
    )
    from app.observability import configure_logging
    from app.workers.heartbeats import start_worker_heartbeat
    from app.workers.readiness import mark_service_ready, verify_database_ready

    configure_logging()
    if getattr(settings, "environment", "development") == "production":
        await verify_database_ready(session_factory)
    await start_worker_heartbeat(ctx, "submission-worker")
    mark_service_ready("submission-worker")


async def shutdown(ctx):
    from app.workers.cleanup import cleanup_owned
    from app.workers.heartbeats import stop_worker_heartbeat

    browser = ctx.pop("_submission_browser", None)
    playwright = ctx.pop("_submission_playwright", None)
    telegram_bot = ctx.pop("_submission_telegram_bot", None)

    async def close_browser():
        if browser is not None:
            await browser.close()

    async def stop_playwright():
        if playwright is not None:
            await playwright.stop()

    async def close_telegram_bot():
        if telegram_bot is not None:
            await telegram_bot.session.close()

    await cleanup_owned(
        close_browser,
        stop_playwright,
        close_telegram_bot,
        lambda: stop_worker_heartbeat(ctx),
    )


class SubmissionWorkerSettings:
    """A separate low-concurrency queue from discovery workers."""

    functions = [
        func(run_approved_submission, max_tries=12),
        func(run_notification_delivery, max_tries=12),
    ]
    cron_jobs = [
        cron(
            enqueue_approved_submissions,
            second={0, 30},
            run_at_startup=True,
            unique=True,
            timeout=30,
        ),
        cron(
            enqueue_due_notifications,
            second={10, 40},
            run_at_startup=True,
            unique=True,
            timeout=30,
        ),
    ]
    max_jobs = 2
    queue_read_limit = 2
    job_timeout = 300
    max_tries = 1
    keep_result = 0
    queue_name = "hh-submissions"
    redis_settings = RedisSettings.from_dsn(
        os.environ.get("REDIS_URL", "redis://localhost:6379/0")
    )
    on_startup = startup
    on_shutdown = shutdown
