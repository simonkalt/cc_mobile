"""Idle session window: four hours without activity, not four hours from login."""

import base64
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from bson import ObjectId
from fastapi import HTTPException

from app.core.session_activity import (
    assert_session_active_and_touch,
    session_idle_timeout_seconds,
    session_is_idle,
    should_bump_activity,
)
from app.services.user_service import issue_user_access_token, issue_user_refresh_token

USER_ID = "507f1f77bcf86cd799439011"


def _decode_payload(token: str) -> dict:
    payload = token.split(".")[1]
    pad = "=" * (-len(payload) % 4)
    return json.loads(base64.urlsafe_b64decode(payload + pad))


def test_idle_timeout_defaults_to_four_hours():
    assert session_idle_timeout_seconds() == 4 * 60 * 60


def test_missing_activity_is_not_idle():
    assert session_is_idle(None) is False


def test_recent_activity_is_not_idle():
    seen = datetime.now(UTC) - timedelta(hours=3, minutes=59)
    assert session_is_idle(seen) is False


def test_four_hours_without_activity_is_idle():
    seen = datetime.now(UTC) - timedelta(hours=4, seconds=1)
    assert session_is_idle(seen) is True


def test_bump_skips_a_fresh_timestamp():
    seen = datetime.now(UTC) - timedelta(minutes=2)
    assert should_bump_activity(seen) is False


def test_bump_after_five_minutes():
    seen = datetime.now(UTC) - timedelta(minutes=6)
    assert should_bump_activity(seen) is True
    assert should_bump_activity(None) is True


def test_access_token_matches_idle_window():
    token, ttl = issue_user_access_token("user-1", "a@example.com")
    payload = _decode_payload(token)
    assert ttl == 4 * 60 * 60
    assert payload["exp"] - payload["iat"] == ttl
    assert payload["type"] == "access"
    assert payload["sub"] == "user-1"


def test_refresh_token_stays_thirty_days():
    token = issue_user_refresh_token("user-1", "a@example.com")
    payload = _decode_payload(token)
    assert payload["exp"] - payload["iat"] == 30 * 24 * 60 * 60
    assert payload["type"] == "refresh"


@patch("app.core.session_activity.get_collection")
def test_missing_stored_activity_is_written(mock_get_collection):
    collection = MagicMock()
    collection.find_one.return_value = {"_id": ObjectId(USER_ID)}
    mock_get_collection.return_value = collection

    assert_session_active_and_touch(USER_ID)

    collection.update_one.assert_called_once()
    _filter, update = collection.update_one.call_args.args
    assert "lastActivityAt" in update["$set"]


@patch("app.core.session_activity.get_collection")
def test_idle_session_is_rejected_without_bump(mock_get_collection):
    collection = MagicMock()
    collection.find_one.return_value = {
        "_id": ObjectId(USER_ID),
        "lastActivityAt": datetime.now(UTC) - timedelta(hours=5),
    }
    mock_get_collection.return_value = collection

    with pytest.raises(HTTPException) as exc:
        assert_session_active_and_touch(USER_ID)

    assert exc.value.status_code == 401
    assert "inactivity" in str(exc.value.detail)
    collection.update_one.assert_not_called()


@patch("app.core.session_activity.get_collection")
def test_fresh_session_is_not_rewritten(mock_get_collection):
    collection = MagicMock()
    collection.find_one.return_value = {
        "_id": ObjectId(USER_ID),
        "lastActivityAt": datetime.now(UTC) - timedelta(minutes=1),
    }
    mock_get_collection.return_value = collection

    assert_session_active_and_touch(USER_ID)

    collection.update_one.assert_not_called()
