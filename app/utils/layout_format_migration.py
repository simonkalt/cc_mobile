"""
One-time helpers to split mixed personality profile descriptions into
personality (tone/voice) vs layout format (document formatting) text.
"""
from __future__ import annotations

import json
import logging
import re
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

AI_GENERATED_PROFILE_ID = "ai-generated-profile"

SPLIT_SYSTEM_PROMPT = """You split cover-letter preference text into two parts.

Personality (tone/voice): how the writer should sound — professionalism, warmth, confidence, collaboration, etc.
Layout format (document formatting): how the letter should look or be structured — bullets, colors, fonts, sizes, visual styling, paragraph/bullet structure.

Return ONLY valid JSON with this shape:
{
  "personalityDescription": "tone/voice text only",
  "layoutDescription": "formatting text only, or empty string if none",
  "layoutName": "short name for the layout format, or empty string if no layout"
}

Rules:
- Do not invent new content that was not implied by the input.
- If the input is only personality, layoutDescription and layoutName must be "".
- If the input is only formatting, personalityDescription may be a short neutral tone sentence and layout gets the formatting.
- layoutName should be 2-4 words when layoutDescription is non-empty.
"""


def parse_split_llm_response(raw: str) -> Dict[str, str]:
    """Parse LLM JSON into personalityDescription / layoutDescription / layoutName."""
    text = (raw or "").strip()
    if not text:
        return {
            "personalityDescription": "",
            "layoutDescription": "",
            "layoutName": "",
        }

    # Strip markdown fences if present
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", text)
    if fence:
        text = fence.group(1).strip()

    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        # Try to find first JSON object
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            data = json.loads(text[start : end + 1])
        else:
            raise

    if not isinstance(data, dict):
        raise ValueError("Split LLM response was not a JSON object")

    return {
        "personalityDescription": str(data.get("personalityDescription") or "").strip(),
        "layoutDescription": str(data.get("layoutDescription") or "").strip(),
        "layoutName": str(data.get("layoutName") or "").strip(),
    }


def default_llm_split_call(description: str, *, model: str = "gpt-4.1-mini") -> str:
    """Call OpenAI (or OpenRouter) to split one description. Used by the migration script."""
    from app.core.config import settings
    from app.utils.openrouter_client import openrouter_chat, openrouter_configured, use_openrouter

    messages = [
        {"role": "system", "content": SPLIT_SYSTEM_PROMPT},
        {"role": "user", "content": description},
    ]

    if use_openrouter() and openrouter_configured():
        return openrouter_chat(
            app_model=model,
            messages=messages,
            temperature=0.1,
            max_tokens=800,
            timeout=90,
        )

    api_key = (settings.OPENAI_API_KEY or "").strip()
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY is not configured for layout format migration")

    from openai import OpenAI

    client = OpenAI(api_key=api_key)
    response = client.chat.completions.create(
        model=model,
        messages=messages,
        temperature=0.1,
        max_tokens=800,
    )
    return response.choices[0].message.content or ""


def apply_split_to_profiles(
    profiles: List[dict],
    *,
    split_fn: Callable[[str], Dict[str, str]],
    existing_layout_formats: Optional[List[dict]] = None,
) -> Tuple[List[dict], List[dict]]:
    """
    Split each profile description into personality + layout format entries.

    - Rewrites personalityProfiles[].description to personality-only text.
    - Builds layoutFormats from non-empty layoutDescription values.
    - AI generated profile stays in personalityProfiles; no auto layout row is created
      from it (layout text is still trimmed out of its description when present).
    - Idempotent callers should skip when existing_layout_formats is already non-empty.

    split_fn: callable(description) -> dict with personalityDescription, layoutDescription, layoutName
    """
    if not isinstance(profiles, list):
        return [], list(existing_layout_formats or [])

    updated_profiles: List[dict] = []
    layout_formats: List[dict] = []
    seen_layout_keys: set = set()

    for profile in profiles:
        if not isinstance(profile, dict):
            continue
        profile_id = str(profile.get("id") or "").strip()
        profile_name = str(profile.get("name") or "").strip()
        description = str(profile.get("description") or "").strip()
        is_ai = profile_id == AI_GENERATED_PROFILE_ID

        new_profile = dict(profile)
        if not description:
            updated_profiles.append(new_profile)
            continue

        split = split_fn(description)
        personality_text = (split.get("personalityDescription") or "").strip() or description
        layout_text = (split.get("layoutDescription") or "").strip()
        layout_name = (split.get("layoutName") or "").strip()

        new_profile["description"] = personality_text
        updated_profiles.append(new_profile)

        if not layout_text or is_ai:
            continue

        # Prefer a stable id derived from the source profile when unique
        layout_id = f"layout-from-{profile_id}" if profile_id else f"layout-{len(layout_formats) + 1}"
        if not layout_name:
            layout_name = f"{profile_name} Layout".strip() if profile_name else "Layout Format"

        dedupe_key = (layout_name.lower(), layout_text.lower())
        if dedupe_key in seen_layout_keys:
            continue
        seen_layout_keys.add(dedupe_key)

        layout_formats.append(
            {
                "id": layout_id,
                "name": layout_name,
                "description": layout_text,
            }
        )

    return updated_profiles, layout_formats


def user_already_migrated(app_settings: dict) -> bool:
    """True when layoutFormats already has at least one entry."""
    if not isinstance(app_settings, dict):
        return False
    formats = app_settings.get("layoutFormats")
    return isinstance(formats, list) and len(formats) > 0


def migrate_user_document(
    user_doc: dict,
    *,
    split_fn: Callable[[str], Dict[str, str]],
) -> Optional[Dict[str, Any]]:
    """
    Return Mongo $set fields for a user, or None if no update needed.
    """
    prefs = user_doc.get("preferences") if isinstance(user_doc, dict) else None
    if not isinstance(prefs, dict):
        return None
    app_settings = prefs.get("appSettings")
    if not isinstance(app_settings, dict):
        return None
    if user_already_migrated(app_settings):
        return None

    profiles = app_settings.get("personalityProfiles")
    if not isinstance(profiles, list) or len(profiles) == 0:
        return None

    updated_profiles, layout_formats = apply_split_to_profiles(
        profiles,
        split_fn=split_fn,
        existing_layout_formats=app_settings.get("layoutFormats"),
    )

    # Always write updated personality descriptions; write layoutFormats even if empty
    # so idempotent skip works next run only when non-empty (plan: skip non-empty).
    # If no layout content was found, leave layoutFormats absent/empty so a later
    # pass (or defaults) can still fill them — but still persist trimmed profiles.
    update: Dict[str, Any] = {
        "preferences.appSettings.personalityProfiles": updated_profiles,
    }
    if layout_formats:
        update["preferences.appSettings.layoutFormats"] = layout_formats
    return update
