from __future__ import annotations

import json
import logging
from typing import Any, Optional
from uuid import UUID

import sqlalchemy as sa
from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import get_settings
from db.database import AsyncSessionLocal
from models.disaster import DisasterEvent, DisasterType, SeverityLevel
from schemas.disaster import DisasterEventRead, WSMessage
from schemas.subscriptions import (
    SubscriptionNotificationRead,
    SubscriptionParseRequest,
    SubscriptionRead,
)
from services.geocoder import ForwardGeocoder
from services.llm.client import LLMClient
from services.subscription_parser import ParsedSubscription, parse_subscription_text
from websocket.manager import manager as default_manager

logger = logging.getLogger(__name__)

SEVERITY_RANK = {
    SeverityLevel.LOW: 1,
    SeverityLevel.MEDIUM: 2,
    SeverityLevel.HIGH: 3,
    SeverityLevel.CRITICAL: 4,
}


def _row_to_subscription(row: Any) -> SubscriptionRead:
    return SubscriptionRead(
        id=row["id"],
        raw_text=row["raw_text"],
        rule=json.loads(row["rule"]) if isinstance(row["rule"], str) else row["rule"],
        latitude=float(row["latitude"]),
        longitude=float(row["longitude"]),
        radius_km=round(row["radius_m"] / 1000, 1),
        min_severity=SeverityLevel(row["min_severity"]),
        hazard_types=[DisasterType(t) for t in row["hazard_types"]],
        active=bool(row["active"]),
        created_at=row["created_at"],
    )


_SUBSCRIPTION_SELECT = """
    SELECT id, raw_text, rule,
           ST_Y(center::geometry) AS latitude,
           ST_X(center::geometry) AS longitude,
           radius_m, min_severity, hazard_types, active, created_at
    FROM subscriptions
"""


async def create_subscription(
    db: AsyncSession,
    *,
    user_id: UUID,
    data: SubscriptionParseRequest,
    llm: Optional[LLMClient] = None,
    geocoder: Optional[ForwardGeocoder] = None,
) -> SubscriptionRead:
    settings = get_settings()
    active_count = await db.execute(
        sa.text("SELECT COUNT(*) FROM subscriptions WHERE user_id = :user_id AND active = TRUE"),
        {"user_id": str(user_id)},
    )
    if int(active_count.scalar_one()) >= settings.SUBSCRIPTION_MAX_ACTIVE:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Maximum of {settings.SUBSCRIPTION_MAX_ACTIVE} active subscriptions reached",
        )

    try:
        parsed: ParsedSubscription = await parse_subscription_text(
            data.text, llm=llm, geocoder=geocoder
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc

    radius_m = int(round(parsed.rule.radius_km * 1000))
    radius_m = max(1000, min(500000, radius_m))
    result = await db.execute(
        sa.text(
            """
            INSERT INTO subscriptions (
                user_id, raw_text, rule, center, radius_m, min_severity, hazard_types
            ) VALUES (
                :user_id, :raw_text, CAST(:rule AS jsonb),
                ST_SetSRID(ST_MakePoint(:longitude, :latitude), 4326)::geography,
                :radius_m, :min_severity, :hazard_types
            )
            RETURNING id, raw_text, rule,
                      ST_Y(center::geometry) AS latitude,
                      ST_X(center::geometry) AS longitude,
                      radius_m, min_severity, hazard_types, active, created_at
            """
        ),
        {
            "user_id": str(user_id),
            "raw_text": data.text,
            "rule": json.dumps(parsed.rule.model_dump(mode="json")),
            "latitude": parsed.latitude,
            "longitude": parsed.longitude,
            "radius_m": radius_m,
            "min_severity": parsed.rule.min_severity.value,
            "hazard_types": [t.value for t in parsed.rule.hazard_types],
        },
    )
    await db.commit()
    return _row_to_subscription(result.mappings().one())


async def list_subscriptions(db: AsyncSession, *, user_id: UUID) -> list[SubscriptionRead]:
    result = await db.execute(
        sa.text(_SUBSCRIPTION_SELECT + " WHERE user_id = :user_id ORDER BY created_at DESC"),
        {"user_id": str(user_id)},
    )
    return [_row_to_subscription(row) for row in result.mappings().all()]


async def deactivate_subscription(
    db: AsyncSession, *, user_id: UUID, subscription_id: UUID
) -> Optional[SubscriptionRead]:
    result = await db.execute(
        sa.text(
            """
            UPDATE subscriptions SET active = FALSE
            WHERE id = :id AND user_id = :user_id AND active = TRUE
            RETURNING id, raw_text, rule,
                      ST_Y(center::geometry) AS latitude,
                      ST_X(center::geometry) AS longitude,
                      radius_m, min_severity, hazard_types, active, created_at
            """
        ),
        {"id": str(subscription_id), "user_id": str(user_id)},
    )
    row = result.mappings().first()
    if row is None:
        return None
    await db.commit()
    return _row_to_subscription(row)


async def list_notifications(
    db: AsyncSession, *, user_id: UUID, limit: int = 50
) -> list[SubscriptionNotificationRead]:
    result = await db.execute(
        sa.text(
            """
            SELECT id, user_id, event_id, subscription_id, type, payload, created_at, read_at
            FROM subscription_notifications
            WHERE user_id = :user_id
            ORDER BY created_at DESC
            LIMIT :limit
            """
        ),
        {"user_id": str(user_id), "limit": limit},
    )
    return [SubscriptionNotificationRead.model_validate(dict(row)) for row in result.mappings().all()]


async def mark_notifications_read(
    db: AsyncSession, *, user_id: UUID, notification_ids: Optional[list[UUID]] = None
) -> int:
    if notification_ids is None:
        result = await db.execute(
            sa.text(
                """
                UPDATE subscription_notifications SET read_at = NOW()
                WHERE user_id = :user_id AND read_at IS NULL
                """
            ),
            {"user_id": str(user_id)},
        )
    else:
        ids = [str(nid) for nid in notification_ids]
        if not ids:
            return 0
        result = await db.execute(
            sa.text(
                """
                UPDATE subscription_notifications SET read_at = NOW()
                WHERE user_id = :user_id AND id = ANY(CAST(:ids AS uuid[])) AND read_at IS NULL
                """
            ),
            {"user_id": str(user_id), "ids": ids},
        )
    await db.commit()
    return result.rowcount or 0


async def match_subscriptions_for_event(
    event_id: UUID, *, ws_manager: Any = None
) -> None:
    """Deterministically match a newly committed event against active subscriptions.

    Stores one notification per (user, event) and best-effort delivers targeted
    WebSocket alerts to clients connected on this worker. Never raises into the
    ingestion or request path.
    """
    try:
        notifier = ws_manager or default_manager
        async with AsyncSessionLocal() as db:
            result = await db.execute(
                sa.select(DisasterEvent).where(DisasterEvent.id == event_id)
            )
            event = result.scalar_one_or_none()
            if event is None:
                return

            lat, lon = float(event.latitude), float(event.longitude)
            severity_rank = SEVERITY_RANK.get(event.severity, 1)
            hazard_value = getattr(event.type, "value", str(event.type))
            event_payload = DisasterEventRead.model_validate(event).model_dump(mode="json")

            matches = await db.execute(
                sa.text(
                    """
                    SELECT s.id AS subscription_id, s.user_id, s.raw_text
                    FROM subscriptions s
                    WHERE s.active = TRUE
                      AND CASE s.min_severity
                            WHEN 'low' THEN 1 WHEN 'medium' THEN 2
                            WHEN 'high' THEN 3 ELSE 4 END <= :severity_rank
                      AND :hazard_type = ANY(s.hazard_types)
                      AND ST_DWithin(
                            s.center,
                            ST_SetSRID(ST_MakePoint(:longitude, :latitude), 4326)::geography,
                            s.radius_m
                          )
                    """
                ),
                {
                    "severity_rank": severity_rank,
                    "hazard_type": hazard_value,
                    "longitude": lon,
                    "latitude": lat,
                },
            )

            # One notification per user per event; collect all matching subscription IDs.
            by_user: dict[UUID, tuple[UUID, list[str]]] = {}
            for row in matches.mappings().all():
                uid = row["user_id"]
                if uid not in by_user:
                    by_user[uid] = (row["subscription_id"], [])
                by_user[uid][1].append(str(row["subscription_id"]))

            delivered: list[tuple[str, dict[str, Any]]] = []
            for uid, (first_sub_id, sub_ids) in by_user.items():
                note_payload = {
                    "event": event_payload,
                    "matched_subscription_ids": sub_ids,
                }
                inserted = await db.execute(
                    sa.text(
                        """
                        INSERT INTO subscription_notifications (
                            user_id, event_id, subscription_id, type, payload
                        ) VALUES (
                            :user_id, :event_id, :subscription_id, 'subscription_alert',
                            CAST(:payload AS jsonb)
                        )
                        ON CONFLICT (subscription_id, event_id) DO NOTHING
                        RETURNING id, created_at
                        """
                    ),
                    {
                        "user_id": str(uid),
                        "event_id": str(event_id),
                        "subscription_id": str(first_sub_id),
                        "payload": json.dumps(note_payload),
                    },
                )
                row = inserted.mappings().first()
                if row is None:
                    continue
                delivered.append(
                    (
                        str(uid),
                        {
                            "notification_id": str(row["id"]),
                            "event": event_payload,
                            "matched_subscription_ids": sub_ids,
                            "created_at": row["created_at"].isoformat(),
                        },
                    )
                )
            await db.commit()

        # Deliver after commit; only affects WebSockets attached to this worker.
        for uid, payload in delivered:
            await notifier.send_to_user(
                uid,
                WSMessage(type="subscription_alert", payload=payload),
            )
        logger.info("subscriptions.matched event_id=%s users=%s", event_id, len(delivered))
    except Exception:
        logger.exception("subscriptions.match_failed event_id=%s", event_id)
