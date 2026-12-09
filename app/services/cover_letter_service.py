"""
Cover letter generation service
"""

import os
import json
import datetime
import base64
import logging
import re
import hashlib
import time
from datetime import timedelta
from typing import Any, Dict, List, Optional

from fastapi import HTTPException, status  # type: ignore[import-untyped]
from dotenv import dotenv_values

# Try to import colorama for better color support in WSL/Windows
try:
    import colorama  # type: ignore[import-untyped]

    colorama.init(autoreset=True)
    COLORAMA_AVAILABLE = True
except ImportError:
    COLORAMA_AVAILABLE = False

from app.core.config import settings
from app.models.user import UserResponse
from app.utils.html_normalizer import (
    html_p_to_br,
    normalize_br_variants,
    double_break_after_groups,
)
from app.utils.template_loader import (
    coalesce_letter_template_app_settings,
    letter_template_cache_stamp,
    manual_letter_template_selection_active,
    merge_request_letter_template_prefs,
    resolve_cover_letter_template_for_generation,
    use_file_template_in_prompt,
)
from app.utils.pdf_utils import read_pdf_from_bytes, read_pdf_file
from app.utils.s3_utils import download_pdf_from_s3, S3_AVAILABLE
from app.utils.redis_utils import get_redis_client
from app.utils.generation_timing import GenerationTiming
from app.utils.template_plain_text_spacing import finalize_plain_text_for_docx
# from app.utils.docx_generator import insert_line_breaks_in_long_paragraphs
from app.utils.llm_utils import (
    load_system_prompt,
    normalize_llm_name,
)
from app.utils.llm_letter_json import (
    parse_llm_response_json,
    strip_leaked_json_wrapper,
)
from app.utils.llm_token_limits import (
    max_output_tokens_for_model,
    resolve_openai_model,
    uses_openai_max_completion_tokens,
    writing_controls_for_model,
)
from app.utils.grok_client import (
    GROK_MODEL_ID,
    grok_chat_completions,
    is_grok_model,
    resolve_grok_api_key_from_dotenv,
)
from app.utils.openrouter_client import (
    canonicalize_app_model,
    openrouter_chat,
    openrouter_configured,
    use_openrouter,
)
from app.services.user_service import (
    get_user_by_id,
    get_user_by_email,
    increment_llm_usage_count,
    decrement_generation_credits,
)

logger = logging.getLogger(__name__)

# Cache TTLs (seconds)
_RESUME_CACHE_TTL_SECONDS = 30 * 60
_RESULT_CACHE_TTL_SECONDS = 10 * 60
_USER_PROFILE_CACHE_TTL_SECONDS = 5 * 60

# Local fallback caches when Redis is unavailable
_local_resume_cache: Dict[str, tuple[float, str]] = {}
_local_result_cache: Dict[str, tuple[float, Dict[str, Any]]] = {}
_local_user_profile_cache: Dict[str, tuple[float, Dict[str, Any]]] = {}


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _redis_get_text(key: str) -> Optional[str]:
    try:
        client = get_redis_client()
        raw = client.get(key)
        return raw if isinstance(raw, str) else None
    except Exception:
        return None


def _redis_set_text(key: str, value: str, ttl_seconds: int) -> None:
    try:
        client = get_redis_client()
        client.setex(key, timedelta(seconds=ttl_seconds), value)
    except Exception:
        return


def _redis_get_json(key: str) -> Optional[Dict[str, Any]]:
    try:
        client = get_redis_client()
        raw = client.get(key)
        if not raw:
            return None
        return json.loads(raw)
    except Exception:
        return None


def _redis_set_json(key: str, value: Dict[str, Any], ttl_seconds: int) -> None:
    try:
        client = get_redis_client()
        client.setex(key, timedelta(seconds=ttl_seconds), json.dumps(value, default=str))
    except Exception:
        return


def _redis_delete(key: str) -> None:
    try:
        client = get_redis_client()
        client.delete(key)
    except Exception:
        return


def _local_get_text(cache: Dict[str, tuple[float, str]], key: str) -> Optional[str]:
    item = cache.get(key)
    if not item:
        return None
    expires_at, value = item
    if expires_at <= time.time():
        cache.pop(key, None)
        return None
    return value


def _local_set_text(cache: Dict[str, tuple[float, str]], key: str, value: str, ttl_seconds: int) -> None:
    cache[key] = (time.time() + ttl_seconds, value)


def _local_get_json(
    cache: Dict[str, tuple[float, Dict[str, Any]]], key: str
) -> Optional[Dict[str, Any]]:
    item = cache.get(key)
    if not item:
        return None
    expires_at, value = item
    if expires_at <= time.time():
        cache.pop(key, None)
        return None
    return dict(value)


def _local_set_json(
    cache: Dict[str, tuple[float, Dict[str, Any]]], key: str, value: Dict[str, Any], ttl_seconds: int
) -> None:
    cache[key] = (time.time() + ttl_seconds, dict(value))


def _user_to_cache_payload(user: Optional[UserResponse]) -> Optional[Dict[str, Any]]:
    if not user:
        return None
    return {
        "id": user.id,
        "email": user.email,
        "dateUpdated": user.dateUpdated.isoformat() if user.dateUpdated else "",
        "preferences": user.preferences if isinstance(user.preferences, dict) else {},
    }


def _resolve_user_profile_cache_key(user_id: Optional[str], user_email: Optional[str]) -> Optional[str]:
    if user_id:
        return f"cover_letter:user_profile:id:{user_id}"
    if user_email:
        return f"cover_letter:user_profile:email:{user_email.lower()}"
    return None


def _get_cached_user_profile(
    *, user_id: Optional[str], user_email: Optional[str]
) -> Optional[Dict[str, Any]]:
    if settings.DISABLE_COVER_LETTER_CACHING:
        return None
    key = _resolve_user_profile_cache_key(user_id, user_email)
    if not key:
        return None
    redis_key = f"cache:{key}"
    cached = _redis_get_json(redis_key)
    if cached:
        return cached
    cached_local = _local_get_json(_local_user_profile_cache, key)
    if cached_local:
        return cached_local
    return None


def invalidate_user_profile_cache(
    *, user_id: Optional[str] = None, user_email: Optional[str] = None
) -> None:
    """Drop the cached user profile so a new personality profile is visible immediately."""
    keys = []
    if user_id:
        keys.append(_resolve_user_profile_cache_key(user_id, None))
    if user_email:
        keys.append(_resolve_user_profile_cache_key(None, user_email))
    for key in keys:
        if not key:
            continue
        _redis_delete(f"cache:{key}")
        _local_user_profile_cache.pop(key, None)


def _set_cached_user_profile(
    *, user_id: Optional[str], user_email: Optional[str], payload: Dict[str, Any]
) -> None:
    if settings.DISABLE_COVER_LETTER_CACHING:
        return
    key = _resolve_user_profile_cache_key(user_id, user_email)
    if not key:
        return
    redis_key = f"cache:{key}"
    _redis_set_json(redis_key, payload, _USER_PROFILE_CACHE_TTL_SECONDS)
    _local_set_json(_local_user_profile_cache, key, payload, _USER_PROFILE_CACHE_TTL_SECONDS)


def _build_resume_cache_key(user_id: Optional[str], resume: str, is_plain_text: bool) -> str:
    source = "text" if is_plain_text else "file"
    return f"cover_letter:resume:{source}:{user_id or 'anon'}:{_sha256_text(resume or '')}"


def _get_cached_resume_text(cache_key: str) -> Optional[str]:
    if settings.DISABLE_COVER_LETTER_CACHING:
        return None
    redis_key = f"cache:{cache_key}"
    cached = _redis_get_text(redis_key)
    if cached:
        return cached
    return _local_get_text(_local_resume_cache, cache_key)


def _set_cached_resume_text(cache_key: str, value: str) -> None:
    if settings.DISABLE_COVER_LETTER_CACHING:
        return
    redis_key = f"cache:{cache_key}"
    _redis_set_text(redis_key, value, _RESUME_CACHE_TTL_SECONDS)
    _local_set_text(_local_resume_cache, cache_key, value, _RESUME_CACHE_TTL_SECONDS)


def _merge_fresh_letter_template_prefs(
    user_ctx: Dict[str, Any], fresh_user: UserResponse
) -> None:
    """Overlay DB values so Redis user-profile cache cannot stale layout prefs."""
    fp = fresh_user.preferences if isinstance(fresh_user.preferences, dict) else {}
    fa = fp.get("appSettings")
    if not isinstance(fa, dict):
        return
    prefs = user_ctx.setdefault("preferences", {})
    if not isinstance(prefs, dict):
        user_ctx["preferences"] = {}
        prefs = user_ctx["preferences"]
    app = prefs.setdefault("appSettings", {})
    if not isinstance(app, dict):
        prefs["appSettings"] = {}
        app = prefs["appSettings"]
    for key in ("letterTemplateAutoPick", "letterTemplateSelection"):
        if key in fa:
            app[key] = fa[key]


def _template_preference_cache_fragment(user_ctx: Optional[Dict[str, Any]]) -> str:
    """Stable string so result cache differentiates manual vs profile-based template."""
    if not isinstance(user_ctx, dict):
        return "auto"
    prefs = user_ctx.get("preferences")
    if not isinstance(prefs, dict):
        return "auto"
    app = prefs.get("appSettings")
    if not isinstance(app, dict):
        return "auto"
    return letter_template_cache_stamp(app)


def _ordered_unique_placeholders_from_template(template_content: str) -> list[str]:
    """<<tokens>> in file order (unique). Drives LLM instructions so we do not ask for unused fields."""
    found = re.findall(r"<<([^>]+)>>", template_content)
    seen: set[str] = set()
    out: list[str] = []
    for raw in found:
        t = raw.strip()
        if t and t not in seen:
            seen.add(t)
            out.append(t)
    return out


def _build_template_line_layout_spec(template_content: str) -> str:
    """Annotated line-by-line description of the template for the LLM."""
    text = (template_content or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    if not lines:
        return ""
    parts: list[str] = []
    parts.append(f"LINE-BY-LINE LAYOUT ({len(lines)} lines total, blank lines count as lines):")
    line_no = 1
    i = 0
    n = len(lines)
    while i < n:
        if lines[i].strip() == "":
            j = i
            while j < n and lines[j].strip() == "":
                j += 1
            run_len = j - i
            if run_len == 1:
                parts.append(f"- Line {line_no}: [1 blank line]")
            else:
                parts.append(
                    f"- Lines {line_no}\u2013{line_no + run_len - 1}: "
                    f"[{run_len} blank lines]"
                )
            line_no += run_len
            i = j
        else:
            seg = lines[i][:120]
            if len(lines[i]) > 120:
                seg += "\u2026"
            parts.append(f"- Line {line_no}: {seg!r}")
            line_no += 1
            i += 1
    parts.append(
        "Each line above is one line in your output, joined by \\n. "
        "Preserve every blank line exactly."
    )
    return "\n".join(parts)


_DEFAULT_PAGE_SIZE = {"width": 8.5, "height": 11.0}
_DEFAULT_MARGINS = {"top": 1.0, "right": 0.75, "bottom": 0.25, "left": 0.75}


def _positive_float(value: Any, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if number <= 0:
        return default
    return number


def resolve_page_geometry(
    print_properties: Optional[dict] = None,
    user_ctx: Optional[dict] = None,
) -> dict:
    """Paper size and margins for the letter prompt.

    Request print settings win, then the user's saved print settings, then
    US Letter with the app's default margins.
    """
    props = print_properties if isinstance(print_properties, dict) and print_properties else None
    if props is None and isinstance(user_ctx, dict):
        preferences = user_ctx.get("preferences")
        app_settings = (
            preferences.get("appSettings") if isinstance(preferences, dict) else None
        )
        saved = (
            app_settings.get("printProperties")
            if isinstance(app_settings, dict)
            else None
        )
        if isinstance(saved, dict) and saved:
            props = saved
    props = props or {}
    margins_in = props.get("margins") if isinstance(props.get("margins"), dict) else {}
    page_in = props.get("pageSize") if isinstance(props.get("pageSize"), dict) else {}
    margins = {
        side: _positive_float(margins_in.get(side), _DEFAULT_MARGINS[side])
        for side in ("top", "right", "bottom", "left")
    }
    page = {
        "width": _positive_float(page_in.get("width"), _DEFAULT_PAGE_SIZE["width"]),
        "height": _positive_float(page_in.get("height"), _DEFAULT_PAGE_SIZE["height"]),
    }
    font_size = _positive_float(props.get("fontSize"), 12.0)
    usable = page["width"] - margins["left"] - margins["right"]
    if usable < 1:
        usable = 1.0
    # A full-width rule glyph is about one em (the font size).
    char_budget = max(12, int(usable * 72 / font_size))
    return {
        "margins": margins,
        "pageSize": page,
        "fontSize": font_size,
        "usableWidthInches": round(usable, 2),
        "ruleCharBudget": char_budget,
    }


def page_geometry_instruction_block(geometry: dict) -> str:
    """Tell the model the text column so decorative rules do not cross the margins."""
    margins = geometry["margins"]
    page = geometry["pageSize"]
    return f"""
=== PAGE GEOMETRY - DECORATIVE RULES MUST FIT ===
Paper size: {page["width"]}in wide by {page["height"]}in tall.
Margins in inches: top {margins["top"]}, right {margins["right"]}, bottom {margins["bottom"]}, left {margins["left"]}.
Usable line width: {geometry["usableWidthInches"]} inches.
Body font size is about {geometry["fontSize"]}pt. A decorative rule (a line of ━, ─, ═, —, -, _, =, *, or similar characters) must stay on ONE line inside that width. Use at most {geometry["ruleCharBudget"]} of those characters. Do not emit a rule that runs into the margins or wraps onto a second line. A short rule is better than a full-width character line. This limit overrides a layout format that asks for a longer divider.
=== END PAGE GEOMETRY ===
"""


def layout_format_instruction_block(selected_layout_format: str) -> str:
    """Layout format prompt. Empty when the user did not pick one.

    Placed after the letter template so section order and visual style win
    over a file template's line-for-line rules.
    """
    text = (selected_layout_format or "").strip()
    if not text:
        return ""
    return f"""
=== LAYOUT FORMAT INSTRUCTION - CRITICAL ===
YOU MUST FOLLOW THIS LAYOUT FORMAT EXACTLY. It outranks the letter template's line order and the default letter shape:
{text}

This is separate from personality/tone. Put each section where this format says it goes. If it asks for a modern or non-standard look, apply that with [font:], [size:], and [color:] tags so the document looks different, not only the wording.
=== END LAYOUT FORMAT INSTRUCTION ===
"""


def file_template_instruction_block(
    *,
    template_content: str,
    selected_layout_format: str,
    ph_line: str,
    body_para_note: str,
    hm_company_rule: str,
    line_layout_spec: str,
) -> str:
    """File-template prompt. A selected layout format turns it into a content checklist."""
    if (selected_layout_format or "").strip():
        return f"""
=== LETTER TEMPLATE - CONTENT CHECKLIST ===
A letter template is also selected. Treat it as the set of facts and sections to cover, not as a fixed line order.

The LAYOUT FORMAT INSTRUCTION controls section order, placement, fonts, sizes, and colors. When it disagrees with this template, follow the layout format. Move the name, title, summary, or contact block if the layout format says so, even when this file shows them somewhere else. Do not fall back to a standard date / addressee / Re: / body / close skeleton when the layout format asks for a different arrangement.

Still include these content slots, reordered and restyled to match the layout format: {ph_line}.{body_para_note}{hm_company_rule}

Reference template (content only):
---
{template_content}
---
=== END LETTER TEMPLATE ===
"""
    return f"""
=== TEMPLATE STRUCTURE - MATCH LINE BREAKS EXACTLY ===
Your "content" output MUST follow this template line-for-line so vertical layout matches the file.

LAYOUT OVERRIDES (highest priority):
- Do NOT add sender phone, email, street address, or city/state/zip lines unless the template below contains <<placeholders>> for those fields on their own lines.
- Do NOT prepend a contact block or letterhead above the first line of the template.
- Replace only placeholders that appear in the template; the JSON input may include address/phone for use inside body text if relevant, but not for extra header lines.

RULES:
- Your "content" output must reproduce this template line-for-line.
- Replace <<placeholders>> with real data; keep every blank line exactly as shown.
- Do not collapse, add, or remove blank lines.
- For <<body paragraphs>>: write two or three short paragraphs separated by single blank lines. Do not put the whole body in one paragraph.{hm_company_rule}

{line_layout_spec}

TEMPLATE (copy its structure; replace placeholders with real data):
---
{template_content}
---

Placeholders present in this template (replace with resume/job data): {ph_line}.{body_para_note}
=== END TEMPLATE STRUCTURE ===
"""


def _build_result_cache_key(payload: Dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=True)
    return f"cover_letter:result:{_sha256_text(canonical)}"


def _get_cached_result(cache_key: str) -> Optional[Dict[str, Any]]:
    if settings.DISABLE_COVER_LETTER_CACHING:
        return None
    redis_key = f"cache:{cache_key}"
    cached = _redis_get_json(redis_key)
    if cached:
        if _is_error_result(cached):
            _redis_delete(redis_key)
            return None
        return cached
    cached_local = _local_get_json(_local_result_cache, cache_key)
    if cached_local and _is_error_result(cached_local):
        _local_result_cache.pop(cache_key, None)
        return None
    return cached_local


def _set_cached_result(cache_key: str, value: Dict[str, Any]) -> None:
    if settings.DISABLE_COVER_LETTER_CACHING:
        return
    if _is_error_result(value):
        return
    redis_key = f"cache:{cache_key}"
    _redis_set_json(redis_key, value, _RESULT_CACHE_TTL_SECONDS)
    _local_set_json(_local_result_cache, cache_key, value, _RESULT_CACHE_TTL_SECONDS)


def _is_error_result(payload: Dict[str, Any]) -> bool:
    if not isinstance(payload, dict):
        return False
    text = payload.get("content")
    if isinstance(text, str) and text.strip().lower().startswith("error:"):
        return True
    return False


def _merge_last_personality_into_user_ctx(
    user_ctx: Dict[str, Any],
    *,
    profile_id: str,
    tone_display: str,
) -> None:
    """Keep in-memory user_ctx aligned with DB after persisting last personality (tone)."""
    prefs = user_ctx.setdefault("preferences", {})
    if not isinstance(prefs, dict):
        return
    app = prefs.setdefault("appSettings", {})
    if isinstance(app, dict):
        app["last_personality_profile_used"] = profile_id
    fd = prefs.setdefault("formDefaults", {})
    if isinstance(fd, dict) and tone_display:
        fd["tone"] = tone_display


def _merge_last_layout_format_into_user_ctx(
    user_ctx: Dict[str, Any],
    *,
    layout_id: str,
    layout_display: str,
) -> None:
    """Keep in-memory user_ctx aligned with DB after persisting last layout format."""
    prefs = user_ctx.setdefault("preferences", {})
    if not isinstance(prefs, dict):
        return
    app = prefs.setdefault("appSettings", {})
    if isinstance(app, dict):
        app["last_layout_format_used"] = layout_id
    fd = prefs.setdefault("formDefaults", {})
    if isinstance(fd, dict) and layout_display:
        fd["layoutFormat"] = layout_display


def _record_generation_usage(
    *,
    user_id: Optional[str],
    user_email: Optional[str],
    user_ctx: Optional[Dict[str, Any]],
    llm: str,
    matched_profile_id: str = "",
    matched_profile_display_name: str = "",
    matched_layout_format_id: str = "",
    matched_layout_format_display_name: str = "",
) -> None:
    usage_user_id = user_id or (user_ctx.get("id") if isinstance(user_ctx, dict) else None)
    if not usage_user_id and user_email:
        try:
            user = get_user_by_email(user_email)
            usage_user_id = user.id
        except Exception as e:
            logger.warning(f"Failed to resolve user by email for usage tracking: {e}")
            return
    if not usage_user_id:
        return

    normalized_llm = normalize_llm_name(llm)
    pid = (matched_profile_id or "").strip()
    disp = (matched_profile_display_name or "").strip()
    layout_id = (matched_layout_format_id or "").strip()
    layout_disp = (matched_layout_format_display_name or "").strip()
    ok = False
    try:
        ok = increment_llm_usage_count(
            usage_user_id,
            normalized_llm,
            last_personality_profile_id=pid or None,
            last_personality_tone_display=disp or None,
            last_layout_format_id=layout_id or None,
            last_layout_format_display=layout_disp or None,
        )
        if ok:
            logger.info(
                "Incremented LLM usage count for %s (user_id: %s)",
                normalized_llm,
                usage_user_id,
            )
        else:
            logger.warning(
                "increment_llm_usage_count returned false for %s (user_id: %s)",
                normalized_llm,
                usage_user_id,
            )
    except Exception as e:
        logger.warning(f"Failed to increment LLM usage count: {e}")

    if ok and isinstance(user_ctx, dict):
        prefs = user_ctx.setdefault("preferences", {})
        if isinstance(prefs, dict):
            app = prefs.setdefault("appSettings", {})
            if isinstance(app, dict):
                app["selectedModel"] = normalized_llm
        user_ctx["last_llm_used"] = normalized_llm
        if pid:
            _merge_last_personality_into_user_ctx(
                user_ctx,
                profile_id=pid,
                tone_display=disp,
            )
        if layout_id:
            _merge_last_layout_format_into_user_ctx(
                user_ctx,
                layout_id=layout_id,
                layout_display=layout_disp,
            )
        _set_cached_user_profile(
            user_id=user_id,
            user_email=user_email,
            payload=user_ctx,
        )

    try:
        decrement_generation_credits(usage_user_id)
        logger.info(f"Decremented generation credits for user {usage_user_id} (if applicable)")
    except Exception as e:
        logger.warning(f"Failed to decrement generation credits: {e}")


def _resolve_xai_api_key() -> Optional[str]:
    key = (settings.XAI_API_KEY or "").strip()
    if key:
        return key
    return resolve_grok_api_key_from_dotenv()


def _write_llm_prompt_log(
    llm: str,
    *,
    full_text: Optional[str] = None,
    messages: Optional[list] = None,
    system: Optional[str] = None,
    user_content_list: Optional[list] = None,
) -> None:
    """
    Write the exact payload sent to the LLM to tmp/llm_prompt_sent.txt for manual analysis
    (e.g. to debug line-break behavior). Overwrites on each generation.
    """
    try:
        _service_dir = os.path.dirname(os.path.abspath(__file__))
        _project_root = os.path.normpath(os.path.join(_service_dir, "..", ".."))
        _tmp_dir = os.path.join(_project_root, "tmp")
        os.makedirs(_tmp_dir, exist_ok=True)
        _path = os.path.join(_tmp_dir, "llm_prompt_sent.txt")
        ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        lines = [
            "=" * 80,
            f"LLM: {llm}",
            f"Timestamp: {ts}",
            "=" * 80,
            "",
        ]
        if full_text is not None:
            lines.append("--- FULL MESSAGE SENT (e.g. Gemini) ---")
            lines.append("")
            lines.append(full_text)
        elif messages is not None:
            lines.append("--- MESSAGES SENT (e.g. OpenAI/Grok/Llama) ---")
            for i, m in enumerate(messages, 1):
                role = m.get("role", "?")
                content = m.get("content", "")
                lines.append("")
                lines.append(f"--- Message {i} (role={role}) ---")
                lines.append(content)
        elif system is not None and user_content_list is not None:
            lines.append("--- SYSTEM (Claude) ---")
            lines.append("")
            lines.append(system)
            lines.append("")
            lines.append("--- USER CONTENT (Claude) ---")
            for i, block in enumerate(user_content_list, 1):
                text = block.get("text", "") if isinstance(block, dict) else str(block)
                lines.append("")
                lines.append(f"--- Block {i} ---")
                lines.append(text)
        lines.append("")
        lines.append("=" * 80)
        with open(_path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        logger.info("Wrote exact LLM prompt to %s for analysis", _path)
    except Exception as e:
        logger.warning("Could not write LLM prompt log: %s", e)


def _log_prompt_length(
    llm: str,
    *,
    full_text: Optional[str] = None,
    messages: Optional[list] = None,
    system: Optional[str] = None,
    user_content_list: Optional[list] = None,
) -> None:
    """
    Log prompt size for latency tuning.
    Uses character count as a provider-agnostic prompt size signal.
    """
    try:
        if full_text is not None:
            chars = len(full_text)
            logger.info("LLM prompt length (%s): %s chars [full_text]", llm, chars)
            return

        if messages is not None:
            chars = 0
            count = 0
            for m in messages:
                content = m.get("content", "") if isinstance(m, dict) else ""
                if isinstance(content, str):
                    chars += len(content)
                    count += 1
            logger.info(
                "LLM prompt length (%s): %s chars across %s message content block(s)",
                llm,
                chars,
                count,
            )
            return

        if system is not None and user_content_list is not None:
            chars = len(system or "")
            blocks = 0
            for block in user_content_list:
                text = block.get("text", "") if isinstance(block, dict) else str(block)
                chars += len(text or "")
                blocks += 1
            logger.info(
                "LLM prompt length (%s): %s chars [system + %s user block(s)]",
                llm,
                chars,
                blocks,
            )
    except Exception as e:
        logger.debug("Could not log prompt length for %s: %s", llm, e)


def _write_additional_instructions_debug(
    additional_instructions: Optional[str],
    letter_content: Optional[str],
) -> None:
    """
    Write tmp/debug_additional_instructions.txt to trace where additional instructions
    (e.g. 'Make my name huge') were lost: prompt, LLM response, or our pipeline.
    """
    try:
        _service_dir = os.path.dirname(os.path.abspath(__file__))
        _project_root = os.path.normpath(os.path.join(_service_dir, "..", ".."))
        _tmp_dir = os.path.join(_project_root, "tmp")
        os.makedirs(_tmp_dir, exist_ok=True)
        _path = os.path.join(_tmp_dir, "debug_additional_instructions.txt")
        content = letter_content or ""
        has_style_tags = (
            "[size:" in content
            or "[font:" in content
            or "[color:" in content
            or "[highlight" in content
        )
        lines = [
            "=== Additional instructions trace (docx-only flow) ===",
            "",
            "1. ADDITIONAL_INSTRUCTIONS (raw from request):",
            repr(additional_instructions or ""),
            "   (If empty: request did not send additional_instructions; check frontend/API payload.)",
            "",
            "2. CONTENT_CONTAINS_STYLE_TAGS (did LLM add [size:], [font:], [color:], [highlight]?):",
            str(has_style_tags),
            "",
            "3. CONTENT_PREVIEW (first 1200 chars of content used for docx):",
            repr(content[:1200]) if content else "(empty)",
            "",
            "4. WHERE IT CAN FAIL:",
            "   A) Not in prompt -> See tmp/llm_prompt_sent.txt, search for 'ADDITIONAL INSTRUCTIONS' or your note.",
            "   B) LLM ignored it -> See tmp/llm_response_received.txt, search for your name or [size: or [font: or [highlight.",
            "   C) Content has tags but docx does not -> Our pipeline (docx_generator) stripped or did not apply.",
            "   D) Content has no style tags -> LLM did not add the styling.",
            "",
        ]
        with open(_path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        logger.info("Wrote additional instructions debug trace to %s", _path)
    except Exception as e:
        logger.warning("Could not write debug_additional_instructions.txt: %s", e)


def _write_llm_response_log(llm: str, response_text: str) -> None:
    """
    Write the exact raw response from the LLM to tmp/llm_response_received.txt
    for manual analysis (e.g. to debug line-break behavior). Overwrites on each generation.
    """
    try:
        _service_dir = os.path.dirname(os.path.abspath(__file__))
        _project_root = os.path.normpath(os.path.join(_service_dir, "..", ".."))
        _tmp_dir = os.path.join(_project_root, "tmp")
        os.makedirs(_tmp_dir, exist_ok=True)
        _path = os.path.join(_tmp_dir, "llm_response_received.txt")
        ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with open(_path, "w", encoding="utf-8") as f:
            f.write("=" * 80 + "\n")
            f.write(f"LLM: {llm}\n")
            f.write(f"Timestamp: {ts}\n")
            f.write(f"Length: {len(response_text)} characters\n")
            f.write("=" * 80 + "\n\n")
            f.write(response_text)
            if response_text and not response_text.endswith("\n"):
                f.write("\n")
        logger.info("Wrote exact LLM response to %s for analysis", _path)
    except Exception as e:
        logger.warning("Could not write LLM response log: %s", e)


# Try to import LLM libraries
try:
    from openai import OpenAI

    OPENAI_AVAILABLE = True
except ImportError:
    OPENAI_AVAILABLE = False

try:
    import anthropic

    ANTHROPIC_AVAILABLE = True
except ImportError:
    ANTHROPIC_AVAILABLE = False

try:
    from google import genai

    GOOGLE_AVAILABLE = True
except ImportError:
    GOOGLE_AVAILABLE = False

try:
    import requests

    REQUESTS_AVAILABLE = True
except ImportError:
    REQUESTS_AVAILABLE = False

try:
    import ollama

    OLLAMA_AVAILABLE = True
except ImportError:
    OLLAMA_AVAILABLE = False

# Load system message
system_message = load_system_prompt()

# Model names - defaults, can be overridden by config
gpt_model = "gpt-5.5"
claude_model = "claude-sonnet-4-6"
claude_haiku_model = "claude-haiku-4-5"
ollama_model = "llama3.2"
xai_model = GROK_MODEL_ID

# Try to load GPT model from LLM config
try:
    from llm_config_endpoint import load_llm_config

    config = load_llm_config()
    gpt_model = config.get("internalModel", "gpt-5.5")
    logger.info(f"Loaded GPT model from config: {gpt_model}")
except Exception as e:
    logger.debug(f"Failed to load GPT model from config, using default: {e}")


def get_job_info(
    llm: str,
    date_input: str,
    company_name: str,
    hiring_manager: str,
    ad_source: str,
    resume: str,
    jd: str,
    additional_instructions: str,
    tone: str,
    address: str = "",
    phone_number: str = "",
    user_id: Optional[str] = None,
    user_email: Optional[str] = None,
    is_plain_text: bool = False,
    current_user: Optional[UserResponse] = None,
    timing: Optional[GenerationTiming] = None,
    letter_template_name: Optional[str] = None,
    letter_template_index: Optional[Any] = None,
    letter_template_auto_pick: Optional[bool] = None,
    reasoning_effort: Optional[str] = None,
    layout_format: Optional[str] = None,
    print_properties: Optional[dict] = None,
):
    """
    Generate cover letter based on job information using specified LLM.
    Returns a dictionary with 'markdown' and 'html' fields.

    Args:
        user_id: Optional user ID to access custom personality profiles
        user_email: Optional user email to access custom personality profiles
        is_plain_text: If True, skip all file processing (S3, local files, base64) and treat resume as plain text
        layout_format: Optional layout format name or id from user preferences
        print_properties: Optional margins, page size, and font from the request.
            Used to tell the model how wide a decorative rule may be.
    """
    # Reuse already-resolved authenticated user when available.
    if current_user:
        user_id = user_id or current_user.id
        user_email = user_email or current_user.email
    if timing:
        timing.checkpoint("service_start")

    # Get today's date if not provided
    today_date_iso = date_input if date_input else datetime.datetime.now().strftime("%Y-%m-%d")
    # Convert to long form (February 12, 2026) for LLM so it uses it directly; fallback to ISO if parse fails
    try:
        dt = datetime.datetime.strptime(today_date_iso, "%Y-%m-%d")
        today_date = dt.strftime("%B %d, %Y")
    except ValueError:
        today_date = today_date_iso

    # Check if resume is a file path, S3 key, or base64 data
    resume_cache_key = _build_resume_cache_key(user_id, resume, is_plain_text)
    resume_content = _get_cached_resume_text(resume_cache_key) or resume
    if resume_content != resume:
        logger.info("Resume cache hit for user %s", user_id or "anon")

    # If explicitly marked as plain text, skip all file processing
    if is_plain_text:
        logger.info("Resume marked as plain text, skipping file processing")
        resume_content = resume
    # First, check if it's base64 encoded data
    elif (
        resume and len(resume) > 100 and not resume.endswith(".pdf") and not resume.endswith(".PDF")
    ):
        try:
            # Try to decode as base64
            pdf_bytes = base64.b64decode(resume)
            # Verify it's a PDF by checking the header
            if pdf_bytes.startswith(b"%PDF"):
                logger.info("Detected base64 encoded PDF data, decoding...")
                resume_content = read_pdf_from_bytes(pdf_bytes)
                logger.info("Successfully decoded and extracted text from base64 PDF")
            else:
                # Not base64 PDF, treat as regular text
                logger.debug("Resume field appears to be text, not base64 PDF")
        except Exception as e:
            # Not base64, continue with other methods
            logger.debug(f"Resume field is not base64 encoded: {str(e)}")

    # If base64 decode didn't work, try S3 or local file paths
    # Skip if explicitly marked as plain text
    if resume_content == resume and resume and not is_plain_text:
        # Check if it looks like an S3 key (contains '/' - format: user_id/filename or just filename)
        # S3 keys from the client will be in format: user_id/filename.pdf
        is_s3_key = "/" in resume

        # Try S3 download if it looks like an S3 key or PDF filename
        if is_s3_key or resume.endswith(".pdf") or resume.endswith(".PDF"):
            # Try to download from S3 first
            if S3_AVAILABLE and settings.AWS_S3_BUCKET:
                # Require user_id for S3 operations - resumes are organized by user_id folders
                if not user_id:
                    logger.warning(
                        "user_id is required for S3 resume operations. Skipping S3 download."
                    )
                else:
                    try:
                        # Determine the S3 key
                        # If resume already contains user_id/, use it directly
                        if is_s3_key and resume.startswith(f"{user_id}/"):
                            s3_key = resume
                        elif is_s3_key:
                            # It's an S3 key but doesn't start with user_id/
                            # Check if it's already a full S3 key (starts with another user_id)
                            # If so, use it as-is; otherwise prepend user_id
                            parts = resume.split("/", 1)
                            if len(parts) == 2 and len(parts[0]) == 24:  # MongoDB ObjectId length
                                # Already has a user_id prefix, use as-is
                                s3_key = resume
                            else:
                                # Extract filename and prepend user_id
                                filename = os.path.basename(resume.replace("\\", "/"))
                                s3_key = f"{user_id}/{filename}"
                        else:
                            # Extract just the filename if path includes directory
                            filename = os.path.basename(resume.replace("\\", "/"))
                            # Construct S3 path organized by user_id: bucket/user_id/filename
                            s3_key = f"{user_id}/{filename}"

                        s3_path = f"s3://{settings.AWS_S3_BUCKET}/{s3_key}"

                        logger.info(f"Downloading PDF from S3: {s3_path}")
                        pdf_bytes = download_pdf_from_s3(s3_path)
                        resume_content = read_pdf_from_bytes(pdf_bytes)
                        logger.info("Successfully downloaded and extracted text from S3 PDF")
                    except Exception as e:
                        logger.warning(
                            f"Failed to download from S3: {str(e)}. Will try local file paths."
                        )
                        # Continue to try local paths

        # If S3 download failed or S3 not available, try local file paths as fallback
        # Skip local file check if resume is clearly an S3 key (has user_id prefix)
        if resume_content == resume:
            # Check if resume path looks like an S3 key (user_id/filename format)
            # MongoDB ObjectId is 24 characters, so check if first part is 24 chars
            parts = resume.split("/", 1)
            is_s3_key_format = len(parts) == 2 and len(parts[0]) == 24

            # Only try local paths if it doesn't look like an S3 key
            if not is_s3_key_format:
                # Get the current working directory
                cwd = os.getcwd()
                logger.info(f"Trying local file paths. Current working directory: {cwd}")

                # Build list of possible paths to try
                possible_paths = []

                # If it's already an absolute path, try it first
                if os.path.isabs(resume):
                    possible_paths.append(resume)
                else:
                    # If it contains path separators (like "PDF Resumes/file.pdf"), try it as-is first
                    if os.path.sep in resume or "/" in resume:
                        possible_paths.append(resume)
                        # Also try from current directory
                        possible_paths.append(os.path.join(cwd, resume))

                    # Try common locations
                    possible_paths.extend(
                        [
                            os.path.join(cwd, resume),
                            os.path.join(cwd, "PDF Resumes", os.path.basename(resume)),
                            os.path.join(cwd, "PDF Resumes", resume),
                            os.path.join(cwd, "resumes", os.path.basename(resume)),
                            os.path.join(cwd, "resumes", resume),
                            os.path.join(".", resume),
                            os.path.join(".", "PDF Resumes", os.path.basename(resume)),
                            os.path.join(".", "PDF Resumes", resume),
                        ]
                    )

                    # If the resume path already includes "PDF Resumes", try extracting just the filename
                    if "PDF Resumes" in resume or "pdf" in resume.lower():
                        filename = os.path.basename(resume)
                        possible_paths.extend(
                            [
                                os.path.join(cwd, "PDF Resumes", filename),
                                os.path.join(".", "PDF Resumes", filename),
                            ]
                        )

                # Try each path until we find one that exists
                found = False
                for path in possible_paths:
                    # Normalize the path
                    normalized_path = os.path.normpath(path)
                    logger.debug(f"Trying PDF path: {normalized_path}")
                    if os.path.exists(normalized_path) and os.path.isfile(normalized_path):
                        logger.info(f"Found PDF at: {normalized_path}, reading content")
                        resume_content = read_pdf_file(normalized_path)
                        found = True
                        break

                if not found:
                    logger.warning(
                        f"PDF file not found locally. Tried paths: {possible_paths[:5]}... (showing first 5)"
                    )

            # If we haven't successfully extracted content, return the original
            if resume_content == resume:
                if is_s3_key_format:
                    logger.warning(
                        f"Could not read PDF from S3 (path appears to be S3 key: {resume}). Using original resume string."
                    )
                else:
                    logger.warning(
                        f"Could not read PDF from S3 or local filesystem. Using original resume string."
                    )
                resume_content = resume

    if resume_content:
        _set_cached_resume_text(resume_cache_key, resume_content)
    if timing:
        timing.checkpoint("resume_processed")

    # Get personality profile from user's custom profiles (user_id or user_email required)
    selected_profile = None
    profile_source = "user_custom"
    user_ctx: Optional[Dict[str, Any]] = _user_to_cache_payload(current_user) if current_user else None
    user_ctx_from_profile_cache = False

    # Require user_id or user_email to access personality profiles
    if not user_id and not user_email:
        logger.warning("No user_id or user_email provided. Cannot retrieve personality profiles.")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="user_id or user_email is required to access personality profiles",
        )

    matched_profile_name = ""
    matched_profile_id = ""
    matched_layout_format_name = ""
    matched_layout_format_id = ""
    selected_layout_format = ""
    custom_layout_formats: list = []

    try:
        if not user_ctx:
            user_ctx = _get_cached_user_profile(user_id=user_id, user_email=user_email)
            if user_ctx:
                user_ctx_from_profile_cache = True

        if not user_ctx and user_id:
            try:
                user = get_user_by_id(user_id)
                user_ctx = _user_to_cache_payload(user)
            except HTTPException:
                raise
            except Exception as e:
                logger.error(f"Could not get user by ID {user_id}: {e}")
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"User not found: {str(e)}",
                )
        elif not user_ctx and user_email:
            try:
                user = get_user_by_email(user_email)
                user_ctx = _user_to_cache_payload(user)
            except HTTPException:
                raise
            except Exception as e:
                logger.error(f"Could not get user by email {user_email}: {e}")
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"User not found: {str(e)}",
                )

        if not user_ctx:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

        if user_ctx_from_profile_cache:
            merge_uid = user_ctx.get("id") if isinstance(user_ctx, dict) else None
            if merge_uid:
                try:
                    _merge_fresh_letter_template_prefs(
                        user_ctx, get_user_by_id(str(merge_uid))
                    )
                except Exception as merge_exc:
                    logger.warning(
                        "Could not refresh letter template prefs from DB: %s",
                        merge_exc,
                    )

        _set_cached_user_profile(user_id=user_id, user_email=user_email, payload=user_ctx)

        # Get user's custom personality profiles and layout formats
        # Note: user_doc_to_response already normalizes both arrays
        user_prefs = user_ctx.get("preferences") if isinstance(user_ctx, dict) else {}
        if isinstance(user_prefs, dict):
            app_settings = user_prefs.get("appSettings", {})
            if isinstance(app_settings, dict):
                custom_profiles = app_settings.get("personalityProfiles", [])
                # Ensure profiles are normalized (should already be normalized by user_doc_to_response, but double-check)
                if custom_profiles:
                    # Verify structure and filter out invalid profiles
                    normalized_profiles = []
                    for profile in custom_profiles:
                        if isinstance(profile, dict) and profile.get("id") and profile.get("name"):
                            # Extract only id, name, description
                            normalized_profiles.append(
                                {
                                    "id": profile.get("id", ""),
                                    "name": profile.get("name", ""),
                                    "description": profile.get("description", ""),
                                }
                            )
                    custom_profiles = normalized_profiles
                custom_layout_formats = app_settings.get("layoutFormats", [])
                if custom_layout_formats:
                    normalized_formats = []
                    for layout in custom_layout_formats:
                        if isinstance(layout, dict) and layout.get("id") and layout.get("name"):
                            normalized_formats.append(
                                {
                                    "id": layout.get("id", ""),
                                    "name": layout.get("name", ""),
                                    "description": layout.get("description", ""),
                                }
                            )
                    custom_layout_formats = normalized_formats
                else:
                    custom_layout_formats = []
            else:
                custom_profiles = []
                custom_layout_formats = []
        else:
            custom_profiles = []
            custom_layout_formats = []

        logger.info(
            f"User preferences retrieved. Custom profiles count: {len(custom_profiles) if isinstance(custom_profiles, list) else 0}"
        )
        logger.info(
            "User layout formats count: %s",
            len(custom_layout_formats) if isinstance(custom_layout_formats, list) else 0,
        )

        if not custom_profiles:
            logger.warning(f"No personality profiles found for user. Available profiles: []")
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="No personality profiles found for user. Please add personality profiles in your user preferences.",
            )

        logger.info(f"Found {len(custom_profiles)} custom personality profiles for user")
        # Try to find matching profile by name (case-insensitive) or ID
        # Normalize profiles to ensure structure is {"id", "name", "description"} only
        profile_found = False
        for profile in custom_profiles:
            if isinstance(profile, dict):
                # Normalize structure: extract only id, name, description
                profile_id = profile.get("id", "")
                profile_name = profile.get("name", "").lower()
                profile_desc = profile.get("description", "")

                # Match by name (case-insensitive) or ID
                if tone.lower() == profile_name or tone == profile_id:
                    selected_profile = profile_desc
                    matched_profile_name = profile.get("name", tone)
                    matched_profile_id = profile_id if profile_id else ""
                    logger.info(
                        f"Using custom personality profile: '{profile.get('name')}' (ID: {profile_id})"
                    )
                    logger.info(
                        f"Custom profile text ({len(selected_profile)} chars): {selected_profile}"
                    )
                    profile_found = True
                    break

        if not profile_found:
            # Normalize when getting available names
            available_names = [
                p.get("name", "Unknown")
                for p in custom_profiles
                if isinstance(p, dict) and p.get("name")
            ]
            logger.warning(
                f"Personality profile '{tone}' not found in user's profiles. Available profiles: {available_names}"
            )
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Personality profile '{tone}' not found. Available profiles: {available_names}",
            )

        # Resolve layout format when the user has any configured formats
        if custom_layout_formats:
            layout_key = (layout_format or "").strip()
            if not layout_key:
                # Fall back to last used / form default when request omits layoutFormat
                last_layout_id = (
                    app_settings.get("last_layout_format_used")
                    if isinstance(app_settings, dict)
                    else None
                )
                form_defaults = (
                    user_prefs.get("formDefaults") if isinstance(user_prefs, dict) else {}
                )
                form_layout = (
                    form_defaults.get("layoutFormat")
                    if isinstance(form_defaults, dict)
                    else None
                )
                layout_key = (last_layout_id or form_layout or "").strip()

            layout_found = False
            if layout_key:
                for layout in custom_layout_formats:
                    layout_id = layout.get("id", "")
                    layout_name = layout.get("name", "").lower()
                    if layout_key.lower() == layout_name or layout_key == layout_id:
                        selected_layout_format = layout.get("description", "")
                        matched_layout_format_name = layout.get("name", layout_key)
                        matched_layout_format_id = layout_id
                        layout_found = True
                        logger.info(
                            "Using layout format: '%s' (ID: %s)",
                            matched_layout_format_name,
                            layout_id,
                        )
                        break

            if not layout_found:
                available_layout_names = [
                    lf.get("name", "Unknown")
                    for lf in custom_layout_formats
                    if isinstance(lf, dict) and lf.get("name")
                ]
                if layout_key:
                    logger.warning(
                        "Layout format '%s' not found. Available: %s",
                        layout_key,
                        available_layout_names,
                    )
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail=(
                            f"Layout format '{layout_key}' not found. "
                            f"Available layout formats: {available_layout_names}"
                        ),
                    )
                # No key provided and no last-used match — use first format as soft default
                first_layout = custom_layout_formats[0]
                selected_layout_format = first_layout.get("description", "")
                matched_layout_format_name = first_layout.get("name", "")
                matched_layout_format_id = first_layout.get("id", "")
                logger.info(
                    "No layout format requested; defaulting to first: '%s'",
                    matched_layout_format_name,
                )
        else:
            logger.info(
                "No layout formats configured for user; skipping layout format instruction"
            )

    except HTTPException:
        # Re-raise HTTPException
        raise
    except Exception as e:
        logger.error(f"Error accessing user's custom personality profiles: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error retrieving personality profiles: {str(e)}",
        )

    if not selected_profile:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve personality profile",
        )

    logger.info(
        f"Personality profile source: {profile_source} (profile retrieved from user's database preferences)"
    )
    if timing:
        timing.checkpoint("personality_profile_loaded")

    # Build personality instruction - make it prominent and direct
    critical_instructions = f"""
=== PERSONALITY PROFILE INSTRUCTION - CRITICAL ===
YOU MUST FOLLOW THIS PERSONALITY PROFILE EXACTLY:
{selected_profile}

Apply this personality throughout the entire cover letter. This instruction takes precedence over default writing styles.
=== END PERSONALITY PROFILE INSTRUCTION ===
"""
    logger.info(
        f"Personality instruction prepared ({len(critical_instructions)} chars): {selected_profile[:100]}..."
    )
    if selected_layout_format:
        logger.info(
            "Layout format instruction prepared (%s chars): %s...",
            len(selected_layout_format),
            selected_layout_format[:100],
        )

    # Build template structure instruction - user-selected file vs profile→category→random
    template_instruction = ""
    resolved_template_for_layout: Optional[str] = None
    _prefs_for_template = (
        user_ctx.get("preferences") if isinstance(user_ctx, dict) else None
    )
    _app_for_template = (
        _prefs_for_template.get("appSettings")
        if isinstance(_prefs_for_template, dict)
        else None
    )
    if not isinstance(_app_for_template, dict):
        _app_for_template = {}
    _app_for_template = coalesce_letter_template_app_settings(_app_for_template)
    _app_for_template = merge_request_letter_template_prefs(
        _app_for_template,
        letter_template_name=letter_template_name,
        letter_template_index=letter_template_index,
        letter_template_auto_pick=letter_template_auto_pick,
    )
    logger.info(
        "Letter template prefs for this request: manual_active=%s letterTemplateAutoPick=%s "
        "letterTemplateSelection=%s request_name=%r request_index=%r",
        manual_letter_template_selection_active(_app_for_template),
        _app_for_template.get("letterTemplateAutoPick"),
        _app_for_template.get("letterTemplateSelection"),
        letter_template_name,
        letter_template_index,
    )
    _include_file_template = use_file_template_in_prompt(
        _app_for_template, settings.USE_TEMPLATE_IN_PROMPT
    )
    if _include_file_template:
        resolved_template_for_layout = resolve_cover_letter_template_for_generation(
            profile_name=matched_profile_name or tone,
            app_settings=_app_for_template,
        )
        if resolved_template_for_layout:
            ph = _ordered_unique_placeholders_from_template(resolved_template_for_layout)
            ph_line = (
                ", ".join(f"<<{t}>>" for t in ph)
                if ph
                else "(no <<placeholders>> detected — keep literal lines as-is)"
            )
            body_para_note = ""
            if any("body paragraph" in t.lower() for t in ph):
                if selected_layout_format:
                    body_para_note = (
                        " For <<body paragraphs>>: write two or three short paragraphs, never one block, "
                        "separated by a single blank line. Place that block where the layout format says the summary or body goes."
                    )
                else:
                    body_para_note = (
                        " For <<body paragraphs>> only: write two or three short paragraphs, never one block; "
                        "separate those paragraphs with a single blank line inside that slot. Do not add or "
                        "remove blank lines before/after that block relative to the template."
                    )
            hm_company_rule = ""
            if any("hiring manager" in t.lower() for t in ph) and any(
                "company name" in t.lower() for t in ph
            ):
                hm_company_rule = """
- <<hiring manager>> is only for a person's name (use JSON hiring_manager). If hiring_manager is empty or unknown, use one short generic addressee on that line only (e.g. Hiring Manager or Recruiting Team)—never the company name. <<company name>> is the only line for the employer's organization name; do not duplicate the company name on the hiring-manager line.
"""
            line_layout_spec = _build_template_line_layout_spec(resolved_template_for_layout)
            template_instruction = file_template_instruction_block(
                template_content=resolved_template_for_layout,
                selected_layout_format=selected_layout_format,
                ph_line=ph_line,
                body_para_note=body_para_note,
                hm_company_rule=hm_company_rule,
                line_layout_spec=line_layout_spec,
            )
            logger.info(
                "Template structure instruction added (use_file_template_in_prompt=True, "
                "USE_TEMPLATE_IN_PROMPT=%s)",
                settings.USE_TEMPLATE_IN_PROMPT,
            )
    if not template_instruction and not _include_file_template:
        logger.debug("Template omitted from prompt (no file template in use)")
    critical_instructions = critical_instructions + template_instruction

    docx_style_instruction = f"""
=== DOCX INLINE STYLE TAGS (CRITICAL) ===
Your JSON response still returns exactly one field: "content".
Do not put a closing quotation mark or }} at the end of the letter; those are JSON syntax around the content field, not part of the letter.
Inside "content", you MAY use ONLY these inline tags for run-level styling:
- [size:Npt]text[/size]        e.g. [size:14pt]Important Title[/size]
- [color:#RRGGBB]text[/color]  e.g. [color:#1f4e79]Company Name[/color]
- [font:Font Name]text[/font]  e.g. [font:Georgia]stylish text[/font]
- [highlight]text[/highlight] or [highlight:yellow]text[/highlight]

WHEN TO USE THESE TAGS:
1. If Additional Instructions explicitly ask for visual emphasis (color, size, font, highlighting), you MUST apply these tags to the exact target words.
2. If the "tone" / personality profile uses words like "colorful", "visually engaging", "bold colors", "creative", or asks for varied fonts/sizes, you SHOULD use these tags tastefully throughout the letter. For example:
   - Give the subject/Re: line a larger size and accent color
   - Highlight the company name or applicant name with a professional color
   - Use a subtle color on the opening paragraph
   Choose professional, complementary colors (#1f4e79 navy, #2e7d32 green, #6a1b9a purple, #c0392b red, etc.).
{"3. A layout format is set. If it asks for a modern, non-standard, or distinctive look, you MUST use [font:], [size:], and [color:] on the contact block, headings, and the name so the letter does not look like the default template." if selected_layout_format else ""}

CONTRAST AND LEGIBILITY (mandatory — letters print on white paper):
- NEVER use white, off-white, cream, pale yellow, or other light font colors (e.g. #fff, #ffffff, #fefefe, #ffffcc, #f5f5f5). Text must stay dark and readable.
- NEVER put light text on a light highlight. White (or pale) text on yellow highlight is forbidden and unreadable.
- [highlight] / [highlight:yellow] only tints the background. Keep highlighted text black or dark (omit [color] on those spans, or use a dark hex such as #000000 or #1a1a1a).
- If you use [color], pick dark, high-contrast colors against white or against any highlight. Do not invert to light-on-dark.

Do not describe style changes in prose -- encode them with the tags above.
{"If a layout format is set, follow it for section order and for fonts, sizes, and colors. Encode that look with the tags above instead of keeping the template's default styling." if selected_layout_format else "Keep all line breaks and template structure rules unchanged while adding tags."}
=== END DOCX INLINE STYLE TAGS ===
"""
    critical_instructions = critical_instructions + docx_style_instruction

    # Typography baseline: when user selects a non-default font, pass as baseline for body; LLM may vary for lists/tables
    user_preferences = user_ctx.get("preferences") if isinstance(user_ctx, dict) else {}
    if isinstance(user_preferences, dict) and user_preferences:
        app_settings = user_preferences.get("appSettings", {})
        if isinstance(app_settings, dict):
            print_props = app_settings.get("printProperties", {})
            if isinstance(print_props, dict) and print_props:
                use_default_fonts = print_props.get("useDefaultFonts", False)
                font_family = print_props.get("fontFamily", "Times New Roman")
                font_size = print_props.get("fontSize", 12)
                line_height = print_props.get("lineHeight", 1.6)
                is_default_font = (
                    font_family and str(font_family).strip().lower() == "default"
                )
                if not is_default_font and not use_default_fonts:
                    typography_instruction = f"""
=== TYPOGRAPHY BASELINE ===
Use font-family '{font_family}', font-size {font_size}pt, and line-height {line_height} as the baseline for main body text.
You may creatively vary font size, color, and style for lists, tables, headings, and key phrases using the DOCX inline style tags ([font:], [size:], [color:], [highlight]). Keep all text dark and high-contrast on white or on any highlight; never use white or light font colors (especially not on yellow highlight). The baseline applies to the main letter content; lists and tables can use different sizes for visual hierarchy.
{"A layout format that asks for different fonts, sizes, or colors overrides this baseline. Use the style tags so that request is visible." if selected_layout_format else ""}
=== END TYPOGRAPHY BASELINE ===
"""
                    critical_instructions = critical_instructions + typography_instruction
                    logger.info(
                        f"Added typography baseline to prompt: fontFamily={font_family}, fontSize={font_size}pt"
                    )

    critical_instructions += layout_format_instruction_block(selected_layout_format)
    page_geometry = resolve_page_geometry(print_properties, user_ctx if isinstance(user_ctx, dict) else None)
    critical_instructions += page_geometry_instruction_block(page_geometry)
    logger.info(
        "Page geometry added to prompt: %sin x %sin, margins L%s R%s, usable %sin, rule budget %s",
        page_geometry["pageSize"]["width"],
        page_geometry["pageSize"]["height"],
        page_geometry["margins"]["left"],
        page_geometry["margins"]["right"],
        page_geometry["usableWidthInches"],
        page_geometry["ruleCharBudget"],
    )

    # When USE_DOCX_COMPONENTS: ask LLM to return document as three OOXML components (word/document.xml, numbering.xml, styles.xml)
    if getattr(settings, "USE_DOCX_COMPONENTS", False):
        docx_components_instruction = """
=== OUTPUT FORMAT: DOCX AS XML COMPONENTS (required when this section is present) ===
Return a JSON object with exactly three string fields. The values must be valid XML for a Word document.

1. "document_xml": Full content of word/document.xml.
   Root: <w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body> ... </w:body></w:document>
   - Ordinary paragraph: <w:p><w:r><w:t>Your text here</w:t></w:r></w:p>
   - BULLET LISTS (mandatory): Do NOT put bullet characters (•, -, *, etc.) inside <w:t>. For every bullet list item you MUST use this exact structure so the document gets proper hanging indents:
     <w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr></w:pPr><w:r><w:t>List item text only</w:t></w:r></w:p>
     The <w:numPr> block (with ilvl 0 and numId 1) is what makes Word show the bullet and hanging indent. The text inside <w:t> must be the list item content only—no leading bullet character.
   - End the body with <w:sectPr/> before </w:body>.

2. "numbering_xml": (optional) Full content of word/numbering.xml. If you omit or leave empty, the system uses a default (numId 1 = bullet with hanging indent).

3. "styles_xml": (optional) Full content of word/styles.xml. If you omit or leave empty, the system uses a default.

Escape quotes inside JSON strings (use \\" for a literal quote). Newlines inside the XML strings are allowed.
=== END DOCX COMPONENTS ===
"""
        critical_instructions = critical_instructions + docx_components_instruction
        logger.info("DOCX components output format added to prompt (USE_DOCX_COMPONENTS=true)")

    # Additional Instructions are passed to the LLM only (below); no parsing or post/pre adorning of the letter here.

    # Build message payload (without additional_instructions - it will be appended last to override)
    message_data = {
        "llm": llm,
        "today": f"Date: {today_date}",
        "company_name": company_name,
        "hiring_manager": hiring_manager,
        "ad_source": ad_source,
        "resume": resume_content,  # Use extracted PDF content instead of file path
        "jd": jd,
        "tone": f"Use the following tone/personality when generating the result, but do not specifically note the activities within this text: {selected_profile}",
    }

    # Add optional fields
    if address:
        message_data["address"] = address
    if phone_number:
        message_data["phone_number"] = phone_number

    message = json.dumps(message_data)

    additional_instructions_text = ""
    if additional_instructions and additional_instructions.strip():
        additional_instructions_text = f"""

=== ADDITIONAL INSTRUCTIONS ===
Apply these instructions to facts, emphasis, and wording.
{"They do not change section order, placement, fonts, or colors unless they explicitly say so. The layout format still controls those." if selected_layout_format else "They take priority over any conflicting earlier instructions."}

{additional_instructions.strip()}

=== END ADDITIONAL INSTRUCTIONS ===
"""
        logger.info(
            f"Additional instructions provided ({len(additional_instructions)} chars)"
        )
    if timing:
        timing.checkpoint("prompt_prepared")

    result_cache_key = _build_result_cache_key(
        {
            "llm": llm,
            "date_input": date_input,
            "company_name": company_name,
            "hiring_manager": hiring_manager,
            "ad_source": ad_source,
            "resume_hash": _sha256_text(resume_content or ""),
            "jd_hash": _sha256_text(jd or ""),
            "additional_instructions": additional_instructions or "",
            "tone": tone,
            "selected_profile_hash": _sha256_text(selected_profile or ""),
            "address": address or "",
            "phone_number": phone_number or "",
            "use_template_in_prompt": bool(settings.USE_TEMPLATE_IN_PROMPT),
            "use_file_template_in_prompt": bool(_include_file_template),
            "use_docx_components": bool(getattr(settings, "USE_DOCX_COMPONENTS", False)),
            "gpt_model": gpt_model,
            "claude_model": claude_model,
            "claude_haiku_model": claude_haiku_model,
            "xai_model": xai_model,
            "ollama_model": ollama_model,
            "template_pref": _template_preference_cache_fragment(user_ctx),
            "page_geometry": page_geometry,
            "prompt_version": "v5-page-geometry",
        }
    )
    cached_result = _get_cached_result(result_cache_key)
    if cached_result:
        logger.info("Generation result cache hit; skipping upstream LLM call")
        _record_generation_usage(
            user_id=user_id,
            user_email=user_email,
            user_ctx=user_ctx,
            llm=llm,
            matched_profile_id=matched_profile_id,
            matched_profile_display_name=matched_profile_name or tone,
            matched_layout_format_id=matched_layout_format_id,
            matched_layout_format_display_name=matched_layout_format_name,
        )
        if timing:
            timing.checkpoint("result_cache_hit")
        return cached_result

    # Debug: capture prompts for analysis (tmp/debug_prompts.json)
    # try:
    #     _service_dir = os.path.dirname(os.path.abspath(__file__))
    #     _project_root = os.path.normpath(os.path.join(_service_dir, "..", ".."))
    #     _tmp_dir = os.path.join(_project_root, "tmp")
    #     os.makedirs(_tmp_dir, exist_ok=True)
    #     _debug_path = os.path.join(_tmp_dir, "debug_prompts.json")
    #     _debug_payload = {
    #         "personality_tone_text": selected_profile,
    #         "template_content": template_content or None,
    #         "matched_profile_name": matched_profile_name or tone,
    #         "job_description": jd,
    #         "resume_text": resume_content,
    #         "additional_instructions_text": (additional_instructions or "").strip(),
    #     }
    #     with open(_debug_path, "w", encoding="utf-8") as _f:
    #         json.dump(_debug_payload, _f, indent=2, ensure_ascii=False)
    #     logger.info(f"Wrote debug prompts to {_debug_path}")
    # except Exception as _e:
    #     logger.warning(f"Could not write debug_prompts.json: {_e}")

    r = ""

    layout_closer = layout_format_instruction_block(selected_layout_format).strip()

    def _build_chat_messages() -> list:
        msgs = [
            {"role": "system", "content": system_message},
            {"role": "user", "content": critical_instructions.strip()},
            {"role": "user", "content": message},
            {"role": "user", "content": f"Hiring Manager: {hiring_manager}"},
            {"role": "user", "content": f"Company Name: {company_name}"},
            {"role": "user", "content": f"Ad Source: {ad_source}"},
        ]
        if additional_instructions_text:
            msgs.append({"role": "user", "content": additional_instructions_text.strip()})
            logger.debug("Additional instructions appended to chat messages")
        if layout_closer:
            msgs.append({"role": "user", "content": layout_closer})
        return msgs

    try:
        if timing:
            timing.checkpoint("llm_call_start")

        is_llama = llm == "Llama" or llm == ollama_model or llm == "llama3.2"
        cloud_via_openrouter = (
            not is_llama and use_openrouter() and openrouter_configured()
        )

        if cloud_via_openrouter:
            app_model = canonicalize_app_model(llm)
            messages = _build_chat_messages()
            _log_prompt_length(llm, messages=messages)
            _write_llm_prompt_log(llm, messages=messages)
            r = openrouter_chat(
                app_model=app_model,
                messages=messages,
                max_tokens=max_output_tokens_for_model(app_model),
                reasoning_effort=reasoning_effort,
            )
            logger.info(
                "OpenRouter response length: %s characters (app_model=%s)",
                len(r or ""),
                app_model,
            )

        # Map model names to display names for compatibility (direct providers)
        elif llm == "Gemini" or llm == "gemini-2.5-flash":
            # Include personality instruction prominently at the start
            msg = (
                f"{system_message}{critical_instructions}. {message}. "
                f"Hiring Manager: {hiring_manager}. Company Name: {company_name}. Ad Source: {ad_source}"
                f"{additional_instructions_text}"
                f"{layout_closer}"
            )
            if additional_instructions_text:
                logger.debug("Additional instructions appended to Gemini prompt")
            if not GOOGLE_AVAILABLE or not settings.GEMINI_API_KEY:
                raise ValueError("Google Generative AI not available or API key not set")
            client = genai.Client(api_key=settings.GEMINI_API_KEY)

            # Configure generation to ensure complete JSON response
            generation_config = {
                "temperature": 0.7,
                "top_p": 0.95,
                "top_k": 40,
                "max_output_tokens": max_output_tokens_for_model("gemini-2.5-flash"),
            }

            _log_prompt_length(llm, full_text=msg)
            _write_llm_prompt_log(llm, full_text=msg)
            response = client.models.generate_content(
                model="gemini-2.5-flash",
                contents=msg,
                config=generation_config,
            )
            r = response.text
            logger.info(f"Gemini response length: {len(r)} characters")

        elif llm == "ChatGPT" or llm == gpt_model or (llm or "").lower().startswith("gpt-"):
            if not OPENAI_AVAILABLE or not settings.OPENAI_API_KEY:
                raise ValueError("OpenAI not available or API key not set")
            client = OpenAI(api_key=settings.OPENAI_API_KEY)
            openai_model = resolve_openai_model(
                llm if (llm or "").lower().startswith("gpt-") else gpt_model,
                fallback=gpt_model,
            )
            messages = _build_chat_messages()
            # Keep completion cap bounded for letter generation latency.
            _log_prompt_length(llm, messages=messages)
            _write_llm_prompt_log(llm, messages=messages)
            openai_max_tokens = max_output_tokens_for_model(openai_model)
            writing_controls = writing_controls_for_model(openai_model, reasoning_effort)
            if uses_openai_max_completion_tokens(openai_model):
                create_kwargs: Dict[str, Any] = {
                    "model": openai_model,
                    "messages": messages,
                    "max_completion_tokens": openai_max_tokens,
                }
            else:
                create_kwargs = {
                    "model": openai_model,
                    "messages": messages,
                    "max_tokens": openai_max_tokens,
                }
            if writing_controls:
                create_kwargs["extra_body"] = writing_controls
            logger.info(
                "OpenAI chat: model=%s reasoning_effort=%s verbosity=%s",
                openai_model,
                writing_controls.get("reasoning_effort"),
                writing_controls.get("verbosity"),
            )
            response = client.chat.completions.create(**create_kwargs)
            r = response.choices[0].message.content

        elif llm == "Grok" or is_grok_model(llm):
            xai_api_key = _resolve_xai_api_key()
            if not REQUESTS_AVAILABLE or not xai_api_key:
                logger.error(
                    "Grok prerequisites failed (requests_available=%s, xai_key_set=%s)",
                    REQUESTS_AVAILABLE,
                    bool(xai_api_key),
                )
                raise ValueError("XAI API not available or API key not set")
            messages_list = _build_chat_messages()
            _log_prompt_length(llm, messages=messages_list)
            _write_llm_prompt_log(llm, messages=messages_list)
            r = grok_chat_completions(messages_list)

        elif is_llama:
            if not OLLAMA_AVAILABLE:
                raise ImportError(
                    "ollama library is not installed. Please install it with: pip install ollama"
                )

            # Use the same message_data that includes the personality profile (tone field)
            # This ensures the personality profile description is included in Llama prompts
            message_llama = (
                message  # Use the original message which includes the tone/personality profile
            )
            messages = [
                {"role": "system", "content": system_message},
                {
                    "role": "user",
                    "content": critical_instructions.strip(),
                },  # Add personality instruction as separate, prominent message
            ]
            messages.append({"role": "user", "content": message_llama})
            # Append additional instructions last
            if additional_instructions_text:
                messages.append({"role": "user", "content": additional_instructions_text.strip()})
                logger.debug("Additional instructions appended to Llama messages")
            if layout_closer:
                messages.append({"role": "user", "content": layout_closer})
            _log_prompt_length(llm, messages=messages)
            _write_llm_prompt_log(llm, messages=messages)
            response = ollama.chat(model=ollama_model, messages=messages)
            r = response["message"]["content"]

        elif (
            llm == "Claude"
            or llm == claude_model
            or llm == "claude-sonnet-4-20250514"
            or llm == "Claude Haiku"
            or llm == claude_haiku_model
            or llm == "claude-haiku-4-5-20251001"
        ):
            if not ANTHROPIC_AVAILABLE or not settings.ANTHROPIC_API_KEY:
                raise ValueError("Anthropic not available or API key not set")
            resolved_anthropic_model = (
                claude_haiku_model
                if llm == "Claude Haiku"
                or llm == claude_haiku_model
                or llm == "claude-haiku-4-5-20251001"
                else claude_model
            )
            client = anthropic.Anthropic(api_key=settings.ANTHROPIC_API_KEY)
            content_list = [
                {
                    "type": "text",
                    "text": critical_instructions.strip(),
                },  # Add personality instruction as separate, prominent message
            ]
            content_list.extend(
                [
                    {"type": "text", "text": message},
                    {"type": "text", "text": f"Hiring Manager: {hiring_manager}"},
                    {"type": "text", "text": f"Company Name: {company_name}"},
                    {"type": "text", "text": f"Ad Source: {ad_source}"},
                ]
            )
            # Append additional instructions last
            if additional_instructions_text:
                content_list.append({"type": "text", "text": additional_instructions_text.strip()})
                logger.debug("Additional instructions appended to Claude messages")
            if layout_closer:
                content_list.append({"type": "text", "text": layout_closer})
            messages = [{"role": "user", "content": content_list}]
            _log_prompt_length(llm, system=system_message, user_content_list=content_list)
            _write_llm_prompt_log(
                llm, system=system_message, user_content_list=content_list
            )
            response = client.messages.create(
                model=resolved_anthropic_model,
                system=system_message,
                messages=messages,
                max_tokens=max_output_tokens_for_model(resolved_anthropic_model),
                temperature=1,
            )
            r = response.content[0].text
        else:
            raise ValueError(f"Unsupported LLM: {llm}")
        if timing:
            timing.checkpoint("llm_call_done")

        _write_llm_response_log(llm, r)

        _record_generation_usage(
            user_id=user_id,
            user_email=user_email,
            user_ctx=user_ctx,
            llm=llm,
            matched_profile_id=matched_profile_id,
            matched_profile_display_name=matched_profile_name or tone,
            matched_layout_format_id=matched_layout_format_id,
            matched_layout_format_display_name=matched_layout_format_name,
        )
        if timing:
            timing.checkpoint("usage_updates_done")

        logger.info("Cleaning and parsing LLM response text")
        json_r = parse_llm_response_json(r)

        # Docx components flow: LLM returns document_xml, numbering_xml, styles_xml (when USE_DOCX_COMPONENTS)
        doc_xml = json_r.get("document_xml")
        if doc_xml is not None and isinstance(doc_xml, str) and doc_xml.strip():
            num_xml = json_r.get("numbering_xml")
            sty_xml = json_r.get("styles_xml")
            result_payload = {
                "document_xml": doc_xml.strip(),
                "numbering_xml": (num_xml.strip() if num_xml and isinstance(num_xml, str) else None),
                "styles_xml": (sty_xml.strip() if sty_xml and isinstance(sty_xml, str) else None),
            }
            if timing:
                timing.checkpoint("response_parsed")
            _set_cached_result(result_cache_key, result_payload)
            return result_payload

        # Docx-only flow: LLM returns single field "content" (plain text)
        letter_content = json_r.get("content")
        if letter_content is not None and isinstance(letter_content, str):
            if letter_content.startswith("content "):
                letter_content = letter_content[8:].lstrip()
                logger.info("Removed 'content ' prefix from LLM response")
            if today_date_iso and today_date and today_date != today_date_iso:
                letter_content = letter_content.replace(today_date_iso, today_date)
            letter_content = finalize_plain_text_for_docx(
                letter_content,
                resolved_template_for_layout,
            )
            letter_content = strip_leaked_json_wrapper(letter_content)
            _write_additional_instructions_debug(additional_instructions, letter_content)
            result_payload = {"content": letter_content}
            if timing:
                timing.checkpoint("response_parsed")
            _set_cached_result(result_cache_key, result_payload)
            return result_payload

        # Legacy flow: markdown + html
        markdown_content = json_r.get("markdown", "")
        if markdown_content.startswith("markdown "):
            markdown_content = markdown_content[9:]
            logger.info("Removed 'markdown ' prefix from Gemini response")

        raw_html = json_r.get("html", "")
        if not raw_html and markdown_content:
            try:
                import markdown

                raw_html = markdown.markdown(
                    markdown_content,
                    extensions=["extra", "nl2br"],
                )
                logger.info("Converted recovered markdown to HTML for display")
            except Exception as md_err:
                logger.warning(f"Could not convert markdown to HTML: {md_err}")

        raw_html = raw_html or ""
        if today_date_iso and today_date and today_date != today_date_iso:
            raw_html = raw_html.replace(today_date_iso, today_date)
        if markdown_content and today_date_iso and today_date != today_date_iso:
            markdown_content = markdown_content.replace(today_date_iso, today_date)
        raw_html = html_p_to_br(raw_html)
        raw_html = normalize_br_variants(raw_html)
        if resolved_template_for_layout:
            # File template defines exact breaks; double_break_after_groups rewrites by heuristics.
            logger.info("Skipping double_break_after_groups: file template layout preserved")
        else:
            raw_html = double_break_after_groups(raw_html)

        styled_html = raw_html
        try:
            user_for_styling = user_ctx
            user_style_prefs = (
                user_for_styling.get("preferences") if isinstance(user_for_styling, dict) else {}
            )
            if isinstance(user_style_prefs, dict) and user_style_prefs:
                app_settings = user_style_prefs.get("appSettings", {})
                if isinstance(app_settings, dict):
                    print_props = app_settings.get("printProperties", {})
                    if isinstance(print_props, dict) and print_props:
                        use_default_fonts = print_props.get("useDefaultFonts", False)
                        font_family = print_props.get("fontFamily", "Times New Roman")
                        font_size = print_props.get("fontSize", 12)
                        line_height = print_props.get("lineHeight", 1.6)
                        is_default_font = (
                            font_family and str(font_family).strip().lower() == "default"
                        )
                        if is_default_font or use_default_fonts:
                            styled_html = raw_html
                            logger.info(
                                "Skipping font wrapper: fontFamily is 'default' or useDefaultFonts is True - using raw LLM HTML"
                            )
                        else:
                            font_family_escaped = font_family.replace("'", "\\'")
                            styled_html = f"""<div style="font-family: '{font_family_escaped}', serif; font-size: {font_size}pt; line-height: {line_height}; color: #000;">{raw_html}</div>"""
                            logger.info(
                                f"Applied print settings to HTML: fontFamily={font_family}, fontSize={font_size}pt, lineHeight={line_height}"
                            )
        except Exception as e:
            logger.warning(f"Could not apply print settings to HTML: {e}")

        result_payload = {"markdown": markdown_content, "html": styled_html}
        if timing:
            timing.checkpoint("response_parsed")
        _set_cached_result(result_cache_key, result_payload)
        return result_payload

    except json.JSONDecodeError as e:
        logger.error(f"Failed to parse JSON response: {e}")
        logger.error(f"Response length: {len(r)} characters")
        error_msg = f"Error: Failed to parse LLM response as JSON. The response may be truncated or malformed.\n\nError: {str(e)}\n\nFirst 500 chars of response:\n{r[:500]}"
        error_html = f"<p>Error: Failed to parse LLM response as JSON. The response may be truncated or malformed.</p><p>Error: {str(e)}</p><pre>{r[:500]}</pre>"
        error_html = error_html.replace("\r", "").replace("\n", "<br />")
        error_html = re.sub(r" +", " ", error_html)
        result_payload = {"content": error_msg, "markdown": error_msg, "html": error_html}
        _set_cached_result(result_cache_key, result_payload)
        return result_payload
    except Exception as e:
        logger.error(f"Error in get_job_info: {str(e)}")
        error_msg = f"Error: {str(e)}"
        error_html = f"<p>Error: {str(e)}</p>"
        error_html = error_html.replace("\r", "").replace("\n", "<br />")
        error_html = re.sub(r" +", " ", error_html)
        result_payload = {"content": error_msg, "markdown": error_msg, "html": error_html}
        _set_cached_result(result_cache_key, result_payload)
        return result_payload
