from __future__ import annotations

from datetime import datetime
from typing import Any, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from models.disaster import DisasterType, SeverityLevel


class SubscriptionDraft(BaseModel):
    """Parsed subscription intent returned by the LLM.

    Coordinates are intentionally forbidden: a deterministic geocoder resolves
    `location` into latitude/longitude after validation.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    location: str = Field(..., min_length=1, max_length=150)
    hazard_types: list[DisasterType] = Field(..., min_length=1, max_length=5)
    min_severity: SeverityLevel
    # Bounds are enforced deterministically in _normalize_bounds(), not by the LLM.
    radius_km: Optional[float] = Field(default=None, gt=0)

    @field_validator("hazard_types", mode="before")
    @classmethod
    def dedupe_types(cls, value: Any) -> Any:
        if not isinstance(value, list):
            return value
        seen: list[str] = []
        for item in value:
            norm = getattr(item, "value", str(item)).strip().lower()
            if norm and norm not in seen:
                seen.append(norm)
        return seen


class SubscriptionRule(BaseModel):
    """Canonical, deterministic rule stored in subscriptions.rule (JSONB)."""

    model_config = ConfigDict(extra="forbid")

    location_query: str = Field(..., min_length=1, max_length=150)
    hazard_types: list[DisasterType] = Field(..., min_length=1)
    min_severity: SeverityLevel
    radius_km: float = Field(..., ge=1, le=500)
    prompt_version: str
    used_fallback: bool


class SubscriptionParseRequest(BaseModel):
    text: str = Field(..., min_length=3, max_length=500)

    @field_validator("text")
    @classmethod
    def clean_text(cls, value: str) -> str:
        return " ".join(value.replace("\x00", "").split())


class SubscriptionCreateRequest(SubscriptionParseRequest):
    pass


class SubscriptionParseResponse(BaseModel):
    rule: SubscriptionRule
    latitude: float = Field(..., ge=-90, le=90)
    longitude: float = Field(..., ge=-180, le=180)
    location_name: str
    used_fallback: bool
    error: Optional[str] = None


class SubscriptionRead(BaseModel):
    id: UUID
    raw_text: str
    rule: SubscriptionRule
    latitude: float
    longitude: float
    radius_km: float
    min_severity: SeverityLevel
    hazard_types: list[DisasterType]
    active: bool
    created_at: datetime


class SubscriptionNotificationRead(BaseModel):
    id: UUID
    user_id: UUID
    event_id: UUID
    subscription_id: Optional[UUID] = None
    type: str
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    read_at: Optional[datetime] = None
