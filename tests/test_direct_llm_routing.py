"""Cover-letter models call the provider API, not OpenRouter."""
from app.utils.grok_models import GROK_MODEL_ID, resolve_grok_model
from app.utils.llm_utils import (
    normalize_llm_name,
    resolve_anthropic_model,
    resolve_gemini_model,
)
from app.utils.openrouter_client import use_openrouter


def test_openrouter_is_not_a_generation_path():
    assert use_openrouter() is False


def test_balanced_gemini_stays_on_google():
    assert resolve_gemini_model("gemini-3.8-flash") == "gemini-3.8-flash"
    assert resolve_gemini_model("Gemini") == "gemini-2.5-flash"
    assert resolve_gemini_model("gpt-5.6-sol") is None
    assert normalize_llm_name("gemini-3.8-flash") == "gemini-3.8-flash"


def test_slider_models_keep_their_provider_ids():
    assert resolve_anthropic_model("claude-opus-5") == "claude-opus-5"
    assert resolve_anthropic_model("Claude") == "claude-sonnet-4-6"
    assert resolve_anthropic_model("Claude Haiku") == "claude-haiku-4-5"
    assert resolve_anthropic_model("gemini-3.8-flash") is None
    assert resolve_grok_model("grok-4.6") == "grok-4.6"
    assert resolve_grok_model("Grok") == GROK_MODEL_ID
    assert normalize_llm_name("claude-opus-5") == "claude-opus-5"
    assert normalize_llm_name("grok-4.6") == "grok-4.6"
