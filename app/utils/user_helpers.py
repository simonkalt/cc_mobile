"""
User-related helper functions
"""
import copy
import logging
from typing import Optional, List, Dict

from datetime import datetime

from app.models.user import AuthProviderSummary, UserResponse
from app.db.mongodb import get_collection
from app.core.config import settings

logger = logging.getLogger(__name__)

USERS_COLLECTION = "users"
ACCOUNT_DELETION_REQUESTS_COLLECTION = "account_deletion_requests"

DEFAULT_MAX_CREDITS = 10


def compute_total_generations(llm_counts) -> int:
    """Sum all integer values in llm_counts to get total letter generations."""
    if not isinstance(llm_counts, dict):
        return 0
    total = 0
    for v in llm_counts.values():
        if isinstance(v, (int, float)):
            total += int(v)
    return total


_AI_GENERATED_PROFILE_ID = "ai-generated-profile"
_BIG_FIVE_KEYS = (
    "openness",
    "conscientiousness",
    "extraversion",
    "agreeableness",
    "emotionalStability",
)


def ai_profile_metric_fields(profile: dict) -> dict:
    """Overview and Big Five scores stored on the AI generated profile."""
    if not isinstance(profile, dict) or profile.get("id") != _AI_GENERATED_PROFILE_ID:
        return {}
    extra = {}
    overview = profile.get("overview")
    if isinstance(overview, str) and overview.strip():
        extra["overview"] = overview.strip()
    traits = profile.get("traits")
    big_five = traits.get("bigFive") if isinstance(traits, dict) else None
    if isinstance(big_five, dict):
        scores = {}
        for key in _BIG_FIVE_KEYS:
            raw = big_five.get(key)
            if isinstance(raw, dict):
                raw = raw.get("score")
            try:
                number = float(raw)
            except (TypeError, ValueError):
                continue
            if number != number:
                continue
            scores[key] = max(0, min(100, int(round(number))))
        if len(scores) == len(_BIG_FIVE_KEYS):
            extra["traits"] = {"bigFive": scores}
    return extra


def normalize_personality_profile(profile: dict) -> Optional[dict]:
    """
    Normalize a personality profile to id, name, and description.
    The AI generated profile also keeps overview and trait scores.
    
    Args:
        profile: Personality profile dictionary
        
    Returns:
        Normalized profile dict or None if invalid
    """
    if not isinstance(profile, dict):
        logger.debug(f"Profile is not a dict: {type(profile)}")
        return None
    
    profile_id = profile.get("id", "")
    profile_name = profile.get("name", "")
    
    # Log if profile is missing required fields
    if not profile_id or not profile_name:
        logger.debug(f"Profile missing required fields - id: {bool(profile_id)}, name: {bool(profile_name)}, profile keys: {list(profile.keys())}")
    
    normalized = {
        "id": profile_id,
        "name": profile_name,
        "description": profile.get("description", "")
    }
    normalized.update(ai_profile_metric_fields(profile))
    return normalized


def normalize_personality_profiles(profiles: list) -> List[dict]:
    """
    Normalize personality profiles to id, name, and description.
    The AI generated profile also keeps overview and trait scores.
    Filters out invalid profiles.
    
    Args:
        profiles: List of personality profile dictionaries
        
    Returns:
        List of normalized profile dictionaries
    """
    if not isinstance(profiles, list):
        logger.debug(f"Profiles is not a list: {type(profiles)}")
        return []
    
    normalized = []
    filtered_count = 0
    for idx, profile in enumerate(profiles):
        normalized_profile = normalize_personality_profile(profile)
        if normalized_profile and normalized_profile.get("id") and normalized_profile.get("name"):
            normalized.append(normalized_profile)
        else:
            filtered_count += 1
            logger.debug(f"Filtered out profile at index {idx}: missing id or name")
    
    if filtered_count > 0:
        logger.info(f"Filtered out {filtered_count} invalid profile(s) out of {len(profiles)} total")
    
    return normalized


def normalize_layout_format(layout_format: dict) -> Optional[dict]:
    """
    Normalize a layout format to id, name, and description only.

    Args:
        layout_format: Layout format dictionary

    Returns:
        Normalized layout format dict or None if invalid
    """
    if not isinstance(layout_format, dict):
        logger.debug(f"Layout format is not a dict: {type(layout_format)}")
        return None

    format_id = layout_format.get("id", "")
    format_name = layout_format.get("name", "")
    if not format_id or not format_name:
        logger.debug(
            "Layout format missing required fields - id: %s, name: %s, keys: %s",
            bool(format_id),
            bool(format_name),
            list(layout_format.keys()),
        )

    return {
        "id": format_id,
        "name": format_name,
        "description": layout_format.get("description", ""),
    }


def normalize_layout_formats(formats: list) -> List[dict]:
    """
    Normalize layout formats to id, name, and description.
    Filters out invalid entries.
    """
    if not isinstance(formats, list):
        logger.debug(f"Layout formats is not a list: {type(formats)}")
        return []

    normalized = []
    filtered_count = 0
    for idx, layout_format in enumerate(formats):
        normalized_format = normalize_layout_format(layout_format)
        if (
            normalized_format
            and normalized_format.get("id")
            and normalized_format.get("name")
        ):
            normalized.append(normalized_format)
        else:
            filtered_count += 1
            logger.debug(f"Filtered out layout format at index {idx}: missing id or name")

    if filtered_count > 0:
        logger.info(
            "Filtered out %s invalid layout format(s) out of %s total",
            filtered_count,
            len(formats),
        )

    return normalized


def sanitize_auth_providers_for_response(
    auth_providers: Optional[list],
) -> Optional[List[AuthProviderSummary]]:
    """Return client-visible auth provider entries (no subject)."""
    if not isinstance(auth_providers, list) or not auth_providers:
        return None
    sanitized: List[AuthProviderSummary] = []
    for entry in auth_providers:
        if not isinstance(entry, dict):
            continue
        provider = entry.get("provider")
        linked_at = entry.get("linkedAt")
        if not provider or not linked_at:
            continue
        if isinstance(linked_at, datetime):
            linked_dt = linked_at
        else:
            try:
                linked_dt = datetime.fromisoformat(str(linked_at).replace("Z", "+00:00"))
            except (TypeError, ValueError):
                continue
        sanitized.append(
            AuthProviderSummary(provider=str(provider), linkedAt=linked_dt)
        )
    return sanitized or None


def user_doc_to_response(user_doc: dict) -> UserResponse:
    """
    Convert MongoDB user document to UserResponse
    
    Args:
        user_doc: MongoDB user document
        
    Returns:
        UserResponse object
    """
    # Normalize preferences to ensure personalityProfiles have correct structure
    # Create a copy to avoid mutating the original document
    preferences = user_doc.get("preferences")
    if not isinstance(preferences, dict):
        preferences = {}
    # Deep copy preferences to avoid mutating original
    preferences = copy.deepcopy(preferences)
    app_settings = preferences.get("appSettings")
    if not isinstance(app_settings, dict):
        app_settings = {}
        preferences["appSettings"] = app_settings
    if "personalityProfiles" in app_settings:
        # Normalize personalityProfiles to ensure structure is {"id", "name", "description"} only
        app_settings["personalityProfiles"] = normalize_personality_profiles(
            app_settings.get("personalityProfiles", [])
        )
    if "layoutFormats" in app_settings:
        app_settings["layoutFormats"] = normalize_layout_formats(
            app_settings.get("layoutFormats", [])
        )
    # Backward compatibility: normalize legacy last-resume keys; then always emit
    # camelCase lastResumeUsed (string or explicit null) for login/GET parity — see
    # documentation/API_LOGIN_RESPONSE_LAST_RESUME_USED.md
    if "lastResumeUsed" not in app_settings:
        if "last_resume_used" in app_settings:
            app_settings["lastResumeUsed"] = app_settings.get("last_resume_used")
        elif "last_resume" in app_settings:
            app_settings["lastResumeUsed"] = app_settings.get("last_resume")
        else:
            app_settings["lastResumeUsed"] = None
    # Runtime-configured DOCX service base URL injected by backend.
    # This should not be persisted from client; server remains source of truth.
    app_settings["docxServiceBaseUrl"] = settings.DOCX_SERVICE_BASE_URL
    
    subscription_status = str(user_doc.get("subscriptionStatus", "free") or "free").lower()
    max_credits_raw = user_doc.get("max_credits", DEFAULT_MAX_CREDITS)
    try:
        max_credits = max(0, int(max_credits_raw))
    except (TypeError, ValueError):
        max_credits = DEFAULT_MAX_CREDITS

    generation_credits_raw = user_doc.get("generation_credits")
    if generation_credits_raw is None:
        # Free-tier users must always receive explicit credit values.
        generation_credits = max_credits if subscription_status == "free" else 0
    else:
        try:
            generation_credits = max(0, int(generation_credits_raw))
        except (TypeError, ValueError):
            generation_credits = max_credits if subscription_status == "free" else 0

    return UserResponse(
        id=str(user_doc["_id"]),
        name=user_doc.get("name", ""),
        email=user_doc.get("email", ""),
        isActive=user_doc.get("isActive", True),
        isEmailVerified=user_doc.get("isEmailVerified", False),
        roles=user_doc.get("roles", ["user"]),
        phone=user_doc.get("phone"),
        address=user_doc.get("address"),
        preferences=preferences,
        avatarUrl=user_doc.get("avatarUrl"),
        dateCreated=user_doc.get("dateCreated"),
        dateUpdated=user_doc.get("dateUpdated"),
        lastLogin=user_doc.get("lastLogin"),
        llm_counts=user_doc.get("llm_counts"),
        total_generations=compute_total_generations(user_doc.get("llm_counts")),
        last_llm_used=user_doc.get("last_llm_used"),
        generation_credits=generation_credits,
        max_credits=max_credits,
        SMSOpt=user_doc.get("SMSOpt"),
        SMSOptDate=user_doc.get("SMSOptDate"),
        subscriptionStatus=user_doc.get("subscriptionStatus"),
        subscriptionPlan=user_doc.get("subscriptionPlan"),
        subscriptionCurrentPeriodEnd=user_doc.get("subscriptionCurrentPeriodEnd"),
        super_user=user_doc.get("super_user", False),
        archived=user_doc.get("archived", False),
        archived_at=user_doc.get("archived_at"),
        account_deletion_pending=user_doc.get("account_deletion_pending", False),
        account_deletion_requested_at=user_doc.get("account_deletion_requested_at"),
        authProviders=sanitize_auth_providers_for_response(
            user_doc.get("authProviders")
        ),
        oauthRegistrationPending=bool(user_doc.get("oauthRegistrationPending")),
        termsOfServiceAcceptedAt=user_doc.get("termsOfServiceAcceptedAt"),
    )

