from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncConnection


async def upgrade(conn: AsyncConnection) -> None:
    # Core summary storage for AI-generated (or fallback) event summaries.
    # severity is NOT stored as generated truth here; it remains on disaster_events.
    await conn.execute(
        sa.text(
            """
            CREATE TABLE IF NOT EXISTS alert_summaries (
                id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
                event_id UUID NOT NULL REFERENCES disaster_events(id) ON DELETE CASCADE,
                summary JSONB NOT NULL,
                model VARCHAR(200),
                prompt_version VARCHAR(100) NOT NULL,
                latency_ms INTEGER,
                input_tokens INTEGER,
                output_tokens INTEGER,
                total_tokens INTEGER,
                used_fallback BOOLEAN NOT NULL DEFAULT FALSE,
                error TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                CONSTRAINT uq_alert_summaries_event_id UNIQUE (event_id)
            )
            """
        )
    )
    await conn.execute(
        sa.text(
            """
            CREATE INDEX IF NOT EXISTS idx_alert_summaries_event_id
            ON alert_summaries (event_id)
            """
        )
    )
    await conn.execute(
        sa.text(
            """
            CREATE INDEX IF NOT EXISTS idx_alert_summaries_created_at
            ON alert_summaries (created_at DESC)
            """
        )
    )
