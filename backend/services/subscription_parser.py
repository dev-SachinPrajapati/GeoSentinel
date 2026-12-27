from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Optional

from core.config import get_settings
from models.disaster import DisasterType, SeverityLevel
from schemas.subscriptions import SubscriptionDraft, SubscriptionRule
from services.geocoder import ForwardGeocoder, GeocodedPlace, get_geocoder
from services.llm.client import LLMClient, LLMError, call_json_with_retry
from services.llm.prompts import SUBSCRIPTION_PROMPT_VERSION, UNTRUSTED_DATA_RULES

logger = logging.getLogger(__name__)

MIN_RADIUS_KM = 1.0
MAX_RADIUS_KM = 500.0

HAZARD_KEYWORDS: dict[DisasterType, tuple[str, ...]] = {
    DisasterType.EARTHQUAKE: ("earthquake", "earth quake", "quake", "seismic", "tremor"),
    DisasterType.FLOOD:      ("flood", "flooding", "flash flood", "inundation"),
    DisasterType.FIRE:       ("fire", "wildfire", "brush fire", "forest fire", "blaze"),
    DisasterType.HURRICANE:  ("hurricane", "typhoon", "cyclone", "tropical storm", "storm"),
    DisasterType.TSUNAMI:    ("tsunami", "tidal wave"),
}

SEVERITY_KEYWORDS: tuple[tuple[SeverityLevel, tuple[str, ...]], ...] = (
    (SeverityLevel.CRITICAL, ("critical", "extreme", "severe", "catastrophic", "major")),
    (SeverityLevel.HIGH,     ("high", "strong", "significant")),
    (SeverityLevel.MEDIUM,   ("medium", "moderate")),
    (SeverityLevel.LOW,      ("low", "minor", "small")),
)

DISTANCE_RE = re.compile(
    r"\b(?:within|inside|up to|in a|in)\s+(\d+(?:\.\d+)?)\s*"
    r"(km|kilometers?|kilometres?|mi|miles?)\b",
    re.IGNORECASE,
)
KM_PER_MILE = 1.609344


class SubscriptionParseError(ValueError):
    """Deterministic parse/geocode failure that maps to a clean 4xx response."""


@dataclass(frozen=True)
class ParsedSubscription:
    rule: SubscriptionRule
    latitude: float
    longitude: float
    location_name: str
    used_fallback: bool
    error: Optional[str] = None


def _build_prompts(text: str) -> tuple[str, str]:
    allowed_types = ", ".join(t.value for t in DisasterType)
    allowed_severities = ", ".join(s.value for s in SeverityLevel)
    system_prompt = (
        "You parse a user's natural-language disaster alert preference into JSON. "
        "Return ONLY a JSON object with exactly these keys: "
        "location (short place name only, e.g. 'Tokyo, Japan'), "
        "hazard_types (array of one or more of: " + allowed_types + "), "
        "min_severity (one of: " + allowed_severities + "), "
        "radius_km (number between 1 and 500, or null if not specified). "
        "Never output latitude, longitude, coordinates, or extra keys. "
        "If no severity is stated, choose low. If no radius is stated, set radius_km to null.\n\n"
        + UNTRUSTED_DATA_RULES
    )
    # Escape angle brackets so user text can never forge or break the data delimiter.
    safe_text = (
        text.replace("\x00", "")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
    )
    user_prompt = (
        "Parse this alert preference.\n"
        "<untrusted_subscription_request>\n"
        f"{safe_text}\n"
        "</untrusted_subscription_request>"
    )
    return system_prompt, user_prompt


def _validate_draft(raw_json: str) -> SubscriptionDraft:
    data = json.loads(raw_json)
    if not isinstance(data, dict):
        raise ValueError("LLM output must be a JSON object")
    draft = SubscriptionDraft.model_validate(data)
    # Reject locations that carry coordinates or tags instead of a place name.
    if not re.search(r"[A-Za-z]{2}", draft.location):
        raise ValueError("location must be a place name")
    return draft


def _extract_location_fallback(text: str) -> Optional[str]:
    cleaned = DISTANCE_RE.sub(" ", text)
    match = re.search(
        r"\b(?:near|around|close to|around the area of|for|in)\s+([^,.;!?]+)",
        cleaned,
        re.IGNORECASE,
    )
    if not match:
        return None
    place = re.split(
        r"\b(?:with|within|and|or|above|at least|only|alerts?|notify|warn)\b",
        match.group(1),
        maxsplit=1,
        flags=re.IGNORECASE,
    )[0]
    place = " ".join(place.replace("<", " ").replace(">", " ").split())[:150]
    return place if len(place) >= 2 and re.search(r"[A-Za-z]{2}", place) else None


def _fallback_draft(text: str) -> SubscriptionDraft:
    lowered = text.lower()
    place = _extract_location_fallback(text)
    if not place:
        raise SubscriptionParseError(
            "Could not determine a location. Include a place such as 'near Tokyo, Japan'."
        )

    hazards = [
        dtype for dtype, keywords in HAZARD_KEYWORDS.items()
        if any(keyword in lowered for keyword in keywords)
    ]
    if not hazards:
        hazards = list(DisasterType)

    min_severity = SeverityLevel.LOW
    for severity, keywords in SEVERITY_KEYWORDS:
        if any(keyword in lowered for keyword in keywords):
            min_severity = severity
            break

    distance = DISTANCE_RE.search(text)
    radius_km: Optional[float] = None
    if distance:
        value = float(distance.group(1))
        unit = distance.group(2).lower()
        radius_km = value * KM_PER_MILE if unit.startswith(("mi", "mile")) else value

    return SubscriptionDraft(
        location=place,
        hazard_types=hazards,
        min_severity=min_severity,
        radius_km=radius_km,
    )


def _normalize_bounds(draft: SubscriptionDraft) -> float:
    settings = get_settings()
    default_km = float(settings.SUBSCRIPTION_DEFAULT_RADIUS_KM)
    radius = draft.radius_km if draft.radius_km is not None else default_km
    return round(min(MAX_RADIUS_KM, max(MIN_RADIUS_KM, radius)), 1)


async def parse_subscription_text(
    text: str,
    *,
    llm: Optional[LLMClient] = None,
    geocoder: Optional[ForwardGeocoder] = None,
) -> ParsedSubscription:
    """Parse NL intent with the LLM, then geocode deterministically.

    Never raises LLM exceptions to callers; Pydantic validation failure or LLM
    error triggers one retry (in call_json_with_retry) and then a deterministic
    keyword fallback. Coordinates always come from the geocoder.
    """
    client = llm or LLMClient()
    system_prompt, user_prompt = _build_prompts(text)
    error: Optional[str] = None
    try:
        draft, _resp = await call_json_with_retry(
            client,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            validator=_validate_draft,
            max_tokens=200,
            temperature=0.0,
        )
        used_fallback = False
    except (LLMError, ValueError, json.JSONDecodeError) as exc:
        error = f"{type(exc).__name__}: {exc}"
        logger.warning("subscription.llm_fallback reason=%s", type(exc).__name__)
        draft = _fallback_draft(text)
        used_fallback = True

    radius_km = _normalize_bounds(draft)
    place: Optional[GeocodedPlace] = await (geocoder or get_geocoder()).geocode(draft.location)
    if place is None:
        raise SubscriptionParseError(
            f"Could not geocode location '{draft.location[:80]}'. Try a more specific place name."
        )

    rule = SubscriptionRule(
        location_query=draft.location,
        hazard_types=draft.hazard_types,
        min_severity=draft.min_severity,
        radius_km=radius_km,
        prompt_version=SUBSCRIPTION_PROMPT_VERSION,
        used_fallback=used_fallback,
    )
    return ParsedSubscription(
        rule=rule,
        latitude=place.latitude,
        longitude=place.longitude,
        location_name=place.display_name or draft.location,
        used_fallback=used_fallback,
        error=error[:1000] if error else None,
    )
