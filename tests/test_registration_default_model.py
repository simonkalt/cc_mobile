"""Email and SMS registration must store the same default model as other signups."""

from unittest.mock import MagicMock, patch

import pytest
from bson import ObjectId

from app.services.user_service import create_user_from_registration_data
from app.utils.llm_models_registry import get_default_model_name_from_registry


def _payload(**extra):
    data = {
        "name": "Ada",
        "email": "ada@example.com",
        "password": "hashed-password",
        "data_use_sharing_notice_accepted": True,
    }
    data.update(extra)
    return data


def _collection():
    collection = MagicMock()
    collection.find_one.return_value = None
    collection.insert_one.return_value = MagicMock(inserted_id=ObjectId())
    return collection


@pytest.mark.parametrize(
    "preferences",
    [
        None,
        {},
        {"appSettings": {}},
        {"appSettings": {"selectedModel": ""}},
        {"appSettings": {"selectedModel": "   "}},
    ],
)
@patch("app.services.user_service.is_connected", return_value=True)
@patch("app.services.user_service.get_collection")
def test_registration_without_model_uses_registry_default(
    mock_get_collection, _connected, preferences
):
    collection = _collection()
    mock_get_collection.return_value = collection
    payload = _payload()
    if preferences is not None:
        payload["preferences"] = preferences

    create_user_from_registration_data(payload)

    inserted = collection.insert_one.call_args[0][0]
    expected = get_default_model_name_from_registry() or "claude-haiku-4-5"
    assert inserted["preferences"]["appSettings"]["selectedModel"] == expected
    assert expected != "gpt-5.5"


@patch("app.services.user_service.is_connected", return_value=True)
@patch("app.services.user_service.get_collection")
def test_registration_keeps_explicit_selected_model(mock_get_collection, _connected):
    collection = _collection()
    mock_get_collection.return_value = collection

    create_user_from_registration_data(
        _payload(preferences={"appSettings": {"selectedModel": "gemini-2.5-flash"}})
    )

    inserted = collection.insert_one.call_args[0][0]
    assert inserted["preferences"]["appSettings"]["selectedModel"] == "gemini-2.5-flash"
