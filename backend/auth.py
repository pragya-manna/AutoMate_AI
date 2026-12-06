"""
Authentication & JWT session helpers for AutoMate AI.
Handles Google OAuth state signing, session JWT issuance/verification,
and FastAPI user dependencies.
"""

import hashlib
import os
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import urlparse

import jwt
from fastapi import Header, HTTPException


def _auth_secret() -> str:
    explicit = os.getenv("AUTH_SECRET")
    if explicit:
        return explicit
    fallback_seed = (
        os.getenv("GOOGLE_CLIENT_SECRET")
        or os.getenv("DATABASE_URL")
        or "automate-ai-local-dev-secret"
    )
    return hashlib.sha256(f"automate-ai:{fallback_seed}".encode()).hexdigest()


JWT_ALGORITHM = "HS256"
SESSION_TTL_DAYS = 7


def create_session_token(user: dict) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": str(user["id"]),
        "email": user.get("email"),
        "name": user.get("name"),
        "avatar_url": user.get("avatar_url"),
        "type": "session",
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(days=SESSION_TTL_DAYS)).timestamp()),
    }
    return jwt.encode(payload, _auth_secret(), algorithm=JWT_ALGORITHM)


def decode_session_token(token: str) -> dict:
    try:
        payload = jwt.decode(token, _auth_secret(), algorithms=[JWT_ALGORITHM])
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Session expired. Please sign in with Google again.")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Invalid session token.")

    if payload.get("type") != "session" or not payload.get("sub"):
        raise HTTPException(status_code=401, detail="Invalid session payload.")
    return payload


def create_oauth_state(redirect_to: str) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "type": "oauth_state",
        "redirect_to": redirect_to,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=15)).timestamp()),
    }
    return jwt.encode(payload, _auth_secret(), algorithm=JWT_ALGORITHM)


def verify_oauth_state(state: Optional[str], default_redirect: str) -> str:
    if not state:
        return default_redirect
    try:
        payload = jwt.decode(state, _auth_secret(), algorithms=[JWT_ALGORITHM])
        if payload.get("type") == "oauth_state" and payload.get("redirect_to"):
            return str(payload["redirect_to"])
    except jwt.InvalidTokenError:
        pass
    return default_redirect


def sanitize_redirect_url(candidate: Optional[str], fallback: str, allowed_origins: list[str]) -> str:
    if not candidate:
        return fallback
    candidate = candidate.strip()
    if candidate.startswith("/"):
        base = fallback.rstrip("/")
        return f"{base}{candidate}"
    parsed = urlparse(candidate)
    if parsed.scheme in ("http", "https") and parsed.netloc:
        origin = f"{parsed.scheme}://{parsed.netloc}".rstrip("/")
        normalized_allowed = {o.rstrip("/") for o in allowed_origins if o}
        if origin in normalized_allowed:
            return candidate
    return fallback


def extract_bearer_token(authorization: Optional[str]) -> Optional[str]:
    if not authorization:
        return None
    parts = authorization.split(" ", 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        token = parts[1].strip()
        return token or None
    return None
