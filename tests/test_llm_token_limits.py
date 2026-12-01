"""Tests for OpenAI model resolution and sunset aliases."""
from __future__ import annotations

import pytest

from app.utils.llm_token_limits import (
    OPENAI_SUNSET_REPLACEMENT,
    resolve_openai_model,
    uses_openai_max_completion_tokens,
    writing_controls_for_model,
)


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("gpt-5", OPENAI_SUNSET_REPLACEMENT),
        ("gpt-5-mini", OPENAI_SUNSET_REPLACEMENT),
        ("o3", OPENAI_SUNSET_REPLACEMENT),
        ("o3-pro", OPENAI_SUNSET_REPLACEMENT),
        ("gpt-5.6-sol", OPENAI_SUNSET_REPLACEMENT),
        ("gpt-5.2", "gpt-5.5"),
        ("gpt-6.2-sol", OPENAI_SUNSET_REPLACEMENT),
        ("gpt-4.1", "gpt-4.1"),
    ],
)
def test_resolve_openai_model(raw, expected):
    assert resolve_openai_model(raw) == expected


def test_uses_max_completion_tokens_for_gpt_62():
    assert uses_openai_max_completion_tokens("gpt-6.2-sol") is True


@pytest.mark.parametrize(
    "model,effort,expected",
    [
        ("gpt-6.2-sol", "high", {"reasoning_effort": "high", "verbosity": "high"}),
        ("gpt-5.6-sol", "high", {"reasoning_effort": "high", "verbosity": "high"}),
        ("gpt-5.6-luna", "medium", {"reasoning_effort": "medium", "verbosity": "medium"}),
        ("gpt-6.2-sol", "low", {"reasoning_effort": "low", "verbosity": "low"}),
        ("gpt-6.2-sol", "none", {"reasoning_effort": "low", "verbosity": "low"}),
        ("gpt-5.5", "high", {"reasoning_effort": "high"}),
        ("gpt-4.1", "high", {}),
        ("claude-sonnet-4-6", "high", {}),
        ("grok-4.3", "low", {}),
        ("gpt-6.2-sol", None, {}),
        ("gpt-6.2-sol", "turbo", {}),
    ],
)
def test_writing_controls_for_model(model, effort, expected):
    assert writing_controls_for_model(model, effort) == expected