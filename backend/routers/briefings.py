from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import get_settings
from core.limiter import limiter
from core.rate_limit import subscription_parse_key
from db.database import get_db
from routers.auth import current_user
from schemas.briefings import BriefingRecord
from services.briefings import (
    generate_daily_briefing,
    get_latest_briefing,
    _get_briefing_by_date,
)

router = APIRouter(prefix="/api/v1/briefings", tags=["briefings"])
settings = get_settings()


@router.get("/latest", response_model=BriefingRecord)
async def latest_briefing(user=Depends(current_user)):
    record = await get_latest_briefing()
    if record is None:
        raise HTTPException(status_code=404, detail="No briefing generated yet")
    return record


@router.post("/generate", response_model=BriefingRecord)
@limiter.limit(settings.BRIEFING_GENERATE_RATE_LIMIT, key_func=subscription_parse_key)
async def generate_briefing(
    request: Request,
    briefing_date: date | None = None,
    force: bool = False,
    user=Depends(current_user),
):
    record = await generate_daily_briefing(briefing_date=briefing_date, force=force)
    if record is None:
        raise HTTPException(status_code=503, detail="Briefing generation failed")
    return record


@router.get("/{briefing_date}", response_model=BriefingRecord)
async def briefing_by_date(briefing_date: date, user=Depends(current_user)):
    record = await _get_briefing_by_date(briefing_date)
    if record is None:
        raise HTTPException(status_code=404, detail="Briefing not found for this date")
    return record
