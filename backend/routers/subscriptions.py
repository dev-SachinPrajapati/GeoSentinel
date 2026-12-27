from __future__ import annotations

from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import get_settings
from core.rate_limit import subscription_parse_key
from core.limiter import limiter
from db.database import get_db
from routers.auth import current_user
from schemas.subscriptions import (
    SubscriptionCreateRequest,
    SubscriptionNotificationRead,
    SubscriptionParseRequest,
    SubscriptionParseResponse,
    SubscriptionRead,
)
from services.subscription_parser import SubscriptionParseError, parse_subscription_text
from services.subscriptions import (
    create_subscription,
    deactivate_subscription,
    list_notifications,
    list_subscriptions,
    mark_notifications_read,
)

router = APIRouter(prefix="/api/v1/subscriptions", tags=["subscriptions"])
settings = get_settings()


class MarkReadRequest(BaseModel):
    ids: Optional[list[UUID]] = None


@router.post("/parse", response_model=SubscriptionParseResponse)
@limiter.limit(settings.SUBSCRIPTION_PARSE_RATE_LIMIT, key_func=subscription_parse_key)
async def preview_subscription(
    request: Request,
    data: SubscriptionParseRequest,
    user=Depends(current_user),
):
    """Parse + geocode without persisting. Auth required, rate limited per user."""
    try:
        parsed = await parse_subscription_text(data.text)
    except SubscriptionParseError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return SubscriptionParseResponse(
        rule=parsed.rule,
        latitude=parsed.latitude,
        longitude=parsed.longitude,
        location_name=parsed.location_name,
        used_fallback=parsed.used_fallback,
        error=parsed.error,
    )


@router.post("/", response_model=SubscriptionRead, status_code=201)
@limiter.limit(settings.SUBSCRIPTION_PARSE_RATE_LIMIT, key_func=subscription_parse_key)
async def add_subscription(
    request: Request,
    data: SubscriptionCreateRequest,
    db: AsyncSession = Depends(get_db),
    user=Depends(current_user),
):
    return await create_subscription(db, user_id=user.id, data=data)


@router.get("/notifications", response_model=list[SubscriptionNotificationRead])
async def get_subscription_notifications(
    limit: int = 50,
    db: AsyncSession = Depends(get_db),
    user=Depends(current_user),
):
    return await list_notifications(db, user_id=user.id, limit=min(max(limit, 1), 100))


@router.post("/notifications/read")
async def read_subscription_notifications(
    data: MarkReadRequest,
    db: AsyncSession = Depends(get_db),
    user=Depends(current_user),
):
    updated = await mark_notifications_read(db, user_id=user.id, notification_ids=data.ids)
    return {"updated": updated}


@router.get("/", response_model=list[SubscriptionRead])
async def get_subscriptions(
    db: AsyncSession = Depends(get_db),
    user=Depends(current_user),
):
    return await list_subscriptions(db, user_id=user.id)


@router.delete("/{subscription_id}", response_model=SubscriptionRead)
async def remove_subscription(
    subscription_id: UUID,
    db: AsyncSession = Depends(get_db),
    user=Depends(current_user),
):
    row = await deactivate_subscription(db, user_id=user.id, subscription_id=subscription_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Active subscription not found")
    return row
