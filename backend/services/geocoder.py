from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any, Optional

import httpx

from core.config import get_settings

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class GeocodedPlace:
    latitude: float
    longitude: float
    display_name: str


class ForwardGeocoder:
    """Async forward geocoder (free public Nominatim or self-hosted equivalent).

    The LLM only extracts a place name; this class is the sole source of
    coordinates. Requests are serialized and throttled to respect Nominatim's
    usage policy, without blocking the event loop.
    """

    def __init__(
        self,
        *,
        base_url: Optional[str] = None,
        user_agent: Optional[str] = None,
        timeout_seconds: Optional[float] = None,
        min_interval_seconds: Optional[float] = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        settings = get_settings()
        self.base_url = (base_url or settings.GEOCODER_BASE_URL).rstrip("/")
        self.user_agent = user_agent or settings.GEOCODER_USER_AGENT
        self.timeout_seconds = float(
            timeout_seconds if timeout_seconds is not None else settings.GEOCODER_TIMEOUT_SECONDS
        )
        self.min_interval_seconds = float(
            min_interval_seconds
            if min_interval_seconds is not None
            else settings.GEOCODER_MIN_INTERVAL_SECONDS
        )
        self._transport = transport
        self._lock = asyncio.Lock()
        self._last_call: float = 0.0

    @staticmethod
    def _clean_query(location: str) -> str:
        return " ".join(str(location or "").replace("\x00", "").split())[:150]

    async def geocode(self, location: str) -> Optional[GeocodedPlace]:
        """Resolve a place name to coordinates, or None if unavailable/unknown."""
        query = self._clean_query(location)
        if not query:
            return None

        try:
            async with self._lock:
                wait = self.min_interval_seconds - (time.monotonic() - self._last_call)
                if wait > 0:
                    await asyncio.sleep(wait)
                self._last_call = time.monotonic()
                place = await self._request(query)
            return place
        except Exception as exc:
            logger.warning("geocoder.failed query_len=%s error=%s", len(query), type(exc).__name__)
            return None

    async def _request(self, query: str) -> Optional[GeocodedPlace]:
        timeout = httpx.Timeout(self.timeout_seconds)
        headers = {
            "User-Agent": self.user_agent,
            "Accept": "application/json",
        }
        params = {"q": query, "format": "jsonv2", "limit": 1}
        async with httpx.AsyncClient(timeout=timeout, transport=self._transport) as client:
            resp = await client.get(f"{self.base_url}/search", headers=headers, params=params)
        resp.raise_for_status()
        data = resp.json()
        return self._parse(data)

    @staticmethod
    def _parse(data: Any) -> Optional[GeocodedPlace]:
        """Accept Nominatim's result list and Photon's GeoJSON FeatureCollection."""
        if isinstance(data, list):
            if not data:
                return None
            first = data[0]
            if not isinstance(first, dict):
                return None
            try:
                lat, lon = float(first["lat"]), float(first["lon"])
            except (KeyError, TypeError, ValueError):
                return None
            return GeocodedPlace(
                latitude=lat,
                longitude=lon,
                display_name=str(first.get("display_name") or "")[:200],
            )

        if isinstance(data, dict) and isinstance(data.get("features"), list):
            features = data["features"]
            if not features:
                return None
            geometry = (features[0] or {}).get("geometry") or {}
            coords = geometry.get("coordinates") or []
            if len(coords) < 2:
                return None
            try:
                lon, lat = float(coords[0]), float(coords[1])
            except (TypeError, ValueError):
                return None
            props = (features[0] or {}).get("properties") or {}
            return GeocodedPlace(latitude=lat, longitude=lon, display_name=str(props.get("name") or "")[:200])

        return None


_geocoder = ForwardGeocoder()


def get_geocoder() -> ForwardGeocoder:
    return _geocoder
