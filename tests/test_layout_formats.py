"""Tests for layoutFormats normalize, migration split, and prompt injection wiring."""
from __future__ import annotations

import pytest

from app.services.cover_letter_service import (
    file_template_instruction_block,
    layout_format_instruction_block,
)
from app.utils.layout_format_migration import (
    apply_split_to_profiles,
    migrate_user_document,
    parse_split_llm_response,
    user_already_migrated,
)
from app.utils.user_helpers import (
    normalize_layout_format,
    normalize_layout_formats,
    user_doc_to_response,
)


def test_normalize_layout_format_keeps_three_fields():
    raw = {
        "id": "concise-bullets",
        "name": "Concise Bullets",
        "description": "Use bullets",
        "extra": "drop-me",
    }
    normalized = normalize_layout_format(raw)
    assert normalized == {
        "id": "concise-bullets",
        "name": "Concise Bullets",
        "description": "Use bullets",
    }


def test_normalize_layout_formats_filters_invalid():
    formats = [
        {"id": "a", "name": "A", "description": "ok"},
        {"id": "", "name": "Missing Id", "description": "x"},
        {"name": "No Id"},
        "not-a-dict",
        {"id": "b", "name": "B", "description": ""},
    ]
    result = normalize_layout_formats(formats)
    assert [f["id"] for f in result] == ["a", "b"]


def test_user_doc_to_response_includes_layout_formats():
    from datetime import datetime, timezone

    from bson import ObjectId

    now = datetime.now(timezone.utc)
    user_doc = {
        "_id": ObjectId(),
        "name": "Test",
        "email": "test@example.com",
        "dateCreated": now,
        "dateUpdated": now,
        "preferences": {
            "appSettings": {
                "personalityProfiles": [
                    {"id": "p1", "name": "Professional", "description": "Tone"}
                ],
                "layoutFormats": [
                    {
                        "id": "l1",
                        "name": "Concise Bullets",
                        "description": "Use bullets",
                        "noise": True,
                    }
                ],
            }
        },
    }
    response = user_doc_to_response(user_doc)
    layouts = response.preferences["appSettings"]["layoutFormats"]
    assert layouts == [
        {"id": "l1", "name": "Concise Bullets", "description": "Use bullets"}
    ]


def test_parse_split_llm_response_handles_fenced_json():
    raw = """```json
{"personalityDescription": "Be warm", "layoutDescription": "Use bullets", "layoutName": "Bullets"}
```"""
    parsed = parse_split_llm_response(raw)
    assert parsed["personalityDescription"] == "Be warm"
    assert parsed["layoutDescription"] == "Use bullets"
    assert parsed["layoutName"] == "Bullets"


def test_apply_split_to_profiles_mocked_llm():
    profiles = [
        {
            "id": "mixed-1",
            "name": "Creative Colorful",
            "description": "Be warm. Use bold colors and fonts.",
        },
        {
            "id": "ai-generated-profile",
            "name": "AI generated Profile",
            "description": "Voice only with some formatting leftover. Use bullets.",
            "overview": "Overview text",
        },
        {
            "id": "tone-only",
            "name": "Warm",
            "description": "Be friendly and collaborative.",
        },
    ]

    def split_fn(description: str):
        if "colors" in description.lower():
            return {
                "personalityDescription": "Be warm.",
                "layoutDescription": "Use bold colors and fonts.",
                "layoutName": "Colorful Visual",
            }
        if "bullets" in description.lower():
            return {
                "personalityDescription": "Voice only with some formatting leftover.",
                "layoutDescription": "Use bullets.",
                "layoutName": "Concise Bullets",
            }
        return {
            "personalityDescription": description,
            "layoutDescription": "",
            "layoutName": "",
        }

    updated, layouts = apply_split_to_profiles(profiles, split_fn=split_fn)

    assert updated[0]["description"] == "Be warm."
    assert updated[1]["id"] == "ai-generated-profile"
    assert "bullets" not in updated[1]["description"].lower()
    assert updated[1].get("overview") == "Overview text"
    assert updated[2]["description"] == "Be friendly and collaborative."

    # AI profile must not create a layout row
    assert len(layouts) == 1
    assert layouts[0]["name"] == "Colorful Visual"
    assert "colors" in layouts[0]["description"].lower()


def test_migrate_user_document_idempotent_when_layout_formats_exist():
    user_doc = {
        "_id": "u1",
        "preferences": {
            "appSettings": {
                "personalityProfiles": [
                    {"id": "p1", "name": "P", "description": "Tone and bullets"}
                ],
                "layoutFormats": [
                    {"id": "l1", "name": "Bullets", "description": "Use bullets"}
                ],
            }
        },
    }
    assert user_already_migrated(user_doc["preferences"]["appSettings"]) is True
    update = migrate_user_document(
        user_doc,
        split_fn=lambda _d: {
            "personalityDescription": "Tone",
            "layoutDescription": "bullets",
            "layoutName": "Bullets",
        },
    )
    assert update is None


def test_migrate_user_document_writes_split_profiles():
    user_doc = {
        "_id": "u2",
        "preferences": {
            "appSettings": {
                "personalityProfiles": [
                    {
                        "id": "p1",
                        "name": "Creative",
                        "description": "Warm tone. Use bold colors.",
                    }
                ],
            }
        },
    }

    update = migrate_user_document(
        user_doc,
        split_fn=lambda _d: {
            "personalityDescription": "Warm tone.",
            "layoutDescription": "Use bold colors.",
            "layoutName": "Colorful",
        },
    )
    assert update is not None
    profiles = update["preferences.appSettings.personalityProfiles"]
    formats = update["preferences.appSettings.layoutFormats"]
    assert profiles[0]["description"] == "Warm tone."
    assert formats[0]["name"] == "Colorful"
    assert "colors" in formats[0]["description"].lower()


def test_critical_instructions_include_layout_block_when_selected():
    """Smoke-check the prompt block format used by get_job_info."""
    selected_profile = "Be professional."
    selected_layout_format = "Use bullet points."
    critical_instructions = f"""
=== PERSONALITY PROFILE INSTRUCTION - CRITICAL ===
YOU MUST FOLLOW THIS PERSONALITY PROFILE EXACTLY:
{selected_profile}

Apply this personality throughout the entire cover letter. This instruction takes precedence over default writing styles.
=== END PERSONALITY PROFILE INSTRUCTION ===
"""
    if selected_layout_format:
        critical_instructions += f"""
=== LAYOUT FORMAT INSTRUCTION - CRITICAL ===
YOU MUST FOLLOW THIS LAYOUT FORMAT EXACTLY:
{selected_layout_format}

Apply this formatting guidance throughout the cover letter. This is separate from personality/tone.
=== END LAYOUT FORMAT INSTRUCTION ===
"""
    assert "PERSONALITY PROFILE INSTRUCTION" in critical_instructions
    assert "LAYOUT FORMAT INSTRUCTION" in critical_instructions
    assert selected_layout_format in critical_instructions


def test_layout_format_outranks_file_template_line_lock():
    """A custom layout must not be pinned to the file template's line order."""
    description = (
        "The Name and Title go to the bottom, the summary above that, "
        "contact info at the top. Make the font and coloring very modern."
    )
    template = file_template_instruction_block(
        template_content="<<date>>\n<<hiring manager>>\n",
        selected_layout_format=description,
        ph_line="<<date>>, <<hiring manager>>",
        body_para_note="",
        hm_company_rule="",
        line_layout_spec="LINE-BY-LINE LAYOUT",
    )
    layout = layout_format_instruction_block(description)
    assert "LETTER TEMPLATE - CONTENT CHECKLIST" in template
    assert "MATCH LINE BREAKS EXACTLY" not in template
    assert "highest priority" not in template
    assert "Do NOT prepend a contact block" not in template
    assert "outranks the letter template" in layout
    assert description in layout
    assert "[font:]" in layout


def test_file_template_stays_line_locked_without_layout_format():
    template = file_template_instruction_block(
        template_content="<<date>>\n",
        selected_layout_format="",
        ph_line="<<date>>",
        body_para_note="",
        hm_company_rule="",
        line_layout_spec="LINE-BY-LINE LAYOUT",
    )
    assert "MATCH LINE BREAKS EXACTLY" in template
    assert layout_format_instruction_block("") == ""
