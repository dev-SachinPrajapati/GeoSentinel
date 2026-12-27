from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncConnection


async def upgrade(conn: AsyncConnection) -> None:
    await conn.execute(
        sa.text(
            """
            CREATE TABLE IF NOT EXISTS daily_briefings (
                id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
                briefing_date DATE NOT NULL,
                window_start TIMESTAMPTZ NOT NULL,
                window_end TIMESTAMPTZ NOT NULL,
                briefing JSONB NOT NULL,
                model VARCHAR(200),
                prompt_version VARCHAR(100) NOT NULL,
                latency_ms INTEGER,
                input_tokens INTEGER,
                output_tokens INTEGER,
                total_tokens INTEGER,
                used_fallback BOOLEAN NOT NULL DEFAULT FALSE,
                error TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                CONSTRAINT uq_daily_briefings_date UNIQUE (briefing_date)
            )
            """
        )
    )
    await conn.execute(
        sa.text(
            """
            CREATE INDEX IF NOT EXISTS idx_daily_briefings_created_at
            ON daily_briefings (created_at DESC)
            """
        )
    )
