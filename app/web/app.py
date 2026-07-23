"""FastAPI application composition and infrastructure health checks."""

from fastapi import FastAPI
from redis.asyncio import Redis
from sqlalchemy import text

from app.config import get_settings
from app.db import engine


def create_app() -> FastAPI:
    """Create the web application without altering legacy entrypoints."""

    app = FastAPI(title="HH Approval Service")

    @app.get("/health")
    async def health() -> dict:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        redis = Redis.from_url(get_settings().redis_url)
        try:
            await redis.ping()
        finally:
            await redis.aclose()
        return {"ok": True, "database": "ok", "redis": "ok"}

    return app
