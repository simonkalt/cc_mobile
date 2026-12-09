"""Sliding inactivity window for end-user sessions.

Access tokens are issued for this same window. A session stays alive while
authenticated requests arrive; four hours with none ends it. Users who have
no ``lastActivityAt`` yet (sessions created before this field) are treated as
active on the next request and the timestamp is stored then.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Optional

from bson import ObjectId
from fastapi import HTTPException, status

from app.core.config import settings
from app.db.mongodb import get_collection
from app.utils.user_helpers import USERS_COLLECTION

LAST_ACTIVITY_FIELD = "lastActivityAt"
ACTIVITY_BUMP_INTERVAL_SECONDS = 5 * 60
SESSION_EXPIRED_DETAIL = "Session expired due to inactivity"


def session_idle_timeout_seconds() -> int:
    minutes = int(getattr(settings, "SESSION_IDLE_TIMEOUT_MINUTES", 240) or 240)
    if minutes < 1:
        minutes = 240
    return minutes * 60


def access_token_ttl_seconds() -> int:
    """Access tokens last as long as the idle window, then must be refreshed."""
    return session_idle_timeout_seconds()


def refresh_token_ttl_seconds() -> int:
    days = int(getattr(settings, "JWT_REFRESH_TOKEN_EXPIRE_DAYS", 30) or 30)
    if days < 1:
        days = 30
    return days * 24 * 60 * 60


def _as_utc(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(int(value), tz=UTC)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    return None


def session_is_idle(last_activity: Any, now: Optional[datetime] = None) -> bool:
    """Missing activity is not idle, so existing sessions survive a deploy."""
    seen = _as_utc(last_activity)
    if seen is None:
        return False
    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    elapsed = (current - seen).total_seconds()
    return elapsed >= session_idle_timeout_seconds()


def should_bump_activity(last_activity: Any, now: Optional[datetime] = None) -> bool:
    seen = _as_utc(last_activity)
    if seen is None:
        return True
    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    return (current - seen).total_seconds() >= ACTIVITY_BUMP_INTERVAL_SECONDS


def assert_session_active_and_touch(user_id: str) -> None:
    """
    Reject the session when the user has been idle for the timeout.
    Otherwise store ``lastActivityAt`` at most once per bump interval.
    """
    if not user_id:
        return
    try:
        oid = ObjectId(user_id)
    except Exception:
        return
    collection = get_collection(USERS_COLLECTION)
    if collection is None:
        return
    doc = collection.find_one({"_id": oid}, {LAST_ACTIVITY_FIELD: 1})
    if not doc:
        return
    now = datetime.now(UTC)
    last_activity = doc.get(LAST_ACTIVITY_FIELD)
    if session_is_idle(last_activity, now):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=SESSION_EXPIRED_DETAIL,
            headers={"WWW-Authenticate": "Bearer"},
        )
    if should_bump_activity(last_activity, now):
        collection.update_one({"_id": oid}, {"$set": {LAST_ACTIVITY_FIELD: now}})
