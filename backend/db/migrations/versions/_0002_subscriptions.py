from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncConnection


async def upgrade(conn: AsyncConnection) -> None:
    await conn.execute(
        sa.text(
            """
            CREATE TABLE IF NOT EXISTS subscriptions (
                id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
                user_id UUID NOT NULL REFERENCES auth_users(id) ON DELETE CASCADE,
                raw_text TEXT NOT NULL,
                rule JSONB NOT NULL,
                center GEOGRAPHY(POINT, 4326) NOT NULL,
                radius_m INTEGER NOT NULL CHECK (radius_m BETWEEN 1000 AND 500000),
                min_severity VARCHAR(20) NOT NULL
                    CHECK (min_severity IN ('low', 'medium', 'high', 'critical')),
                hazard_types TEXT[] NOT NULL,
                active BOOLEAN NOT NULL DEFAULT TRUE,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                CONSTRAINT chk_subscriptions_hazard_types_nonempty
                    CHECK (array_length(hazard_types, 1) > 0)
            )
            """
        )
    )
    await conn.execute(
        sa.text(
            """
            CREATE INDEX IF NOT EXISTS idx_subscriptions_user_active
            ON subscriptions (user_id, active)
            """
        )
    )
    await conn.execute(
        sa.text(
            """
            CREATE INDEX IF NOT EXISTS idx_subscriptions_center
            ON subscriptions USING GIST (center)
            """
        )
    )

    await conn.execute(
        sa.text(
            """
            CREATE TABLE IF NOT EXISTS subscription_notifications (
                id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
                user_id UUID NOT NULL REFERENCES auth_users(id) ON DELETE CASCADE,
                event_id UUID NOT NULL REFERENCES disaster_events(id) ON DELETE CASCADE,
                subscription_id UUID REFERENCES subscriptions(id) ON DELETE SET NULL,
                type VARCHAR(50) NOT NULL DEFAULT 'subscription_alert',
                payload JSONB NOT NULL DEFAULT '{}'::jsonb,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                read_at TIMESTAMPTZ,
                CONSTRAINT uq_subscription_notification UNIQUE (subscription_id, event_id)
            )
            """
        )
    )
    await conn.execute(
        sa.text(
            """
            CREATE INDEX IF NOT EXISTS idx_subscription_notifications_user_created
            ON subscription_notifications (user_id, created_at DESC)
            """
        )
    )
