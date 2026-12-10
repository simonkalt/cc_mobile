"""Balanced (Gemini) must not leave markdown asterisks in the letter."""
from app.utils.docx_generator import (
    _bold_italic_to_runs,
    _normalize_spaced_markdown_emphasis,
    _plain_line_to_runs,
)


def _joined(runs):
    return "".join(run.get("text") or "" for run in runs)


def test_nested_italic_around_bold_collapses():
    raw = "* **SIMON KALTGRAD** *"
    assert _normalize_spaced_markdown_emphasis(raw) == "**SIMON KALTGRAD**"
    text = _joined(_plain_line_to_runs(raw))
    assert "*" not in text
    assert "SIMON KALTGRAD" in text
    assert any(run.get("bold") for run in _plain_line_to_runs(raw))


def test_triple_emphasis_collapses_to_bold():
    assert _normalize_spaced_markdown_emphasis("***Vice President***") == "**Vice President**"


def test_heading_with_highlight_and_nested_stars():
    raw = "* [highlight]**APPLICATION: VICE PRESIDENT**[/highlight] *"
    text = _joined(_plain_line_to_runs(raw))
    assert "*" not in text
    assert "APPLICATION: VICE PRESIDENT" in text


def test_spaced_stars_still_become_bold():
    assert _normalize_spaced_markdown_emphasis("* * Company Name * *") == "**Company Name**"


def test_bold_italic_parser_does_not_leave_stars():
    runs = _bold_italic_to_runs(_normalize_spaced_markdown_emphasis("* **PROVEN VENUE** *"))
    assert "*" not in _joined(runs)
    assert any(run.get("bold") for run in runs)


def test_visible_preview_asterisks_are_stripped():
    raw = ". * SIMON KALTGRAD * *"
    text = _joined(_plain_line_to_runs(raw))
    assert "*" not in text
    assert "SIMON KALTGRAD" in text


def test_size_tagged_name_has_no_stars():
    raw = "[size:18pt]* **SIMON KALTGRAD** *[/size]"
    text = _joined(_plain_line_to_runs(raw))
    assert "*" not in text
    assert "SIMON KALTGRAD" in text
