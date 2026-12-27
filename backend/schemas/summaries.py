from __future__ import annotations

from datetime import datetime
from typing import Any, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from models.disaster import SeverityLevel


class AlertSummaryDraft(BaseModel):
    """Shape expected from the LLM.

    Severity is intentionally excluded: deterministic event logic is the source
    of truth. The service injects the computed severity after validation.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    headline: str = Field(..., min_length=1, max_length=80)
    summary: str = Field(..., min_length=1, max_length=300)
    severity_reason: str = Field(..., min_length=1, max_length=300)
    affected_area: str = Field(..., min_length=1, max_length=200)


class AlertSummary(AlertSummaryDraft):
    """Stored/public summary with deterministic severity attached."""

    severity: SeverityLevel


class AlertSummaryRecord(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    event_id: UUID
    summary: AlertSummary
    model: Optional[str] = None
    prompt_version: str
    latency_ms: Optional[int] = None
    input_tokens: Optional[int] = None
    output_tokens: Optional[int] = None
    total_tokens: Optional[int] = None
    used_fallback: bool
    error: Optional[str] = None
    created_at: datetime


class AlertSummaryResponse(BaseModel):
    event_id: UUID
    summary: AlertSummary
    model: Optional[str] = None
    prompt_version: str
    generated_at: datetime
    used_fallback: bool


def coerce_summary_payload(payload: dict[str, Any]) -> AlertSummary:
    """Validate a stored JSON payload into the public summary shape."""
    return AlertSummary.model_validate(payload)
