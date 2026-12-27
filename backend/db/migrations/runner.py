from __future__ import annotations

import logging
from typing import Awaitable, Callable

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncConnection

logger = logging.getLogger(__name__)

MigrationFn = Callable[[AsyncConnection], Awaitable[None]]


async def _ensure_table(conn: AsyncConnection) -> None:
    await conn.execute(
        sa.text(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version TEXT PRIMARY KEY,
                applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
    )


async def _is_applied(conn: AsyncConnection, version: str) -> bool:
    result = await conn.execute(
        sa.text("SELECT 1 FROM schema_migrations WHERE version = :version"),
        {"version": version},
    )
    return result.first() is not None


async def _mark_applied(conn: AsyncConnection, version: str) -> None:
    await conn.execute(
        sa.text(
            "INSERT INTO schema_migrations (version) VALUES (:version) ON CONFLICT DO NOTHING"
        ),
        {"version": version},
    )


async def run_migrations(
    conn: AsyncConnection, migrations: list[tuple[str, MigrationFn]]
) -> None:
    """Apply versioned migrations in order.

    Each migration runs in the caller's transaction/connection context.
    Migrations must be idempotent where practical.
    """
    await _ensure_table(conn)
    for version, fn in migrations:
        if await _is_applied(conn, version):
            continue
        logger.info("Applying migration %s", version)
        await fn(conn)
        await _mark_applied(conn, version)
        logger.info("Applied migration %s", version)
