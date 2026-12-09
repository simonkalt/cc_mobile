"""
User service - business logic for user operations
"""
import logging
import time
import json
import re
import base64
import hmac
import hashlib
from datetime import UTC, datetime
from typing import Any, Dict, Optional, Tuple
from bson import ObjectId
from fastapi import HTTPException, status

from app.models.user import (
    UserRegisterRequest,
    UserUpdateRequest,
    UserResponse,
    UserLoginRequest,
    UserLoginResponse,
)
from app.constants.http_details import HTTP_DETAIL_PENDING_ACCOUNT_DELETION
from app.core.config import settings
from app.core.session_activity import (
    LAST_ACTIVITY_FIELD,
    access_token_ttl_seconds,
    refresh_token_ttl_seconds,
)
from app.db.mongodb import get_collection, is_connected
from app.utils.password import hash_password, verify_password, validate_strong_password
from app.services.personality_trainer_service import merge_ai_generated_profile
from app.utils.user_helpers import (
    user_doc_to_response,
    normalize_personality_profiles,
    normalize_layout_formats,
    USERS_COLLECTION,
)
from app.utils.resume_files_list import list_user_resume_files_for_login
from app.utils.registration_notice import (
    assert_data_use_sharing_notice_accepted,
)
from app.utils.letter_template_selection import (
    apply_letter_template_app_settings_aliases,
    coerce_letter_template_auto_pick_for_update,
    log_letter_template_prefs_save_incoming,
    log_letter_template_prefs_save_skipped_selection_due_to_auto,
    log_letter_template_prefs_save_update_doc,
    normalize_letter_template_selection_for_storage,
)
from app.utils.llm_models_registry import get_default_model_name_from_registry

logger = logging.getLogger(__name__)

_FORM_DEFAULTS_PUT_KEY_RE = re.compile(r"^[_a-zA-Z][_a-zA-Z0-9]*$")
_MAX_FORM_DEFAULTS_ADDRESS_LEN = 2048
_MAX_FORM_DEFAULTS_PHONE_LEN = 64


def _apply_form_defaults_partial_update(
    update_doc: Dict[str, Any],
    form_defaults: Any,
    *,
    user_id: str,
) -> None:
    """
    Merge preferences.formDefaults via dotted $set paths so keys not sent are preserved.
    See documentation/FORM_DEFAULTS_ADDRESS_PHONE_BACKEND.md.
    """
    if form_defaults is None:
        return
    if not isinstance(form_defaults, dict):
        logger.warning(
            "PUT user %s: preferences.formDefaults must be a dict (got %s); skipping",
            user_id,
            type(form_defaults).__name__,
        )
        return
    for key, raw in form_defaults.items():
        if not isinstance(key, str) or not key:
            continue
        if not _FORM_DEFAULTS_PUT_KEY_RE.match(key) or key.startswith("$"):
            logger.warning("PUT user %s: skipping invalid formDefaults key %r", user_id, key)
            continue

        if key in ("address", "phoneNumber"):
            if raw is None:
                val: Any = ""
            elif isinstance(raw, str):
                val = raw.strip()
            else:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"preferences.formDefaults.{key} must be a string or null",
                )
            max_len = (
                _MAX_FORM_DEFAULTS_ADDRESS_LEN
                if key == "address"
                else _MAX_FORM_DEFAULTS_PHONE_LEN
            )
            if len(val) > max_len:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"preferences.formDefaults.{key} exceeds maximum length {max_len}",
                )
        else:
            if raw is None:
                val = None
            elif isinstance(raw, str):
                val = raw
            elif isinstance(raw, (bool, int, float)):
                val = raw
            else:
                logger.warning(
                    "PUT user %s: skipping formDefaults key %r (unsupported type %s)",
                    user_id,
                    key,
                    type(raw).__name__,
                )
                continue

        update_doc[f"preferences.formDefaults.{key}"] = val


def _built_in_default_personality_profiles() -> list[dict]:
    """Fallback defaults used if JSON config is missing or invalid."""
    return [
        {
            "id": "professional-default",
            "name": "Professional",
            "description": (
                "I am trying to garner interest in my talents and experience so that I stand out "
                "and make easy for the recruiter to hire me. Be very professional."
            ),
        }
    ]


def _load_default_personality_profiles() -> list[dict]:
    """
    Load default profiles for new users from JSON file.
    Expected shape:
    {
      "profiles": [{"id": "...", "name": "...", "description": "..."}]
    }
    """
    path = settings.DEFAULT_PERSONALITY_PROFILES_PATH
    try:
        with path.open("r", encoding="utf-8") as f:
            payload = json.load(f)
        profiles = payload.get("profiles", []) if isinstance(payload, dict) else []
        normalized = normalize_personality_profiles(profiles if isinstance(profiles, list) else [])
        if normalized:
            return normalized
        logger.warning(
            "Default personality profiles file has no valid profiles: %s. Using fallback.",
            path,
        )
    except FileNotFoundError:
        logger.warning("Default personality profiles file not found: %s. Using fallback.", path)
    except Exception as e:
        logger.warning("Failed to load default personality profiles from %s: %s", path, e)
    return _built_in_default_personality_profiles()


def _built_in_default_layout_formats() -> list[dict]:
    """Fallback defaults used if layout formats JSON is missing or invalid."""
    return [
        {
            "id": "standard-paragraph",
            "name": "Standard Paragraph",
            "description": (
                "Use clear paragraph structure with professional spacing. "
                "Prefer short paragraphs over dense blocks. Avoid decorative styling."
            ),
        }
    ]


def _load_default_layout_formats() -> list[dict]:
    """
    Load default layout formats for new users from JSON file.
    Expected shape:
    {
      "formats": [{"id": "...", "name": "...", "description": "..."}]
    }
    """
    path = settings.DEFAULT_LAYOUT_FORMATS_PATH
    try:
        with path.open("r", encoding="utf-8") as f:
            payload = json.load(f)
        formats = payload.get("formats", []) if isinstance(payload, dict) else []
        normalized = normalize_layout_formats(formats if isinstance(formats, list) else [])
        if normalized:
            return normalized
        logger.warning(
            "Default layout formats file has no valid formats: %s. Using fallback.",
            path,
        )
    except FileNotFoundError:
        logger.warning("Default layout formats file not found: %s. Using fallback.", path)
    except Exception as e:
        logger.warning("Failed to load default layout formats from %s: %s", path, e)
    return _built_in_default_layout_formats()


def _normalize_sms_opt_value(registration_data: Optional[dict] = None) -> str:
    """
    Normalize registration SMS consent to backend enum ('IN'/'OUT').
    Defaults to 'IN' for new registrations.
    """
    if not isinstance(registration_data, dict):
        return "IN"

    direct_value = (
        registration_data.get("SMSOpt")
        or registration_data.get("smsOpt")
        or registration_data.get("sms_opt")
    )
    if isinstance(direct_value, str):
        candidate = direct_value.strip().upper()
        if candidate in {"IN", "OUT"}:
            return candidate

    bool_value = registration_data.get("sms_opt_in")
    if isinstance(bool_value, bool):
        return "IN" if bool_value else "OUT"

    return "IN"


def _b64url(data: bytes) -> str:
    """Base64 URL-safe encoding without padding."""
    return base64.urlsafe_b64encode(data).decode("utf-8").rstrip("=")


def _make_signed_token(payload: dict, secret: str) -> str:
    """
    Create a compact JWT-like HMAC token.
    This project currently does not verify bearer tokens server-side; this is for
    frontend contract compatibility (access_token/refresh_token fields).
    """
    header = {"alg": "HS256", "typ": "JWT"}
    header_b64 = _b64url(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    payload_b64 = _b64url(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header_b64}.{payload_b64}".encode("utf-8")
    signature = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    signature_b64 = _b64url(signature)
    return f"{header_b64}.{payload_b64}.{signature_b64}"


def _apply_standard_jwt_claims(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Attach standard issuer/audience claims when configured."""
    enriched = payload.copy()
    if settings.JWT_ISSUER:
        enriched["iss"] = settings.JWT_ISSUER
    if settings.JWT_AUDIENCE:
        enriched["aud"] = settings.JWT_AUDIENCE
    return enriched


def issue_user_access_token(user_id: str, email: Optional[str]) -> Tuple[str, int]:
    """Sign an access token that expires with the idle window."""
    now = int(time.time())
    ttl = access_token_ttl_seconds()
    payload = _apply_standard_jwt_claims({
        "sub": user_id,
        "email": email or "",
        "type": "access",
        "iat": now,
        "exp": now + ttl,
    })
    return _make_signed_token(payload, settings.JWT_SECRET), ttl


def issue_user_refresh_token(user_id: str, email: Optional[str]) -> str:
    now = int(time.time())
    payload = _apply_standard_jwt_claims({
        "sub": user_id,
        "email": email or "",
        "type": "refresh",
        "iat": now,
        "exp": now + refresh_token_ttl_seconds(),
    })
    return _make_signed_token(payload, settings.JWT_SECRET)


def register_user(user_data: UserRegisterRequest) -> UserResponse:
    """Register a new user"""
    if not is_connected():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database connection unavailable"
        )

    if not user_data.data_use_sharing_notice_accepted:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="You must accept the Data Use & Sharing Notice to create an account.",
        )

    collection = get_collection(USERS_COLLECTION)
    if collection is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Failed to access users collection"
        )
    
    # Check if user already exists
    existing_user = collection.find_one({"email": user_data.email})
    if existing_user:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="User with this email already exists"
        )

    if settings.ENFORCE_STRONG_PASSWORDS:
        validation_error = validate_strong_password(user_data.password)
        if validation_error:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=validation_error,
            )
    
    # Hash password
    hashed_password_str = hash_password(user_data.password)
    
    # Extract preferences if provided
    preferences = user_data.preferences or {}
    app_settings = preferences.get("appSettings", {})
    personality_profiles = app_settings.get("personalityProfiles", [])
    layout_formats = app_settings.get("layoutFormats", [])
    
    # If no personality profiles provided or empty, create defaults from JSON.
    if not personality_profiles or len(personality_profiles) == 0:
        personality_profiles = _load_default_personality_profiles()
        logger.info(
            "Assigned %d default personality profile(s) to new user: %s",
            len(personality_profiles),
            user_data.email,
        )

    if not layout_formats or len(layout_formats) == 0:
        layout_formats = _load_default_layout_formats()
        logger.info(
            "Assigned %d default layout format(s) to new user: %s",
            len(layout_formats),
            user_data.email,
        )
    
    # Ensure appSettings exists in preferences
    if "appSettings" not in preferences:
        preferences["appSettings"] = {}
    
    # Set the personality profiles and layout formats (either provided or default)
    preferences["appSettings"]["personalityProfiles"] = personality_profiles
    preferences["appSettings"]["layoutFormats"] = layout_formats
    
    default_model_for_user = (
        get_default_model_name_from_registry() or "claude-haiku-4-5"
    )

    # Merge provided preferences with defaults to ensure all required fields exist
    default_preferences = {
        "newsletterOptIn": False,
        "theme": "light",
        "appSettings": {
            "printProperties": {
                "margins": {
                    "top": 1.0,
                    "right": 0.75,
                    "bottom": 0.25,
                    "left": 0.75
                },
                "fontFamily": "Georgia",
                "fontSize": 11.0,
                "lineHeight": 1.15,
                "pageSize": {
                    "width": 8.5,
                    "height": 11.0
                },
                "useDefaultFonts": False
            },
            "personalityProfiles": personality_profiles,
            "layoutFormats": layout_formats,
            "selectedModel": default_model_for_user,
            "lastResumeUsed": None,
            "last_personality_profile_used": None,
            "last_layout_format_used": None,
            "letterTemplateAutoPick": True,
            "letterTemplateSelection": None,
        },
        "formDefaults": {
            "companyName": "",
            "hiringManager": "",
            "adSource": "",
            "jobDescription": "",
            "additionalInstructions": "",
            "tone": "Professional",
            "layoutFormat": "Standard Paragraph",
            "address": "",
            "phoneNumber": "",
            "resume": ""
        }
    }
    
    # Deep merge: start with defaults, then overlay provided preferences
    def deep_merge(default: dict, provided: dict) -> dict:
        """Recursively merge provided dict into default dict"""
        result = default.copy()
        for key, value in provided.items():
            if key in result and isinstance(result[key], dict) and isinstance(value, dict):
                result[key] = deep_merge(result[key], value)
            else:
                result[key] = value
        return result
    
    final_preferences = deep_merge(default_preferences, preferences)
    # Ensure personalityProfiles / layoutFormats are set (in case they were overwritten)
    final_preferences["appSettings"]["personalityProfiles"] = personality_profiles
    final_preferences["appSettings"]["layoutFormats"] = layout_formats
    
    # Build user document
    user_doc = {
        "name": user_data.name,
        "email": user_data.email,
        "hashedPassword": hashed_password_str,
        "isActive": True,
        "isEmailVerified": False,
        "roles": ["user"],
        "failedLoginAttempts": 0,
        "lastLogin": None,
        "passwordChangedAt": None,
        "avatarUrl": None,
        "dataUseSharingNoticeAcceptedAt": datetime.now(UTC),
        "phone": user_data.phone,
        "address": user_data.address or {
            "street": None,
            "city": None,
            "state": None,
            "zip": None,
            "country": None
        },
        "dateCreated": datetime.now(UTC),
        "dateUpdated": datetime.now(UTC),
        "llm_counts": {},  # Initialize empty LLM usage counts object
        "last_llm_used": None,  # Initialize last LLM used field
        "preferences": final_preferences,
        "subscriptionId": None,
        "subscriptionStatus": "free",
        "subscriptionPlan": "free",
        "subscriptionCurrentPeriodEnd": None,
        "lastPaymentDate": None,
        "stripeCustomerId": None,
        "generation_credits": 10,
        "max_credits": 10,
        "SMSOpt": "IN",
        "SMSOptDate": datetime.now(UTC),
    }
    
    try:
        result = collection.insert_one(user_doc)
        user_doc["_id"] = result.inserted_id
        logger.info(f"User registered: {user_data.email} (ID: {result.inserted_id})")
        return user_doc_to_response(user_doc)
    except Exception as e:
        logger.error(f"Error registering user: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to register user: {str(e)}"
        )


def get_user_by_id(user_id: str) -> UserResponse:
    """Get user by ID"""
    if not is_connected():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database connection unavailable"
        )
    
    collection = get_collection(USERS_COLLECTION)
    if collection is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Failed to access users collection"
        )
    
    try:
        user_id_obj = ObjectId(user_id)
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid user ID format"
        )
    
    logger.info(f"Querying MongoDB for user_id: {user_id} (ObjectId: {user_id_obj})")
    try:
        user = collection.find_one({"_id": user_id_obj})
        if not user:
            # Log collection info for debugging
            try:
                total_users = collection.estimated_document_count()
                logger.warning(f"User not found: {user_id}. Estimated total users in collection: {total_users}")
                # Try to find any user to verify collection access
                sample_user = collection.find_one({})
                if sample_user:
                    logger.info(f"Sample user in collection: {sample_user.get('_id')}, email: {sample_user.get('email')}")
                else:
                    logger.warning("Collection is empty - no users found")
            except Exception as count_error:
                logger.error(f"Could not count documents: {count_error}")
            
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"User not found with ID: {user_id}"
            )
        
        logger.info(f"Found user: {user.get('email')} (ID: {user.get('_id')})")
        return user_doc_to_response(user)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error querying user {user_id}: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Database error: {str(e)}"
        )


def get_user_by_email(email: str) -> UserResponse:
    """Get user by email"""
    if not is_connected():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database connection unavailable"
        )
    
    collection = get_collection(USERS_COLLECTION)
    if collection is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Failed to access users collection"
        )
    
    user = collection.find_one({"email": email})
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found"
        )
    
    return user_doc_to_response(user)


def get_user_by_email_ignore_case(email: str) -> UserResponse:
    """Get user by email, case-insensitive."""
    if not is_connected():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database connection unavailable",
        )

    collection = get_collection(USERS_COLLECTION)
    if collection is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Failed to access users collection",
        )

    # Anchor regex to exact email with case-insensitive comparison.
    user = collection.find_one({"email": {"$regex": f"^{re.escape(email)}$", "$options": "i"}})
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found",
        )

    return user_doc_to_response(user)


def create_user_from_registration_data(
    registration_data: dict, is_email_verified: bool = False
) -> UserResponse:
    """
    Create a user from pre-validated registration payload (e.g. Redis flow).
    Expects `registration_data["password"]` to already be hashed.
    """
    if not is_connected():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database connection unavailable",
        )

    collection = get_collection(USERS_COLLECTION)
    if collection is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Failed to access users collection",
        )

    email = registration_data.get("email")
    name = registration_data.get("name")
    hashed_password = registration_data.get("password")
    if not email or not name or not hashed_password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="registration_data must include name, email, and hashed password",
        )

    assert_data_use_sharing_notice_accepted(registration_data)

    existing_user = collection.find_one({"email": {"$regex": f"^{re.escape(email)}$", "$options": "i"}})
    if existing_user:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="User with this email already exists",
        )

    preferences = registration_data.get("preferences") or {}
    if not isinstance(preferences, dict):
        preferences = {}

    # Ensure minimal app settings shape exists
    app_settings: Dict[str, Any] = preferences.get("appSettings") or {}
    if not isinstance(app_settings, dict):
        app_settings = {}
    app_settings.setdefault("printProperties", {
        "margins": {"top": 1.0, "right": 0.75, "bottom": 0.25, "left": 0.75},
        "fontFamily": "Georgia",
        "fontSize": 11.0,
        "lineHeight": 1.15,
        "pageSize": {"width": 8.5, "height": 11.0},
        "useDefaultFonts": False,
    })
    if not app_settings.get("personalityProfiles"):
        app_settings["personalityProfiles"] = _load_default_personality_profiles()
    if not app_settings.get("layoutFormats"):
        app_settings["layoutFormats"] = _load_default_layout_formats()
    selected_model = app_settings.get("selectedModel")
    if not isinstance(selected_model, str) or not selected_model.strip():
        app_settings["selectedModel"] = (
            get_default_model_name_from_registry() or "claude-haiku-4-5"
        )
    preferences["appSettings"] = app_settings

    sms_opt_value = _normalize_sms_opt_value(registration_data)

    user_doc = {
        "name": name,
        "email": email,
        "hashedPassword": hashed_password,
        "isActive": True,
        "isEmailVerified": is_email_verified,
        "roles": ["user"],
        "failedLoginAttempts": 0,
        "lastLogin": None,
        "passwordChangedAt": None,
        "avatarUrl": None,
        "dataUseSharingNoticeAcceptedAt": datetime.now(UTC),
        "phone": registration_data.get("phone"),
        "address": registration_data.get("address")
        or {"street": None, "city": None, "state": None, "zip": None, "country": None},
        "dateCreated": datetime.now(UTC),
        "dateUpdated": datetime.now(UTC),
        "llm_counts": {},
        "last_llm_used": None,
        "preferences": preferences,
        "subscriptionId": None,
        "subscriptionStatus": "free",
        "subscriptionPlan": "free",
        "subscriptionCurrentPeriodEnd": None,
        "lastPaymentDate": None,
        "stripeCustomerId": None,
        "generation_credits": 10,
        "max_credits": 10,
        "SMSOpt": sms_opt_value,
        "SMSOptDate": datetime.now(UTC),
    }

    try:
        result = collection.insert_one(user_doc)
        user_doc["_id"] = result.inserted_id
        return user_doc_to_response(user_doc)
    except Exception as e:
        logger.error(f"Error creating user from registration data: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to create user: {str(e)}",
        )


def update_user(user_id: str, updates: UserUpdateRequest) -> UserResponse:
    """Update user"""
    if not is_connected():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database connection unavailable"
        )
    
    collection = get_collection(USERS_COLLECTION)
    if collection is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Failed to access users collection"
        )
    
    try:
        user_id_obj = ObjectId(user_id)
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid user ID format"
        )
    
    # Get current user to preserve existing personalityProfiles / layoutFormats if not explicitly updated
    current_user = collection.find_one({"_id": user_id_obj})
    existing_profiles = []
    existing_layout_formats = []
    if current_user:
        existing_app = current_user.get("preferences", {}).get("appSettings", {})
        existing_profiles = existing_app.get("personalityProfiles", [])
        existing_layout_formats = existing_app.get("layoutFormats", [])
        logger.debug(f"Current user has {len(existing_profiles) if isinstance(existing_profiles, list) else 0} existing personality profile(s)")
        logger.debug(
            "Current user has %s existing layout format(s)",
            len(existing_layout_formats) if isinstance(existing_layout_formats, list) else 0,
        )
    
    # Build update document (only include fields that are provided)
    update_doc = {"dateUpdated": datetime.now(UTC)}
    
    if updates.name is not None:
        update_doc["name"] = updates.name
    if updates.email is not None:
        # Check if email is already taken by another user
        existing = collection.find_one({"email": updates.email, "_id": {"$ne": user_id_obj}})
        if existing:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Email already in use by another user"
            )
        update_doc["email"] = updates.email
    if updates.phone is not None:
        update_doc["phone"] = updates.phone
    if updates.isActive is not None:
        update_doc["isActive"] = updates.isActive
    if updates.isEmailVerified is not None:
        update_doc["isEmailVerified"] = updates.isEmailVerified
    if updates.roles is not None:
        update_doc["roles"] = updates.roles
    if updates.address is not None:
        update_doc["address"] = updates.address
    if updates.preferences is not None:
        # Handle preferences update - support nested structure
        if isinstance(updates.preferences, dict):
            if "appSettings" not in updates.preferences:
                _mis = [
                    k
                    for k in updates.preferences.keys()
                    if isinstance(k, str)
                    and ("letter" in k.lower() or "template" in k.lower())
                ]
                if _mis:
                    logger.warning(
                        "PUT user %s: letter/template keys under preferences root (expected nested "
                        "preferences.appSettings): %s",
                        user_id,
                        _mis,
                    )
            # Check if this is a partial update (has appSettings nested structure)
            if "appSettings" in updates.preferences:
                app_settings = updates.preferences.get("appSettings", {})
                log_letter_template_prefs_save_incoming(
                    user_id, app_settings, source="user_service.update_user"
                )
                if isinstance(app_settings, dict):
                    app_settings = dict(app_settings)
                    apply_letter_template_app_settings_aliases(app_settings)
                    if "letterTemplateAutoPick" in app_settings:
                        app_settings["letterTemplateAutoPick"] = (
                            coerce_letter_template_auto_pick_for_update(
                                app_settings["letterTemplateAutoPick"]
                            )
                        )
                    # Update printProperties if present
                    if "printProperties" in app_settings:
                        print_props = app_settings["printProperties"]
                        if isinstance(print_props, dict):
                            # Update margins
                            if "margins" in print_props:
                                for margin_key, margin_value in print_props["margins"].items():
                                    update_doc[f"preferences.appSettings.printProperties.margins.{margin_key}"] = margin_value
                            # Update other printProperties fields
                            for prop_key in ["fontFamily", "fontSize", "lineHeight", "useDefaultFonts"]:
                                if prop_key in print_props:
                                    update_doc[f"preferences.appSettings.printProperties.{prop_key}"] = print_props[prop_key]
                            # Update pageSize
                            if "pageSize" in print_props:
                                for size_key, size_value in print_props["pageSize"].items():
                                    update_doc[f"preferences.appSettings.printProperties.pageSize.{size_key}"] = size_value
                    # Update personalityProfiles
                    # IMPORTANT: Only update if explicitly provided in the request
                    # If not provided, preserve existing profiles
                    if "personalityProfiles" in app_settings:
                        personality_profiles = app_settings["personalityProfiles"]
                        logger.info(
                            "personalityProfiles provided in update request for user %s: type=%s, length=%s",
                            user_id,
                            type(personality_profiles),
                            len(personality_profiles) if isinstance(personality_profiles, list) else "N/A",
                        )
                        
                        if isinstance(personality_profiles, list):
                            # Only update if explicitly provided (even if empty array)
                            # If the array is empty, that means user wants to clear profiles
                            # If normalization filters out invalid profiles, preserve existing ones
                            normalized_profiles = normalize_personality_profiles(personality_profiles)
                            
                            # If frontend sent empty array, clear profiles (explicit intent)
                            # except the AI generated profile, which stays until a new interview replaces it.
                            if len(personality_profiles) == 0:
                                kept = merge_ai_generated_profile(existing_profiles, [])
                                update_doc["preferences.appSettings.personalityProfiles"] = kept
                                logger.warning(
                                    "Cleared personalityProfiles for user %s (explicit empty array). "
                                    "Kept %s profile(s), including the AI generated profile when it existed.",
                                    user_id,
                                    len(kept),
                                )
                            # If normalization filtered out all profiles but frontend sent some, warn and preserve existing
                            elif len(normalized_profiles) == 0 and len(personality_profiles) > 0:
                                logger.warning(
                                    f"⚠️ WARNING: All personalityProfiles were filtered out during normalization for user {user_id}. "
                                    f"Frontend sent {len(personality_profiles)} profile(s) but none were valid. Preserving {len(existing_profiles) if isinstance(existing_profiles, list) else 0} existing profile(s)."
                                )
                                # Don't update - preserve existing profiles
                            # If we have valid normalized profiles, update them
                            elif len(normalized_profiles) > 0:
                                merged_profiles = merge_ai_generated_profile(
                                    existing_profiles, normalized_profiles
                                )
                                update_doc["preferences.appSettings.personalityProfiles"] = merged_profiles
                                logger.info(
                                    f"Updated personalityProfiles for user {user_id}: {len(merged_profiles)} profile(s) "
                                    f"(replaced {len(existing_profiles) if isinstance(existing_profiles, list) else 0} existing)"
                                )
                        elif personality_profiles is None:
                            # Explicitly set to None - don't update, preserve existing
                            logger.info(f"personalityProfiles set to None in update request for user {user_id}. Preserving existing profiles.")
                        else:
                            logger.error(f"Invalid personalityProfiles type for user {user_id}: {type(personality_profiles)}. Expected list. Preserving existing profiles.")
                    else:
                        # personalityProfiles not in update request - preserve existing
                        logger.debug(f"personalityProfiles not in update request for user {user_id}. Preserving {len(existing_profiles) if isinstance(existing_profiles, list) else 0} existing profile(s).")
                    # Update layoutFormats
                    # IMPORTANT: Only update if explicitly provided in the request
                    if "layoutFormats" in app_settings:
                        layout_formats = app_settings["layoutFormats"]
                        logger.info(
                            "layoutFormats provided in update request for user %s: type=%s, length=%s",
                            user_id,
                            type(layout_formats),
                            len(layout_formats) if isinstance(layout_formats, list) else "N/A",
                        )
                        if isinstance(layout_formats, list):
                            normalized_formats = normalize_layout_formats(layout_formats)
                            if len(layout_formats) == 0:
                                update_doc["preferences.appSettings.layoutFormats"] = []
                                logger.warning(
                                    "Cleared layoutFormats for user %s (explicit empty array). "
                                    "Replaced %s existing format(s).",
                                    user_id,
                                    len(existing_layout_formats)
                                    if isinstance(existing_layout_formats, list)
                                    else 0,
                                )
                            elif len(normalized_formats) == 0 and len(layout_formats) > 0:
                                logger.warning(
                                    "All layoutFormats were filtered out during normalization for user %s. "
                                    "Frontend sent %s format(s) but none were valid. Preserving %s existing format(s).",
                                    user_id,
                                    len(layout_formats),
                                    len(existing_layout_formats)
                                    if isinstance(existing_layout_formats, list)
                                    else 0,
                                )
                            elif len(normalized_formats) > 0:
                                update_doc["preferences.appSettings.layoutFormats"] = normalized_formats
                                logger.info(
                                    "Updated layoutFormats for user %s: %s format(s) "
                                    "(replaced %s existing)",
                                    user_id,
                                    len(normalized_formats),
                                    len(existing_layout_formats)
                                    if isinstance(existing_layout_formats, list)
                                    else 0,
                                )
                        elif layout_formats is None:
                            logger.info(
                                "layoutFormats set to None in update request for user %s. "
                                "Preserving existing formats.",
                                user_id,
                            )
                        else:
                            logger.error(
                                "Invalid layoutFormats type for user %s: %s. Expected list. "
                                "Preserving existing formats.",
                                user_id,
                                type(layout_formats),
                            )
                    else:
                        logger.debug(
                            "layoutFormats not in update request for user %s. Preserving %s existing format(s).",
                            user_id,
                            len(existing_layout_formats)
                            if isinstance(existing_layout_formats, list)
                            else 0,
                        )
                    # Update selectedModel
                    if "selectedModel" in app_settings:
                        update_doc["preferences.appSettings.selectedModel"] = app_settings["selectedModel"]
                    # Update lastResumeUsed (accept camelCase and legacy snake_case keys)
                    last_resume_value_set = False
                    if "lastResumeUsed" in app_settings:
                        update_doc["preferences.appSettings.lastResumeUsed"] = app_settings["lastResumeUsed"]
                        last_resume_value_set = True
                    elif "last_resume_used" in app_settings:
                        update_doc["preferences.appSettings.lastResumeUsed"] = app_settings["last_resume_used"]
                        last_resume_value_set = True
                    elif "last_resume" in app_settings:
                        update_doc["preferences.appSettings.lastResumeUsed"] = app_settings["last_resume"]
                        last_resume_value_set = True
                    if last_resume_value_set:
                        logger.info(
                            "Updated lastResumeUsed for user %s",
                            user_id,
                        )
                    # Update last_personality_profile_used
                    if "last_personality_profile_used" in app_settings:
                        update_doc["preferences.appSettings.last_personality_profile_used"] = app_settings["last_personality_profile_used"]
                    if "last_layout_format_used" in app_settings:
                        update_doc["preferences.appSettings.last_layout_format_used"] = app_settings[
                            "last_layout_format_used"
                        ]
                    # Letter layout: AI pick vs manual template (see LETTER_TEMPLATE_SELECTION_SERVER_IMPLEMENTATION.md)
                    if "letterTemplateAutoPick" in app_settings:
                        raw_auto = app_settings["letterTemplateAutoPick"]
                        update_doc["preferences.appSettings.letterTemplateAutoPick"] = (
                            raw_auto
                        )
                        if raw_auto is True:
                            update_doc[
                                "preferences.appSettings.letterTemplateSelection"
                            ] = None
                            logger.info(
                                "Set letterTemplateAutoPick=true for user %s; cleared letterTemplateSelection",
                                user_id,
                            )
                    if "letterTemplateSelection" in app_settings and not (
                        app_settings.get("letterTemplateAutoPick") is True
                    ):
                        normalized = normalize_letter_template_selection_for_storage(
                            app_settings["letterTemplateSelection"]
                        )
                        update_doc["preferences.appSettings.letterTemplateSelection"] = (
                            normalized
                        )
                        logger.info(
                            "Updated letterTemplateSelection for user %s: %s",
                            user_id,
                            normalized,
                        )
                    log_letter_template_prefs_save_skipped_selection_due_to_auto(
                        user_id,
                        app_settings,
                        source="user_service.update_user",
                    )
                else:
                    logger.warning(
                        "PUT user %s: preferences.appSettings is not a dict (type=%s); "
                        "skipping nested appSettings updates including letter templates",
                        user_id,
                        type(app_settings).__name__,
                    )
            if "formDefaults" in updates.preferences:
                _apply_form_defaults_partial_update(
                    update_doc,
                    updates.preferences.get("formDefaults"),
                    user_id=user_id,
                )
            # Update top-level preferences fields
            if "newsletterOptIn" in updates.preferences:
                update_doc["preferences.newsletterOptIn"] = updates.preferences["newsletterOptIn"]
            if "theme" in updates.preferences:
                update_doc["preferences.theme"] = updates.preferences["theme"]
        else:
            # If it's not a dict, replace the whole preferences object
            update_doc["preferences"] = updates.preferences
    if updates.avatarUrl is not None:
        update_doc["avatarUrl"] = updates.avatarUrl
    if updates.last_llm_used is not None:
        update_doc["last_llm_used"] = updates.last_llm_used

    log_letter_template_prefs_save_update_doc(
        user_id, update_doc, source="user_service.update_user"
    )

    try:
        result = collection.update_one(
            {"_id": user_id_obj},
            {"$set": update_doc}
        )
        
        if result.matched_count == 0:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="User not found"
            )
        
        # Return updated user
        updated_user = collection.find_one({"_id": user_id_obj})
        logger.info(f"User updated: {user_id}")
        return user_doc_to_response(updated_user)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating user: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to update user: {str(e)}"
        )


def delete_user(user_id: str) -> Dict:
    """Delete user"""
    if not is_connected():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database connection unavailable"
        )
    
    collection = get_collection(USERS_COLLECTION)
    if collection is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Failed to access users collection"
        )
    
    try:
        user_id_obj = ObjectId(user_id)
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid user ID format"
        )
    
    result = collection.delete_one({"_id": user_id_obj})
    
    if result.deleted_count == 0:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found"
        )
    
    logger.info(f"User deleted: {user_id}")
    return {"success": True, "message": "User deleted successfully"}


def login_user(login_data: UserLoginRequest) -> UserLoginResponse:
    """Authenticate user login"""
    if not is_connected():
        logger.error("Database connection unavailable when attempting login")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database connection unavailable. Please try again in a moment."
        )
    
    collection = get_collection(USERS_COLLECTION)
    if collection is None:
        logger.error("Failed to get users collection")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Failed to access users collection"
        )
    
    # Find user by email
    user = collection.find_one({"email": login_data.email})
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password"
        )
    
    # Inactive unless they only have a pending self-service deletion (isActive may be false then).
    if not user.get("account_deletion_pending") and not user.get("isActive", True):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is inactive"
        )

    # Verify password
    hashed_password_str = user.get("hashedPassword", "")
    if not verify_password(login_data.password, hashed_password_str):
        # Increment failed login attempts
        collection.update_one(
            {"_id": user["_id"]},
            {"$inc": {"failedLoginAttempts": 1}}
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password"
        )

    if user.get("account_deletion_pending"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=HTTP_DETAIL_PENDING_ACCOUNT_DELETION,
        )

    # Reset failed login attempts and update last login
    collection.update_one(
        {"_id": user["_id"]},
        {
            "$set": {
                "lastLogin": datetime.now(UTC),
                "failedLoginAttempts": 0,
                LAST_ACTIVITY_FIELD: datetime.now(UTC),
            }
        }
    )
    
    logger.info(f"User logged in: {login_data.email}")

    # Generate token fields expected by the frontend contract.
    user_id = str(user["_id"])
    access_token, access_ttl_seconds = issue_user_access_token(
        user_id, user.get("email")
    )
    refresh_token = issue_user_refresh_token(user_id, user.get("email"))

    files_list = list_user_resume_files_for_login(user_id)

    return UserLoginResponse(
        success=True,
        user=user_doc_to_response(user),
        message="Login successful",
        access_token=access_token,
        refresh_token=refresh_token,
        token_type="bearer",
        expires_in=access_ttl_seconds,
        files=files_list,
    )


def increment_llm_usage_count(
    user_id: str,
    llm_name: str,
    *,
    last_personality_profile_id: Optional[str] = None,
    last_personality_tone_display: Optional[str] = None,
    last_layout_format_id: Optional[str] = None,
    last_layout_format_display: Optional[str] = None,
) -> bool:
    """
    Increment the usage count for a specific LLM in the user's record.
    If the LLM doesn't exist in llm_counts, add it and set count to 1.
    Also updates the last_llm_used field to track the most recently used LLM.
    Optionally persists last personality (tone) and layout format selection under preferences.

    Args:
        user_id: User ID
        llm_name: Name of the LLM
        last_personality_profile_id: If set, stored at preferences.appSettings.last_personality_profile_used
        last_personality_tone_display: If set (with profile id), stored at preferences.formDefaults.tone
        last_layout_format_id: If set, stored at preferences.appSettings.last_layout_format_used
        last_layout_format_display: If set (with layout id), stored at preferences.formDefaults.layoutFormat

    Returns:
        True if successful, False otherwise
    """
    if not is_connected():
        logger.warning("Database connection unavailable. Cannot update LLM usage count.")
        return False
    
    collection = get_collection(USERS_COLLECTION)
    if collection is None:
        logger.warning("Failed to access users collection. Cannot update LLM usage count.")
        return False
    
    try:
        user_id_obj = ObjectId(user_id)
    except Exception:
        logger.warning(f"Invalid user ID format: {user_id}")
        return False
    
    try:
        user = collection.find_one({"_id": user_id_obj})
        if not user:
            logger.warning(f"User {user_id} not found. Cannot update LLM usage count.")
            return False
        
        # Read-modify-write llm_counts as a whole dict to avoid MongoDB dot-notation
        # interpreting dots in model names (e.g. "gpt-4.1") as nested paths.
        current_counts = user.get("llm_counts", {})
        if not isinstance(current_counts, dict):
            current_counts = {}
        current_counts[llm_name] = current_counts.get(llm_name, 0) + 1
        
        set_fields: Dict[str, Any] = {
            "llm_counts": current_counts,
            "last_llm_used": llm_name,
            # Keep settings default in sync so login restores the model that was actually used
            "preferences.appSettings.selectedModel": llm_name,
            "dateUpdated": datetime.now(UTC),
        }
        pid = (last_personality_profile_id or "").strip()
        if pid:
            set_fields["preferences.appSettings.last_personality_profile_used"] = pid
            tone_disp = (last_personality_tone_display or "").strip()
            if tone_disp:
                set_fields["preferences.formDefaults.tone"] = tone_disp
            logger.info(
                "Persisting last personality for user %s: profile_id=%s formDefaults.tone=%s",
                user_id,
                pid,
                tone_disp or "(id only)",
            )
        layout_id = (last_layout_format_id or "").strip()
        if layout_id:
            set_fields["preferences.appSettings.last_layout_format_used"] = layout_id
            layout_disp = (last_layout_format_display or "").strip()
            if layout_disp:
                set_fields["preferences.formDefaults.layoutFormat"] = layout_disp
            logger.info(
                "Persisting last layout format for user %s: layout_id=%s formDefaults.layoutFormat=%s",
                user_id,
                layout_id,
                layout_disp or "(id only)",
            )

        result = collection.update_one(
            {"_id": user_id_obj},
            {"$set": set_fields},
        )
        
        if result.matched_count > 0:
            count = current_counts[llm_name]
            if count == 1:
                logger.info(f"Initialized LLM count for {llm_name} to 1 for user {user_id}")
            else:
                logger.debug(f"Incremented LLM count for {llm_name} to {count} for user {user_id}")
            return True
        else:
            logger.warning(f"User {user_id} not found. Cannot update LLM usage count.")
            return False
            
    except Exception as e:
        logger.error(f"Error incrementing LLM usage count: {e}")
        return False


def decrement_generation_credits(user_id: str) -> bool:
    """
    Decrement generation credits for free users if the field exists.
    This is best-effort and intentionally non-fatal for generation flow.
    """
    if not is_connected():
        logger.warning("Database connection unavailable. Cannot decrement generation credits.")
        return False

    collection = get_collection(USERS_COLLECTION)
    if collection is None:
        logger.warning("Failed to access users collection. Cannot decrement generation credits.")
        return False

    try:
        user_id_obj = ObjectId(user_id)
    except Exception:
        logger.warning(f"Invalid user ID format: {user_id}")
        return False

    try:
        user = collection.find_one({"_id": user_id_obj})
        if not user:
            logger.warning(f"User {user_id} not found. Cannot decrement generation credits.")
            return False

        # Only apply to free users when generation_credits is tracked.
        if "generation_credits" not in user:
            logger.debug(f"User {user_id} has no generation_credits field; skipping decrement.")
            return True

        subscription_status = str(user.get("subscriptionStatus", "")).lower()
        if subscription_status == "active":
            logger.debug(f"User {user_id} has active subscription; skipping credit decrement.")
            return True

        current_credits = int(user.get("generation_credits", 0) or 0)
        if current_credits <= 0:
            logger.info(f"User {user_id} has no remaining generation credits.")
            return True

        result = collection.update_one(
            {"_id": user_id_obj, "generation_credits": {"$gt": 0}},
            {"$inc": {"generation_credits": -1}, "$set": {"dateUpdated": datetime.now(UTC)}},
        )
        if result.matched_count == 0:
            logger.info(f"No generation credit decrement applied for user {user_id}.")
            return True

        logger.info(f"Decremented generation credits for user {user_id}: {current_credits} -> {current_credits - 1}")
        return True
    except Exception as e:
        logger.error(f"Error decrementing generation credits for user {user_id}: {e}")
        return False


def set_linkedin_token(user_id: str, token_data: Dict) -> bool:
    """
    Store LinkedIn OAuth token data under user preferences.
    """
    if not is_connected():
        logger.warning("MongoDB not connected; cannot set LinkedIn token")
        return False

    collection = get_collection(USERS_COLLECTION)
    if collection is None:
        return False

    try:
        user_id_obj = ObjectId(user_id)
    except Exception:
        logger.warning("Invalid user_id for set_linkedin_token: %s", user_id)
        return False

    user = collection.find_one({"_id": user_id_obj})
    if not user:
        logger.warning("User not found for set_linkedin_token: %s", user_id)
        return False

    preferences = user.get("preferences") or {}
    if not isinstance(preferences, dict):
        preferences = {}
    preferences["linkedin"] = token_data

    result = collection.update_one(
        {"_id": user_id_obj},
        {"$set": {"preferences": preferences, "dateUpdated": datetime.now(UTC)}},
    )
    return result.matched_count > 0


def get_linkedin_token(user_id: str) -> Optional[Dict]:
    """
    Read LinkedIn OAuth token data from user preferences.
    """
    try:
        user = get_user_by_id(user_id)
        prefs = user.preferences or {}
        linkedin = prefs.get("linkedin")
        if isinstance(linkedin, dict) and linkedin.get("access_token"):
            return linkedin
    except Exception:
        pass
    return None


def normalize_email_for_lookup(email: str) -> str:
    return (email or "").strip().lower()


def _deep_merge_preferences(default: dict, provided: dict) -> dict:
    """Recursively merge provided dict into default dict."""
    result = default.copy()
    for key, value in provided.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = _deep_merge_preferences(result[key], value)
        else:
            result[key] = value
    return result


def _build_default_preferences_for_new_user() -> dict:
    personality_profiles = _load_default_personality_profiles()
    layout_formats = _load_default_layout_formats()
    default_model_for_user = (
        get_default_model_name_from_registry() or "claude-haiku-4-5"
    )
    return {
        "newsletterOptIn": False,
        "theme": "light",
        "appSettings": {
            "printProperties": {
                "margins": {
                    "top": 1.0,
                    "right": 0.75,
                    "bottom": 0.25,
                    "left": 0.75,
                },
                "fontFamily": "Georgia",
                "fontSize": 11.0,
                "lineHeight": 1.15,
                "pageSize": {"width": 8.5, "height": 11.0},
                "useDefaultFonts": False,
            },
            "personalityProfiles": personality_profiles,
            "layoutFormats": layout_formats,
            "selectedModel": default_model_for_user,
            "lastResumeUsed": None,
            "last_personality_profile_used": None,
            "last_layout_format_used": None,
            "letterTemplateAutoPick": True,
            "letterTemplateSelection": None,
        },
        "formDefaults": {
            "companyName": "",
            "hiringManager": "",
            "adSource": "",
            "jobDescription": "",
            "additionalInstructions": "",
            "tone": "Professional",
            "layoutFormat": "Standard Paragraph",
            "address": "",
            "phoneNumber": "",
            "resume": "",
        },
    }


def build_login_response_from_user_doc(
    user_doc: dict,
    *,
    message: str = "Login successful",
) -> UserLoginResponse:
    """Issue JWT-shaped tokens and user payload (same contract as password login)."""
    user_id = str(user_doc["_id"])
    access_token, access_ttl_seconds = issue_user_access_token(
        user_id, user_doc.get("email")
    )
    refresh_token = issue_user_refresh_token(user_id, user_doc.get("email"))
    files_list = list_user_resume_files_for_login(user_id)

    return UserLoginResponse(
        success=True,
        user=user_doc_to_response(user_doc),
        message=message,
        access_token=access_token,
        refresh_token=refresh_token,
        token_type="bearer",
        expires_in=access_ttl_seconds,
        files=files_list,
    )


def create_oauth_user_document(
    *,
    email: str,
    name: str,
    avatar_url: Optional[str],
    provider: str,
    subject: str,
    email_from_provider: Optional[str],
) -> dict:
    """Insert a new OAuth-only user and return the MongoDB document."""
    if not is_connected():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database connection unavailable",
        )

    collection = get_collection(USERS_COLLECTION)
    if collection is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Failed to access users collection",
        )

    normalized_email = normalize_email_for_lookup(email)
    pattern = f"^{re.escape(normalized_email)}$"
    existing = collection.find_one({"email": {"$regex": pattern, "$options": "i"}})
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="User with this email already exists",
        )

    now = datetime.now(UTC)
    final_preferences = _build_default_preferences_for_new_user()
    display_name = (name or "").strip() or normalized_email.split("@")[0]

    user_doc = {
        "name": display_name,
        "email": email.strip(),
        "hashedPassword": "",
        "isActive": True,
        "isEmailVerified": False,
        "oauthRegistrationPending": True,
        "termsOfServiceAcceptedAt": None,
        "roles": ["user"],
        "failedLoginAttempts": 0,
        "lastLogin": now,
        "passwordChangedAt": None,
        "avatarUrl": avatar_url,
        "dataUseSharingNoticeAcceptedAt": now,
        "phone": None,
        "address": {
            "street": None,
            "city": None,
            "state": None,
            "zip": None,
            "country": None,
        },
        "dateCreated": now,
        "dateUpdated": now,
        "llm_counts": {},
        "last_llm_used": None,
        "preferences": final_preferences,
        "subscriptionId": None,
        "subscriptionStatus": "free",
        "subscriptionPlan": "free",
        "subscriptionCurrentPeriodEnd": None,
        "lastPaymentDate": None,
        "stripeCustomerId": None,
        "generation_credits": 10,
        "max_credits": 10,
        "SMSOpt": "OUT",
        "SMSOptDate": None,
        "authProviders": [
            {
                "provider": provider,
                "subject": subject,
                "linkedAt": now,
                "emailFromProvider": email_from_provider,
            }
        ],
    }

    result = collection.insert_one(user_doc)
    user_doc["_id"] = result.inserted_id
    logger.info(
        "OAuth user created: %s (ID: %s, provider=%s)",
        user_doc["email"],
        result.inserted_id,
        provider,
    )
    return user_doc

