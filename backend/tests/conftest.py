"""Shared fixtures for AI feature tests.

All LLM usage is via FakeLLMClient; all geocoding is via httpx.MockTransport.
No API keys or outbound network calls are required.
"""
from __future__ import annotations

import uuid
from typing import Any, Callable

import httpx
import pytest
import pytest_asyncio

from services.geocoder import ForwardGeocoder
from services.llm.fake import FakeLLMClient
from utils.jwt_utils import create_access_token


@pytest.fixture
def fake_llm_factory() -> Callable[..., FakeLLMClient]:
    return lambda **kwargs: FakeLLMClient(**kwargs)


@pytest.fixture
def fake_geocoder_factory() -> Callable[..., ForwardGeocoder]:
    def _make(
        *,
        lat: float = 35.6895,
        lon: float = 139.6917,
        display_name: str = "Tokyo, Japan",
        status_code: int = 200,
    ) -> ForwardGeocoder:
        def handler(request: httpx.Request) -> httpx.Response:
            if status_code != 200:
                return httpx.Response(status_code, json=[])
            return httpx.Response(
                200,
                json=[{"lat": str(lat), "lon": str(lon), "display_name": display_name}],
            )

        return ForwardGeocoder(
            base_url="http://geocoder.test",
            user_agent="GeoSentinel-test",
            min_interval_seconds=0,
            transport=httpx.MockTransport(handler),
        )

    return _make


@pytest_asyncio.fixture
async def initialized_db():
    from db.database import init_db

    await init_db()
    yield


@pytest_asyncio.fixture
async def auth_user(initialized_db):
    """Create an isolated verified auth user and return (user_id, headers, email)."""
    import sqlalchemy as sa

    from db.database import AsyncSessionLocal
    from models.auth import AuthUser

    email = f"ai-test-{uuid.uuid4().hex[:12]}@example.com"
    async with AsyncSessionLocal() as db:
        user = AuthUser(
            name="AI Test User",
            email=email,
            hashed_password="not-used",
            is_verified=True,
        )
        db.add(user)
        await db.commit()
        await db.refresh(user)
        user_id = user.id

    try:
        yield user_id, {"Authorization": f"Bearer {create_access_token(email)}"}, email
    finally:
        async with AsyncSessionLocal() as db:
            await db.execute(sa.text("DELETE FROM auth_users WHERE id = :id"), {"id": str(user_id)})
            await db.commit()


class RecordingWSManager:
    """Minimal WS manager stand-in for targeted delivery assertions."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, Any]] = []

    async def send_to_user(self, user_id: str, message: Any) -> int:
        self.sent.append((user_id, message))
        return 1


@pytest.fixture
def recording_ws() -> RecordingWSManager:
    return RecordingWSManager()
