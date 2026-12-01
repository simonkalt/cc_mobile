"""Unit tests for OpenRouter model mapping and provider flags."""
from __future__ import annotations

import pytest

from app.utils.grok_models import GROK_MODEL_ID
from app.utils.openrouter_client import (
    OPENROUTER_MODEL_MAP,
    canonicalize_app_model,
    to_openrouter_model,
)


@pytest.mark.parametrize(
    "app_id,expected_slug",
    [
        ("gpt-5.5", "openai/gpt-5.5"),
        ("gpt-5.2", "openai/gpt-5.5"),
        ("gpt-4.1", "openai/gpt-4.1"),
        ("gpt-6.2-sol", "openai/gpt-6.2-sol"),
        ("claude-haiku-4-5", "anthropic/claude-haiku-4.5"),
        ("claude-haiku-4-5-20251001", "anthropic/claude-haiku-4.5"),
        ("claude-sonnet-4-6", "anthropic/claude-sonnet-4.6"),
        ("gemini-2.5-flash", "google/gemini-2.5-flash"),
        (GROK_MODEL_ID, "x-ai/grok-4.3"),
        ("Grok", "x-ai/grok-4.3"),
        ("ChatGPT", "openai/gpt-5.5"),
        ("Claude Haiku", "anthropic/claude-haiku-4.5"),
        ("Gemini", "google/gemini-2.5-flash"),
    ],
)
def test_to_openrouter_model(app_id, expected_slug):
    assert to_openrouter_model(app_id) == expected_slug


@pytest.mark.parametrize(
    "raw,canonical",
    [
        ("ChatGPT", "gpt-5.5"),
        ("Claude Haiku", "claude-haiku-4-5"),
        ("Claude", "claude-sonnet-4-6"),
        ("Gemini", "gemini-2.5-flash"),
        ("Grok", GROK_MODEL_ID),
        ("gpt-5.2", "gpt-5.5"),
        ("gpt-5", "gpt-6.2-sol"),
        ("o3-pro", "gpt-6.2-sol"),
        ("gpt-5.6-sol", "gpt-6.2-sol"),
        ("gpt-5.6-luna", "gpt-6.2-sol"),
    ],
)
def test_canonicalize_app_model(raw, canonical):
    assert canonicalize_app_model(raw) == canonical


def test_openrouter_chat_forwards_thoughtful_controls(monkeypatch):
    captured = {}

    class _Message:
        content = "letter"

    class _Choice:
        message = _Message()

    class _Response:
        choices = [_Choice()]

    class _Completions:
        def create(self, **kwargs):
            captured.update(kwargs)
            return _Response()

    class _Chat:
        completions = _Completions()

    class _Client:
        chat = _Chat()

    monkeypatch.setattr(
        "app.utils.openrouter_client.get_openrouter_client", lambda: _Client()
    )
    from app.utils.openrouter_client import openrouter_chat

    text = openrouter_chat(
        app_model="gpt-5.6-sol",
        messages=[{"role": "user", "content": "Write a cover letter."}],
        max_tokens=128,
        temperature=0.7,
        reasoning_effort="high",
    )
    assert text == "letter"
    assert captured["model"] == "openai/gpt-6.2-sol"
    assert "temperature" not in captured
    assert captured["extra_body"] == {
        "reasoning_effort": "high",
        "verbosity": "high",
    }


def test_registry_models_are_mapped():
    for name in (
        "gpt-5.5",
        "gpt-6.2-sol",
        "claude-haiku-4-5",
        "gemini-2.5-flash",
        GROK_MODEL_ID,
    ):
        assert name in OPENROUTER_MODEL_MAP
        assert "/" in OPENROUTER_MODEL_MAP[name]
