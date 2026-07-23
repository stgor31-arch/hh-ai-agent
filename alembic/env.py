"""Alembic environment for the async PostgreSQL application database."""

import asyncio
from logging.config import fileConfig
import re

from alembic import context
from sqlalchemy import pool
from sqlalchemy.ext.asyncio import async_engine_from_config

from app.config import get_settings
from app.models import Base


config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata
_SCHEMA_NAME = re.compile(r"[a-z][a-z0-9_]{0,62}$")


def _database_url() -> str:
    configured = config.get_main_option("sqlalchemy.url")
    url = configured or get_settings().database_url
    if url.startswith("postgresql://"):
        return url.replace("postgresql://", "postgresql+asyncpg://", 1)
    return url


def _schema_name():
    schema = config.attributes.get("schema")
    if schema is not None and _SCHEMA_NAME.fullmatch(schema) is None:
        raise ValueError("Alembic schema must be a safe PostgreSQL identifier")
    return schema


def _include_object(obj, name, type_, reflected, compare_to):
    """Exclude Alembic's own version table from metadata parity checks."""

    return not (type_ == "table" and name == "alembic_version")


def run_migrations_offline() -> None:
    schema = _schema_name()
    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        version_table_schema=schema,
        include_object=_include_object,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection) -> None:
    schema = _schema_name()
    if schema is not None:
        connection.dialect.default_schema_name = schema
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        version_table_schema=schema,
        include_object=_include_object,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    configuration = config.get_section(config.config_ini_section) or {}
    configuration["sqlalchemy.url"] = _database_url()
    schema = _schema_name()
    connect_args = (
        {"server_settings": {"search_path": schema}} if schema is not None else {}
    )
    connectable = async_engine_from_config(
        configuration,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
        connect_args=connect_args,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
