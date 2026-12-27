"""DB/API tests for AI features — FakeLLMClient + MockTransport geocoder only."""
from __future__ import annotations

from datetime import date, datetime, time, timezone

import pytest
import sqlalchemy as sa
from httpx import ASGITransport, AsyncClient

from db.database import AsyncSessionLocal
from main import app
from models.disaster import DisasterEvent, DisasterType, SeverityLevel
from schemas.disaster import DisasterEventCreate
from schemas.subscriptions import SubscriptionCreateRequest
from services.llm.fake import FakeLLMClient
from services.subscriptions import create_subscription, match_subscriptions_for_event
from services.summaries import generate_event_summary


def _api_client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _insert_event(
    *,
    title: str,
    lat: float,
    lon: float,
    event_type: DisasterType = DisasterType.EARTHQUAKE,
    severity: SeverityLevel = SeverityLevel.CRITICAL,
    occurred_at: datetime | None = None,
    external_id: str | None = None,
) -> DisasterEvent:
    from services.disaster_service import DisasterService

    data = DisasterEventCreate(
        external_id=external_id,
        type=event_type,
        severity=severity,
        title=title,
        description="Test event",
        latitude=lat,
        longitude=lon,
        country="Japan",
        region="Tokyo",
        occurred_at=occurred_at or datetime.now(timezone.utc),
        source="usgs",
    )
    async with AsyncSessionLocal() as db:
        event, _ = await DisasterService(db).create_event_with_status(data)
        return event


async def _cleanup(event_ids: list[str] = (), briefing_dates: list[str] = ()) -> None:
    async with AsyncSessionLocal() as db:
        for eid in event_ids:
            await db.execute(
                sa.text("DELETE FROM disaster_events WHERE id = :id"), {"id": eid}
            )
        for day in briefing_dates:
            await db.execute(
                sa.text("DELETE FROM daily_briefings WHERE briefing_date = :day"), {"day": day}
            )
        await db.commit()


# ── Migrations ────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_migrations_applied(initialized_db):
    async with AsyncSessionLocal() as db:
        result = await db.execute(sa.text("SELECT version FROM schema_migrations"))
        versions = {row[0] for row in result.all()}
    assert {"0001_alert_summaries", "0002_subscriptions", "0003_daily_briefings"} <= versions


# ── Alert summary API ─────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_summary_api_success_and_fallback(auth_user, monkeypatch):
    _uid, headers, _email = auth_user
    event = await _insert_event(title="M7.1 Test Quake", lat=35.69, lon=139.69)
    try:
        async with _api_client() as ac:
            assert (await ac.get(f"/api/v1/alerts/{event.id}/summary")).status_code == 401
            assert (await ac.get(f"/api/v1/alerts/{event.id}/summary", headers=headers)).status_code == 404

        llm = FakeLLMClient(response_json={
            "headline": "Strong quake near Tokyo",
            "summary": "A major earthquake was reported near Tokyo.",
            "severity_reason": "Deterministic magnitude threshold",
            "affected_area": "Tokyo, Japan",
        })
        summary = await generate_event_summary(event.id, llm=llm)
        assert summary is not None
        assert summary.severity == SeverityLevel.CRITICAL

        async with _api_client() as ac:
            resp = await ac.get(f"/api/v1/alerts/{event.id}/summary", headers=headers)
            assert resp.status_code == 200
            body = resp.json()
            assert body["used_fallback"] is False
            assert body["summary"]["headline"] == "Strong quake near Tokyo"
            assert body["summary"]["severity"] == "critical"
            assert body["model"] == "fake-llm"

        # Invalid LLM draft (tries to set severity) -> one retry -> deterministic fallback.
        invalid = FakeLLMClient(responses=[{
            "headline": "H", "summary": "S", "severity_reason": "R",
            "affected_area": "A", "severity": "low",
        }] * 2)
        forced = await generate_event_summary(event.id, llm=invalid, force=True)
        assert forced is not None
        assert forced.severity == SeverityLevel.CRITICAL
        assert len(invalid.calls) == 2
        async with _api_client() as ac:
            resp = await ac.get(f"/api/v1/alerts/{event.id}/summary", headers=headers)
            assert resp.json()["used_fallback"] is True
    finally:
        await _cleanup([str(event.id)])


# ── Subscription API + deterministic matching ────────────────────────────────

def _patch_parser(monkeypatch, *, llm: FakeLLMClient, fake_geocoder):
    import routers.subscriptions as router_mod
    import services.subscriptions as service_mod
    from services.subscription_parser import parse_subscription_text as real_parse

    async def patched(text: str, **kwargs):
        return await real_parse(text, llm=llm, geocoder=fake_geocoder)

    monkeypatch.setattr(router_mod, "parse_subscription_text", patched)
    monkeypatch.setattr(service_mod, "parse_subscription_text", patched)


@pytest.mark.asyncio
async def test_subscription_create_list_delete_and_parse(
    auth_user, monkeypatch, fake_geocoder_factory
):
    _uid, headers, _email = auth_user
    llm = FakeLLMClient(response_json={
        "location": "Tokyo, Japan",
        "hazard_types": ["earthquake"],
        "min_severity": "high",
        "radius_km": 80,
    })
    _patch_parser(monkeypatch, llm=llm, fake_geocoder=fake_geocoder_factory(lat=35.6895, lon=139.6917))

    async with _api_client() as ac:
        preview = await ac.post(
            "/api/v1/subscriptions/parse",
            json={"text": "high earthquakes near Tokyo within 80 km"},
            headers=headers,
        )
        assert preview.status_code == 200
        assert preview.json()["latitude"] == 35.6895
        assert preview.json()["longitude"] == 139.6917

        created = await ac.post(
            "/api/v1/subscriptions/",
            json={"text": "high earthquakes near Tokyo within 80 km"},
            headers=headers,
        )
        assert created.status_code == 201
        sub = created.json()
        assert sub["radius_km"] == 80.0
        assert sub["min_severity"] == "high"
        assert sub["latitude"] == 35.6895

        listed = await ac.get("/api/v1/subscriptions/", headers=headers)
        assert listed.status_code == 200
        assert any(item["id"] == sub["id"] for item in listed.json())

        deleted = await ac.delete(f"/api/v1/subscriptions/{sub['id']}", headers=headers)
        assert deleted.status_code == 200
        assert deleted.json()["active"] is False


@pytest.mark.asyncio
async def test_subscription_parse_rate_limit(auth_user, monkeypatch, fake_geocoder_factory):
    _uid, headers, _email = auth_user
    llm = FakeLLMClient(response_json={
        "location": "Tokyo", "hazard_types": ["earthquake"],
        "min_severity": "low", "radius_km": 50,
    })
    _patch_parser(monkeypatch, llm=llm, fake_geocoder=fake_geocoder_factory())
    statuses = []
    async with _api_client() as ac:
        for _ in range(11):  # SUBSCRIPTION_PARSE_RATE_LIMIT=10/minute
            resp = await ac.post(
                "/api/v1/subscriptions/parse",
                json={"text": "earthquakes near Tokyo"},
                headers=headers,
            )
            statuses.append(resp.status_code)
    assert statuses[:10] == [200] * 10
    assert statuses[10] == 429


@pytest.mark.asyncio
async def test_deterministic_subscription_matching_and_notifications(
    auth_user, monkeypatch, fake_geocoder_factory, recording_ws
):
    user_id, headers, _email = auth_user
    llm = FakeLLMClient(response_json={
        "location": "Tokyo, Japan",
        "hazard_types": ["earthquake"],
        "min_severity": "high",
        "radius_km": 50,
    })
    _patch_parser(monkeypatch, llm=llm, fake_geocoder=fake_geocoder_factory(lat=35.6895, lon=139.6917))

    async with AsyncSessionLocal() as db:
        sub = await create_subscription(
            db,
            user_id=user_id,
            data=SubscriptionCreateRequest(text="high earthquakes near Tokyo within 50 km"),
        )

    near = await _insert_event(title="M7.0 Tokyo", lat=35.69, lon=139.70)
    far = await _insert_event(title="M7.0 New York", lat=40.71, lon=-74.00)
    low = await _insert_event(
        title="M3.0 Tokyo", lat=35.69, lon=139.70, severity=SeverityLevel.LOW
    )
    try:
        await match_subscriptions_for_event(near.id, ws_manager=recording_ws)
        assert len(recording_ws.sent) == 1
        assert recording_ws.sent[0][0] == str(user_id)
        assert recording_ws.sent[0][1].type == "subscription_alert"

        await match_subscriptions_for_event(far.id, ws_manager=recording_ws)
        await match_subscriptions_for_event(low.id, ws_manager=recording_ws)
        assert len(recording_ws.sent) == 1

        async with _api_client() as ac:
            notes = await ac.get("/api/v1/subscriptions/notifications", headers=headers)
            assert notes.status_code == 200
            assert len(notes.json()) == 1
            assert notes.json()[0]["event_id"] == str(near.id)
            note_id = notes.json()[0]["id"]

            marked = await ac.post(
                "/api/v1/subscriptions/notifications/read",
                json={"ids": [note_id]},
                headers=headers,
            )
            assert marked.status_code == 200
            assert marked.json()["updated"] == 1
    finally:
        await _cleanup([str(near.id), str(far.id), str(low.id)])
        async with AsyncSessionLocal() as db:
            await db.execute(sa.text("DELETE FROM subscriptions WHERE id = :id"), {"id": str(sub.id)})
            await db.commit()


# ── Daily situation briefing API ──────────────────────────────────────────────

@pytest.mark.asyncio
async def test_briefing_generation_and_read_api(auth_user, monkeypatch):
    import services.briefings as briefings_mod

    _uid, headers, _email = auth_user
    day = date(2026, 1, 15)
    day_str = day.isoformat()
    when = datetime.combine(day, time(12, 0), tzinfo=timezone.utc)
    events = [
        await _insert_event(
            title="M7.2 Briefing Quake", lat=35.69, lon=139.70, occurred_at=when,
            external_id="ai-briefing-test-1",
        ),
        await _insert_event(
            title="Flood Briefing Test", lat=35.70, lon=139.71,
            event_type=DisasterType.FLOOD, severity=SeverityLevel.HIGH,
            occurred_at=when, external_id="ai-briefing-test-2",
        ),
    ]
    monkeypatch.setattr(
        briefings_mod,
        "LLMClient",
        lambda: FakeLLMClient(response_json={
            "headline": "Daily seismic and flood review",
            "overview": "Computed totals are attached separately.",
            "key_takeaways": ["Review official guidance."],
            "advisory": "Follow local authorities.",
        }),
    )
    try:
        async with _api_client() as ac:
            resp = await ac.post(f"/api/v1/briefings/generate?briefing_date={day_str}", headers=headers)
            assert resp.status_code == 200
            body = resp.json()
            assert body["used_fallback"] is False
            assert body["model"] == "fake-llm"
            assert body["content"]["narrative"]["headline"] == "Daily seismic and flood review"
            assert body["content"]["stats"]["total_events"] >= 2
            assert body["content"]["stats"]["critical_count"] >= 1

            by_date = await ac.get(f"/api/v1/briefings/{day_str}", headers=headers)
            assert by_date.status_code == 200
            assert by_date.json()["briefing_date"] == day_str

            latest = await ac.get("/api/v1/briefings/latest", headers=headers)
            assert latest.status_code == 200
            assert "content" in latest.json()

            missing = await ac.get("/api/v1/briefings/1999-01-01", headers=headers)
            assert missing.status_code == 404
    finally:
        await _cleanup([str(e.id) for e in events], [day_str])


@pytest.mark.asyncio
async def test_briefing_deterministic_fallback(auth_user, monkeypatch):
    import services.briefings as briefings_mod

    _uid, headers, _email = auth_user
    day_str = "2026-01-14"
    monkeypatch.setattr(
        briefings_mod,
        "LLMClient",
        lambda: FakeLLMClient(enabled=False),
    )
    try:
        async with _api_client() as ac:
            resp = await ac.post(f"/api/v1/briefings/generate?briefing_date={day_str}", headers=headers)
            assert resp.status_code == 200
            body = resp.json()
            assert body["used_fallback"] is True
            assert body["model"] == "deterministic-fallback"
            assert body["content"]["narrative"]["headline"].startswith("Daily Situation Briefing")
    finally:
        await _cleanup(briefing_dates=[day_str])
