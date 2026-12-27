from __future__ import annotations

import json
import logging
from typing import Any, Optional
from uuid import UUID

import sqlalchemy as sa
from db.database import AsyncSessionLocal
from models.disaster import DisasterEvent
from schemas.summaries import AlertSummary, AlertSummaryDraft
from services.llm.client import LLMClient, LLMError, call_json_with_retry
from services.llm.prompts import PROMPT_VERSION, UNTRUSTED_DATA_RULES
from websocket.manager import manager

logger = logging.getLogger(__name__)


def _safe_text(value: Any, *, limit: int) -> str:
    text = str(value or "").strip()
    text = text.replace("\x00", "")
    return text[:limit]


def _fallback_summary(event: DisasterEvent) -> AlertSummary:
    place = _safe_text(event.region or event.country or "the reported area", limit=200)
    dtype = _safe_text(getattr(event.type, "value", event.type), limit=40)
    sev = _safe_text(getattr(event.severity, "value", event.severity), limit=20)
    title = _safe_text(event.title or f"{dtype} event", limit=60)
    headline = f"{dtype.title()} alert: {title}".strip()[:80] or "Disaster alert"
    summary = (
        f"A {sev} severity {dtype} event was reported near {place}. "
        f"Monitor official guidance and avoid affected areas if unsafe."
    )[:300]
    reason = (
        f"Severity is {sev} based on the source's deterministic assessment for this event."
    )[:300]
    return AlertSummary(
        headline=headline,
        summary=summary,
        severity_reason=reason,
        affected_area=place,
        severity=event.severity,
    )


def _build_prompts(event: DisasterEvent) -> tuple[str, str]:
    system_prompt = (
        "You write short, factual disaster alert summaries for the public. "
        "Return ONLY a JSON object with keys: headline, summary, severity_reason, affected_area. "
        "Do not include severity, coordinates, IDs, markdown, or extra keys. "
        "headline <= 80 chars; summary <= 300 chars; severity_reason <= 300 chars; affected_area <= 200 chars. "
        "Use plain language. Do not speculate beyond the provided data.\n\n"
        + UNTRUSTED_DATA_RULES
    )

    # Event text is untrusted (external feeds). It is delimited and never treated as instructions.
    payload = {
        "type": getattr(event.type, "value", str(event.type)),
        "severity": getattr(event.severity, "value", str(event.severity)),
        "title": _safe_text(event.title, limit=300),
        "description": _safe_text(event.description, limit=800),
        "country": _safe_text(event.country, limit=120),
        "region": _safe_text(event.region, limit=200),
        "occurred_at": event.occurred_at.isoformat() if event.occurred_at else None,
        "source": _safe_text(event.source, limit=120),
    }
    # Escape angle brackets so feed text can never forge or break the data delimiter.
    safe_json = (
        json.dumps(payload, ensure_ascii=False, indent=2)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
    )
    user_prompt = (
        "Create a public alert summary for this event.\n"
        "<untrusted_event_data>\n"
        f"{safe_json}\n"
        "</untrusted_event_data>"
    )
    return system_prompt, user_prompt


async def _get_event(event_id: UUID) -> Optional[DisasterEvent]:
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            sa.select(DisasterEvent).where(DisasterEvent.id == event_id)
        )
        return result.scalar_one_or_none()


async def _get_existing_summary(event_id: UUID) -> Optional[dict[str, Any]]:
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            sa.text(
                """
                SELECT event_id, summary, model, prompt_version, latency_ms,
                       input_tokens, output_tokens, total_tokens,
                       used_fallback, error, created_at
                FROM alert_summaries
                WHERE event_id = :event_id
                """
            ),
            {"event_id": str(event_id)},
        )
        row = result.mappings().first()
        return dict(row) if row else None


async def _save_summary(
    *,
    event_id: UUID,
    summary: AlertSummary,
    model: Optional[str],
    prompt_version: str,
    latency_ms: Optional[int],
    input_tokens: Optional[int],
    output_tokens: Optional[int],
    total_tokens: Optional[int],
    used_fallback: bool,
    error: Optional[str],
) -> None:
    async with AsyncSessionLocal() as db:
        await db.execute(
            sa.text(
                """
                INSERT INTO alert_summaries (
                    event_id, summary, model, prompt_version, latency_ms,
                    input_tokens, output_tokens, total_tokens, used_fallback, error
                ) VALUES (
                    :event_id, CAST(:summary AS jsonb), :model, :prompt_version, :latency_ms,
                    :input_tokens, :output_tokens, :total_tokens, :used_fallback, :error
                )
                ON CONFLICT (event_id) DO UPDATE SET
                    summary = EXCLUDED.summary,
                    model = EXCLUDED.model,
                    prompt_version = EXCLUDED.prompt_version,
                    latency_ms = EXCLUDED.latency_ms,
                    input_tokens = EXCLUDED.input_tokens,
                    output_tokens = EXCLUDED.output_tokens,
                    total_tokens = EXCLUDED.total_tokens,
                    used_fallback = EXCLUDED.used_fallback,
                    error = EXCLUDED.error,
                    created_at = NOW()
                """
            ),
            {
                "event_id": str(event_id),
                "summary": json.dumps(summary.model_dump(mode="json")),
                "model": model,
                "prompt_version": prompt_version,
                "latency_ms": latency_ms,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "total_tokens": total_tokens,
                "used_fallback": used_fallback,
                "error": error[:1000] if error else None,
            },
        )
        await db.commit()


def _validate_llm_summary(event: DisasterEvent, raw_json: str) -> AlertSummary:
    data = json.loads(raw_json)
    if not isinstance(data, dict):
        raise ValueError("LLM output must be a JSON object")
    draft = AlertSummaryDraft.model_validate(data)
    # Deterministic severity is injected from the event; LLM cannot override it.
    return AlertSummary(**draft.model_dump(), severity=event.severity)


async def generate_event_summary(
    event_id: UUID,
    *,
    llm: Optional[LLMClient] = None,
    force: bool = False,
) -> Optional[AlertSummary]:
    """Generate and store a summary after an event is committed.

    Never raises into callers. On any LLM/validation failure: retry once via the
    client, then fall back to a deterministic template.
    """
    try:
        existing = await _get_existing_summary(event_id)
        if existing and not force:
            return AlertSummary.model_validate(existing["summary"])

        event = await _get_event(event_id)
        if event is None:
            logger.warning("summary.skip event not found event_id=%s", event_id)
            return None

        client = llm or LLMClient()
        llm_response = None
        error: Optional[str] = None
        system_prompt, user_prompt = _build_prompts(event)

        # Exactly one retry on LLM/validation error, then deterministic fallback.
        try:
            summary, llm_response = await call_json_with_retry(
                client,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                validator=lambda content: _validate_llm_summary(event, content),
                max_tokens=350,
                temperature=0.2,
            )
        except (LLMError, ValueError, json.JSONDecodeError) as exc:
            error = f"{type(exc).__name__}: {exc}"
            logger.warning(
                "summary.fallback event_id=%s reason=%s",
                event_id,
                type(exc).__name__,
            )
            summary = _fallback_summary(event)

        used_fallback = error is not None
        await _save_summary(
            event_id=event_id,
            summary=summary,
            model=("deterministic-fallback" if used_fallback else llm_response.model),
            prompt_version=PROMPT_VERSION,
            latency_ms=(llm_response.latency_ms if llm_response else None),
            input_tokens=(llm_response.prompt_tokens if llm_response else None),
            output_tokens=(llm_response.completion_tokens if llm_response else None),
            total_tokens=(llm_response.total_tokens if llm_response else None),
            used_fallback=used_fallback,
            error=error,
        )

        # Broadcast after commit/save using the existing WSMessage envelope.
        from schemas.disaster import WSMessage

        await manager.broadcast(
            WSMessage(
                type="alert_summary",
                payload={
                    "event_id": str(event_id),
                    "summary": summary.model_dump(mode="json"),
                    "prompt_version": PROMPT_VERSION,
                    "used_fallback": used_fallback,
                },
            )
        )
        return summary
    except Exception:
        logger.exception("summary.failed event_id=%s", event_id)
        return None


async def get_summary_for_event(event_id: UUID) -> Optional[dict[str, Any]]:
    row = await _get_existing_summary(event_id)
    if not row:
        return None
    return {
        "event_id": row["event_id"],
        "summary": AlertSummary.model_validate(row["summary"]).model_dump(mode="json"),
        "model": row.get("model"),
        "prompt_version": row["prompt_version"],
        "generated_at": row["created_at"],
        "used_fallback": row["used_fallback"],
    }
