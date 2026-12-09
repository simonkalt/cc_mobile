"""Decorative rules stay inside the page margins (CLG-328)."""

from io import BytesIO

from docx import Document

from app.services.cover_letter_service import (
    page_geometry_instruction_block,
    resolve_page_geometry,
)
from app.utils.docx_generator import build_docx_from_content, is_decorative_divider


def test_default_geometry_uses_letter_size_and_standard_margins():
    geometry = resolve_page_geometry(None, None)
    assert geometry["pageSize"] == {"width": 8.5, "height": 11.0}
    assert geometry["margins"] == {
        "top": 1.0,
        "right": 0.75,
        "bottom": 0.25,
        "left": 0.75,
    }
    assert geometry["usableWidthInches"] == 7.0


def test_request_print_properties_override_saved_settings():
    saved = {
        "preferences": {
            "appSettings": {
                "printProperties": {
                    "margins": {"top": 1, "right": 1, "bottom": 1, "left": 1},
                    "pageSize": {"width": 8.5, "height": 11},
                    "fontSize": 12,
                }
            }
        }
    }
    geometry = resolve_page_geometry(
        {
            "margins": {"top": 0.5, "right": 0.5, "bottom": 0.5, "left": 0.5},
            "pageSize": {"width": 8.5, "height": 11},
            "fontSize": 11,
        },
        saved,
    )
    assert geometry["margins"]["left"] == 0.5
    assert geometry["usableWidthInches"] == 7.5
    block = page_geometry_instruction_block(geometry)
    assert "8.5in wide" in block
    assert "left 0.5" in block
    assert "Usable line width: 7.5 inches" in block
    assert str(geometry["ruleCharBudget"]) in block


def test_saved_print_settings_used_when_request_omits_them():
    geometry = resolve_page_geometry(
        None,
        {
            "preferences": {
                "appSettings": {
                    "printProperties": {
                        "margins": {"top": 1, "right": 1.25, "bottom": 1, "left": 1.25},
                        "pageSize": {"width": 8.5, "height": 11},
                    }
                }
            }
        },
    )
    assert geometry["usableWidthInches"] == 6.0


def test_divider_detection_leaves_labeled_blanks_alone():
    assert is_decorative_divider("━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")
    assert is_decorative_divider("--------")
    assert not is_decorative_divider("Name: __________")
    assert not is_decorative_divider("---")
    assert not is_decorative_divider("See section 1 ---- details")


def test_divider_line_becomes_an_in_margin_border():
    rule = "━" * 40
    content = f"Hello\n\n{rule}\nName: __________\nBye"
    docx_bytes = build_docx_from_content(
        content,
        from_plain_text=True,
        print_properties={
            "margins": {"top": 1, "right": 0.75, "bottom": 0.25, "left": 0.75},
            "pageSize": {"width": 8.5, "height": 11},
            "fontSize": 11,
        },
    )
    document = Document(BytesIO(docx_bytes))
    texts = [paragraph.text for paragraph in document.paragraphs]
    assert rule not in "\n".join(texts)
    assert any("Name:" in text for text in texts)
    bordered = [
        paragraph
        for paragraph in document.paragraphs
        if "w:bottom" in paragraph._p.xml
    ]
    assert len(bordered) == 1
    assert bordered[0].text.strip() == ""
