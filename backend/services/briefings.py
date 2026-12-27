from __future__ import annotations

import json
import logging
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Optional

import sqlalchemy as sa

from core.config import get_settings
from db.database import AsyncSessionLocal
from models.disaster import DisasterType, SeverityLevel
from schemas.briefings import (
    BriefingContent,
    BriefingNarrative,
    BriefingRecord,
    BriefingStats,
)
from services.llm.client import LLMClient, LLMError, call_json_with_retry
from services.llm.prompts import BRIEFING_PROMPT_VERSION, UNTRUSTED_DATA_RULES
from websocket.manager import manager

logger = logging.getLogger(__name__)


def _safe_text(value: Any, *, limit: int) -> str:
    return " ".join(str(value or "").replace("\x00", "").split())[:limit]


def _window(end: Optional[datetime] = None, hours: Optional[int] = None):
    settings = get_settings()
    window_hours = int(hours if hours is not None else settings.BRIEFING_LOOKBACK_HOURS)
    window_end = end or datetime.now(timezone.utc)
    if window_end.tzinfo is None:
        window_end = window_end.replace(tzinfo=timezone.utc)
    window_start = window_end - timedelta(hours=window_hours)
    return window_start, window_end, window_hours


async def _collect_digest(
    window_start: datetime, window_end: datetime, window_hours: int
) -> tuple[BriefingStats, list[dict[str, Any]]]:
    """Compute all briefing statistics deterministically from the database."""
    async with AsyncSessionLocal() as db:
        grouped = await db.execute(
            sa.text(
                """
                SELECT type, severity, COUNT(*) AS cnt
                FROM disaster_events
                WHERE occurred_at >= :start AND occurred_at < :end
                GROUP BY type, severity
                """
            ),
            {"start": window_start, "end": window_end},
        )
        by_type = {t.value: 0 for t in DisasterType}
        by_severity = {s.value: 0 for s in SeverityLevel}
        for row in grouped.mappings().all():
            dtype = str(getattr(row["type"], "value", row["type"])).strip().lower()
            sev = str(getattr(row["severity"], "value", row["severity"])).strip().lower()
            if dtype in by_type:
                by_type[dtype] += int(row["cnt"])
            if sev in by_severity:
                by_severity[sev] += int(row["cnt"])

        countries = await db.execute(
            sa.text(
                """
                SELECT country, COUNT(*) AS cnt
                FROM disaster_events
                WHERE occurred_at >= :start AND occurred_at < :end
                  AND country IS NOT NULL AND country <> ''
                GROUP BY country
                ORDER BY cnt DESC, country ASC
                LIMIT 5
                """
            ),
            {"start": window_start, "end": window_end},
        )
        top_countries = [
            {"country": _safe_text(row["country"], limit=100), "count": int(row["cnt"])}
            for row in countries.mappings().all()
        ]

        top_rows = await db.execute(
            sa.text(
                """
                SELECT id, title, type, severity, country, region, occurred_at, source
                FROM disaster_events
                WHERE occurred_at >= :start AND occurred_at < :end
                ORDER BY CASE lower(severity::text)
                           WHEN 'critical' THEN 4 WHEN 'high' THEN 3
                           WHEN 'medium' THEN 2 ELSE 1 END DESC,
                         occurred_at DESC
                LIMIT 5
                """
            ),
            {"start": window_start, "end": window_end},
        )
        top_events = [
            {
                "id": str(row["id"]),
                "title": _safe_text(row["title"], limit=120),
                "type": str(getattr(row["type"], "value", row["type"])).strip().lower(),
                "severity": str(getattr(row["severity"], "value", row["severity"])).strip().lower(),
                "country": _safe_text(row["country"], limit=100) or None,
                "region": _safe_text(row["region"], limit=150) or None,
                "occurred_at": row["occurred_at"].isoformat(),
                "source": _safe_text(row["source"], limit=100),
            }
            for row in top_rows.mappings().all()
        ]

    total = sum(by_type.values())
    stats = BriefingStats(
        total_events=total,
        window_hours=window_hours,
        by_type=by_type,
        by_severity=by_severity,
        critical_count=by_severity[SeverityLevel.CRITICAL.value],
        high_count=by_severity[SeverityLevel.HIGH.value],
        top_countries=top_countries,
    )
    return stats, top_events


def _build_prompts(digest: str) -> tuple[str, str]:
    system_prompt = (
        "You write a concise daily public situation briefing for a disaster monitoring dashboard. "
        "Return ONLY a JSON object with exactly these keys: "
        "headline (<=120 chars), overview (<=800 chars), "
        "key_takeaways (array of 1-5 short strings, <=200 chars each), "
        "advisory (<=300 chars). "
        "Use only facts present in the data. Do not invent numbers, locations, "
        "coordinates, severity ratings, or causal claims. Do not include raw JSON, "
        "markdown, or extra keys.\n\n"
        + UNTRUSTED_DATA_RULES
    )
    # Escape angle brackets so event titles cannot forge the data delimiter.
    safe_digest = digest.replace("<", "\\u003c").replace(">", "\\u003e")
    user_prompt = (
        "Write the daily situation briefing from this computed summary.\n"
        "<untrusted_briefing_data>\n"
        f"{safe_digest}\n"
        "</untrusted_briefing_data>"
    )
    return system_prompt, user_prompt


def _validate_narrative(raw_json: str) -> BriefingNarrative:
    data = json.loads(raw_json)
    if not isinstance(data, dict):
        raise ValueError("LLM output must be a JSON object")
    return BriefingNarrative.model_validate(data)


def _fallback_narrative(stats: BriefingStats, top_events: list[dict[str, Any]]) -> BriefingNarrative:
    top_types = sorted(
        ((t, c) for t, c in stats.by_type.items() if c > 0),
        key=lambda pair: (-pair[1], pair[0]),
    )[:3]
    type_text = ", ".join(f"{t}: {c}" for t, c in top_types) or "no reported hazards"
    countries = ", ".join(
        f"{c['country']} ({c['count']})" for c in stats.top_countries[:3]
    ) or "no country breakdown available"
    headline = f"Daily Situation Briefing: {stats.total_events} events in the last {stats.window_hours}h"
    overview = (
        f"Deterministic feed totals for the last {stats.window_hours} hours: "
        f"{stats.total_events} events ({type_text}). "
        f"Critical: {stats.critical_count}; high: {stats.high_count}. "
        f"Most reported countries: {countries}."
    )[:800]
    takeaways = [
        f"{stats.by_severity[SeverityLevel.CRITICAL.value]} critical and "
        f"{stats.by_severity[SeverityLevel.HIGH.value]} high severity events recorded.",
        f"Top reported hazard types: {type_text}.",
    ]
    if top_events:
        first = top_events[0]
        takeaways.append(
            f"Most severe recent report: {_safe_text(first['title'], limit=120)} "
            f"({_safe_text(first['severity'], limit=20)})."
        )
    return BriefingNarrative(
        headline=headline[:120],
        overview=overview,
        key_takeaways=takeaways[:5],
        advisory="Follow official local emergency guidance and verify alerts with authoritative sources.",
    )


def _row_to_record(row: Any) -> BriefingRecord:
    content = BriefingContent.model_validate(row["briefing"])
    return BriefingRecord(
        briefing_date=row["briefing_date"],
        content=content,
        model=row.get("model"),
        prompt_version=row["prompt_version"],
        latency_ms=row.get("latency_ms"),
        generated_at=row["created_at"],
        used_fallback=bool(row["used_fallback"]),
        error=row.get("error"),
    )


async def _get_briefing_by_date(briefing_date: date) -> Optional[BriefingRecord]:
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            sa.text(
                """
                SELECT briefing_date, briefing, model, prompt_version, latency_ms,
                       created_at, used_fallback, error
                FROM daily_briefings
                WHERE briefing_date = :briefing_date
                """
            ),
            {"briefing_date": briefing_date.isoformat()},
        )
        row = result.mappings().first()
        return _row_to_record(row) if row else None


async def get_latest_briefing() -> Optional[BriefingRecord]:
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            sa.text(
                """
                SELECT briefing_date, briefing, model, prompt_version, latency_ms,
                       created_at, used_fallback, error
                FROM daily_briefings
                ORDER BY briefing_date DESC
                LIMIT 1
                """
            )
        )
        row = result.mappings().first()
        return _row_to_record(row) if row else None


async def generate_daily_briefing(
    *,
    briefing_date: Optional[date] = None,
    llm: Optional[LLMClient] = None,
    window_hours: Optional[int] = None,
    force: bool = False,
) -> Optional[BriefingRecord]:
    """Generate, store, and broadcast a daily briefing for a UTC calendar date.

    Idempotent by briefing_date (unique constraint). On LLM or Pydantic failure:
    one retry via call_json_with_retry, then a deterministic template. Never
    raises into the scheduler or API caller.
    """
    try:
        day = briefing_date or datetime.now(timezone.utc).date()
        if not force:
            existing = await _get_briefing_by_date(day)
            if existing:
                return existing

        # Exclusive end at next midnight UTC gives an exact 24h window.
        window_end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=timezone.utc)
        window_start, window_end, hours = _window(end=window_end, hours=window_hours)
        stats, top_events = await _collect_digest(window_start, window_end, hours)
        digest = json.dumps(
            {
                "window_start": window_start.isoformat(),
                "window_end": window_end.isoformat(),
                "stats": stats.model_dump(mode="json"),
                "top_events": top_events,
            },
            ensure_ascii=False,
            indent=2,
        )
        system_prompt, user_prompt = _build_prompts(digest)
        client = llm or LLMClient()
        error: Optional[str] = None
        llm_response = None
        try:
            narrative, llm_response = await call_json_with_retry(
                client,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                validator=_validate_narrative,
                max_tokens=450,
                temperature=0.2,
            )
            used_fallback = False
        except (LLMError, ValueError, json.JSONDecodeError) as exc:
            error = f"{type(exc).__name__}: {exc}"
            logger.warning("briefing.fallback date=%s reason=%s", day, type(exc).__name__)
            narrative = _fallback_narrative(stats, top_events)
            used_fallback = True

        content = BriefingContent(
            briefing_date=day,
            window_start=window_start,
            window_end=window_end,
            stats=stats,
            narrative=narrative,
            top_events=top_events,
            used_fallback=used_fallback,
            prompt_version=BRIEFING_PROMPT_VERSION,
        )
        conflict_clause = (
            """
            ON CONFLICT (briefing_date) DO UPDATE SET
                window_start = EXCLUDED.window_start,
                window_end = EXCLUDED.window_end,
                briefing = EXCLUDED.briefing,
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
            if force
            else "ON CONFLICT (briefing_date) DO NOTHING"
        )
        async with AsyncSessionLocal() as db:
            result = await db.execute(
                sa.text(
                    """
                    INSERT INTO daily_briefings (
                        briefing_date, window_start, window_end, briefing, model,
                        prompt_version, latency_ms, input_tokens, output_tokens,
                        total_tokens, used_fallback, error
                    ) VALUES (
                        :briefing_date, :window_start, :window_end, CAST(:briefing AS jsonb),
                        :model, :prompt_version, :latency_ms, :input_tokens,
                        :output_tokens, :total_tokens, :used_fallback, :error
                    )
                    """
                    + conflict_clause
                    + """
                    RETURNING briefing_date, briefing, model, prompt_version, latency_ms,
                              created_at, used_fallback, error
                    """
                ),
                {
                    "briefing_date": day.isoformat(),
                    "window_start": window_start,
                    "window_end": window_end,
                    "briefing": json.dumps(content.model_dump(mode="json")),
                    "model": ("deterministic-fallback" if used_fallback else llm_response.model),
                    "prompt_version": BRIEFING_PROMPT_VERSION,
                    "latency_ms": (llm_response.latency_ms if llm_response else None),
                    "input_tokens": (llm_response.prompt_tokens if llm_response else None),
                    "output_tokens": (llm_response.completion_tokens if llm_response else None),
                    "total_tokens": (llm_response.total_tokens if llm_response else None),
                    "used_fallback": used_fallback,
                    "error": error[:1000] if error else None,
                },
            )
            row = result.mappings().first()
            if row is None:
                # Another worker generated this date first; return its stored record.
                await db.rollback()
                existing = await _get_briefing_by_date(day)
                return existing
            await db.commit()
            record = _row_to_record(row)

        # Briefings are public; broadcast to connected clients on this worker.
        from schemas.disaster import WSMessage

        await manager.broadcast(
            WSMessage(
                type="daily_briefing",
                payload={
                    "briefing_date": record.briefing_date.isoformat(),
                    "content": record.content.model_dump(mode="json"),
                    "used_fallback": record.used_fallback,
                },
            )
        )
        return record
    except Exception:
        logger.exception("briefing.failed date=%s", briefing_date)
        return None
