"""FastAPI application composition and infrastructure health checks."""

import asyncio
from contextlib import asynccontextmanager
import secrets

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from sqlalchemy import text

from app.config import get_settings
from app.db import async_session_factory, engine
from app.observability import configure_logging
from app.services.hh_composition import build_hh_sessions
from app.web.auth_routes import create_auth_router
from app.web.billing_routes import AccountBillingService, create_billing_router
from app.repositories.billing import BillingRepository
from app.services.robokassa import RobokassaClient, RobokassaConfig


def create_app(
    hh_sessions=None,
    display_orchestrator=None,
    *,
    settings_override=None,
    approved_https_ports=(443,),
) -> FastAPI:
    """Create the web application without altering legacy entrypoints."""

    settings = settings_override or get_settings()
    configure_logging()
    orchestrator = display_orchestrator
    sessions = hh_sessions
    if sessions is None and settings.hh_auth_enabled:
        sessions = build_hh_sessions(
            settings,
            async_session_factory,
            display_orchestrator=orchestrator,
        )

    @asynccontextmanager
    async def lifespan(_app):
        cleanup_task = None
        if sessions is not None and hasattr(sessions, "cleanup_expired"):
            async def cleanup_loop():
                while True:
                    await asyncio.sleep(settings.hh_auth_cleanup_interval_seconds)
                    try:
                        await sessions.cleanup_expired()
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        # Health/metrics capture is configured by the deployment.
                        continue

            cleanup_task = asyncio.create_task(cleanup_loop())
        try:
            yield
        finally:
            if cleanup_task is not None:
                cleanup_task.cancel()
                try:
                    await cleanup_task
                except asyncio.CancelledError:
                    pass
            if sessions is not None and hasattr(sessions, "shutdown"):
                await sessions.shutdown()

    app = FastAPI(title="HH Approval Service", lifespan=lifespan)
    if (
        hasattr(settings, "subscription_price_stars")
        and getattr(settings, "robokassa_enabled", False)
    ):
        billing = BillingRepository(
            async_session_factory,
            subscription_price_stars=settings.subscription_price_stars,
            regular_price_stars=settings.regular_price_stars,
        )
        app.include_router(
            create_billing_router(
                AccountBillingService(
                    async_session_factory,
                    billing,
                    RobokassaClient(
                        RobokassaConfig(
                            merchant_login=settings.robokassa_merchant_login,
                            password1=settings.robokassa_password1,
                            password2=settings.robokassa_password2,
                            test_password1=settings.robokassa_test_password1,
                            test_password2=settings.robokassa_test_password2,
                            test_mode=settings.robokassa_test_mode,
                            payment_method=settings.robokassa_payment_method,
                        )
                    ),
                    offer_url=settings.billing_offer_url,
                    refund_url=settings.billing_refund_url,
                    privacy_url=settings.billing_privacy_url,
                )
            )
        )
    if sessions is not None:
        app.include_router(
            create_auth_router(
                sessions,
                public_base_url=settings.public_base_url,
                display_public_base_url=(
                    settings.hh_display_public_base_url
                    if settings.hh_auth_enabled
                    else None
                ),
                approved_https_ports=approved_https_ports,
            )
        )

    async def health_details():
        details = {"ok": True, "database": "stale", "redis": "stale"}
        try:
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
            details["database"] = "ok"
        except Exception:
            details["ok"] = False
        redis = Redis.from_url(settings.redis_url)
        try:
            await redis.ping()
            details["redis"] = "ok"
            if settings.environment == "production":
                worker_names = (
                    "bot",
                    "scheduler",
                    "search-worker",
                    "submission-worker",
                )
                workers = {}
                for name in worker_names:
                    heartbeat = await redis.get("heartbeat:%s" % name)
                    workers[name] = "ok" if heartbeat == b"ok" else "stale"
                details["workers"] = workers
                if any(value != "ok" for value in workers.values()):
                    details["ok"] = False
        except Exception:
            details["ok"] = False
        finally:
            await redis.aclose()
        return details

    @app.get("/health")
    async def health():
        details = await health_details()
        return JSONResponse(
            status_code=200 if details["ok"] else 503,
            content={"ok": details["ok"]},
        )

    @app.get("/internal/health", include_in_schema=False)
    async def internal_health(
        x_internal_health_token: str = Header(default="")
    ):
        if (
            not settings.internal_health_token
            or not secrets.compare_digest(
                x_internal_health_token, settings.internal_health_token
            )
        ):
            raise HTTPException(status_code=403, detail="forbidden")
        details = await health_details()
        return JSONResponse(
            status_code=200 if details["ok"] else 503,
            content=details,
        )

    return app
