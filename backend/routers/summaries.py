from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException

from routers.auth import current_user
from schemas.summaries import AlertSummaryResponse
from services.summaries import get_summary_for_event

router = APIRouter(prefix="/api/v1/alerts", tags=["alerts"])


@router.get("/{event_id}/summary", response_model=AlertSummaryResponse)
async def get_alert_summary(event_id: UUID, user=Depends(current_user)):
    row = await get_summary_for_event(event_id)
    if not row:
        raise HTTPException(status_code=404, detail="Summary not found for this event")
    return row
