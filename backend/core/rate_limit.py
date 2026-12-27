"""Per-user rate-limit key helpers for slowapi."""
from __future__ import annotations

from fastapi import Request
from slowapi.util import get_remote_address

from utils.jwt_utils import decode_access_token


def subscription_parse_key(request: Request) -> str:
    """Key by authenticated JWT subject, falling back to IP for invalid/missing tokens."""
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
        if token:
            try:
                payload = decode_access_token(token)
                sub = payload.get("sub")
                if sub:
                    return f"user:{sub}"
            except Exception:
                pass
    return f"ip:{get_remote_address(request)}"
