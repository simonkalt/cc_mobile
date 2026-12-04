"""
Personality Trainer: question bank, voice-answer sessions, and scoring.

FastAPI stays in the routers. This module can be imported on its own.
"""
from __future__ import annotations

import io
import json
import logging
import os
import re
from datetime import UTC, datetime, timedelta
from typing import Any, Optional

from bson import ObjectId

from app.core.config import settings
from app.db.mongodb import get_collection
from app.utils.user_helpers import USERS_COLLECTION

logger = logging.getLogger(__name__)

QUESTIONS_COLLECTION = "personality_trainer_questions"
SESSIONS_COLLECTION = "personality_trainer_sessions"
ASSESSMENTS_COLLECTION = "personality_assessments"

AI_GENERATED_PROFILE_ID = "ai-generated-profile"
AI_GENERATED_PROFILE_NAME = "AI generated Profile"
SESSION_TTL = timedelta(hours=24)

# A finished 2:00 take can be a fraction over the countdown after encoding.
_DURATION_GRACE_SECONDS = 3.0

ALLOWED_AUDIO_TYPES = {
    "audio/m4a",
    "audio/mp4",
    "audio/wav",
    "audio/webm",
    "audio/mpeg",
    "audio/mp3",
    "audio/x-m4a",
    "audio/x-wav",
}

_EXT_TYPES = {
    ".m4a": "audio/m4a",
    ".mp4": "audio/mp4",
    ".wav": "audio/wav",
    ".webm": "audio/webm",
    ".mp3": "audio/mpeg",
    ".mpeg": "audio/mpeg",
}

SEED_QUESTIONS = [
    "Tell a story about a time you took responsibility for something that was going wrong. What did you do, and how did it turn out?",
    "Tell a story about a time you disagreed with someone you respected. How did you handle it?",
    "Tell a story about a time you had to learn something difficult. What kept you going?",
    "Tell a story about a time you helped someone else succeed, even when it was not your job.",
    "Tell a story about a time you chose a less obvious path. Why did you choose it, and what happened?",
]

_BIG_FIVE = (
    "openness",
    "conscientiousness",
    "extraversion",
    "agreeableness",
    "emotionalStability",
)
_TONE = ("formality", "warmth", "confidence", "specificity", "humor")


class TrainerError(Exception):
    def __init__(self, detail: str, status_code: int = 400):
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


def merge_ai_generated_profile(existing: Any, incoming: list) -> list:
    """Keep the stored AI generated profile when a settings save replaces the list."""
    if not isinstance(existing, list):
        existing = []
    if not isinstance(incoming, list):
        incoming = []
    existing_ai = None
    for profile in existing:
        if isinstance(profile, dict) and profile.get("id") == AI_GENERATED_PROFILE_ID:
            existing_ai = profile
            break
    if not existing_ai:
        return incoming
    preserved = {
        "id": AI_GENERATED_PROFILE_ID,
        "name": AI_GENERATED_PROFILE_NAME,
        "description": existing_ai.get("description") or "",
    }
    rest = [
        profile
        for profile in incoming
        if not (isinstance(profile, dict) and profile.get("id") == AI_GENERATED_PROFILE_ID)
    ]
    return [preserved, *rest]


def seed_questions_if_empty() -> None:
    coll = _collection(QUESTIONS_COLLECTION)
    if coll.count_documents({}) > 0:
        return
    now = datetime.now(UTC)
    for index, prompt in enumerate(SEED_QUESTIONS, start=1):
        coll.insert_one(
            {
                "prompt": prompt,
                "sortOrder": index,
                "active": True,
                "createdAt": now,
                "updatedAt": now,
            }
        )
    logger.info("Seeded %s personality trainer questions", len(SEED_QUESTIONS))


def list_questions() -> list[dict]:
    seed_questions_if_empty()
    coll = _collection(QUESTIONS_COLLECTION)
    docs = list(coll.find({}))
    docs.sort(key=_question_sort_key)
    return [_question_out(doc) for doc in docs]


def create_question(prompt: str, sort_order: Optional[int] = None, active: bool = True) -> dict:
    text = _require_prompt(prompt)
    coll = _collection(QUESTIONS_COLLECTION)
    seed_questions_if_empty()
    if sort_order is None:
        existing = list(coll.find({}))
        sort_order = max((int(doc.get("sortOrder") or 0) for doc in existing), default=0) + 1
    now = datetime.now(UTC)
    result = coll.insert_one(
        {
            "prompt": text,
            "sortOrder": int(sort_order),
            "active": bool(active),
            "createdAt": now,
            "updatedAt": now,
        }
    )
    doc = coll.find_one({"_id": result.inserted_id})
    return _question_out(doc)


def update_question(
    question_id: str,
    *,
    prompt: Optional[str] = None,
    sort_order: Optional[int] = None,
    active: Optional[bool] = None,
) -> dict:
    coll = _collection(QUESTIONS_COLLECTION)
    oid = _object_id(question_id, "Question not found")
    updates: dict[str, Any] = {"updatedAt": datetime.now(UTC)}
    if prompt is not None:
        updates["prompt"] = _require_prompt(prompt)
    if sort_order is not None:
        updates["sortOrder"] = int(sort_order)
    if active is not None:
        updates["active"] = bool(active)
    result = coll.update_one({"_id": oid}, {"$set": updates})
    if getattr(result, "matched_count", 0) < 1:
        raise TrainerError("Question not found", 404)
    doc = coll.find_one({"_id": oid})
    if not doc:
        raise TrainerError("Question not found", 404)
    return _question_out(doc)


def delete_question(question_id: str) -> None:
    coll = _collection(QUESTIONS_COLLECTION)
    oid = _object_id(question_id, "Question not found")
    result = coll.delete_one({"_id": oid})
    if getattr(result, "deleted_count", 0) < 1:
        raise TrainerError("Question not found", 404)


def create_session(user_id: str) -> dict:
    seed_questions_if_empty()
    active = _active_question_docs()
    if not active:
        raise TrainerError("No interview questions are active", 400)
    now = datetime.now(UTC)
    questions = [
        {
            "index": index,
            "questionId": str(doc["_id"]),
            "prompt": doc.get("prompt") or "",
        }
        for index, doc in enumerate(active)
    ]
    result = _collection(SESSIONS_COLLECTION).insert_one(
        {
            "userId": user_id,
            "status": "in_progress",
            "questions": questions,
            "answers": [],
            "createdAt": now,
            "updatedAt": now,
            "expiresAt": now + SESSION_TTL,
        }
    )
    doc = _collection(SESSIONS_COLLECTION).find_one({"_id": result.inserted_id})
    return _session_out(doc)


def get_session(session_id: str, user_id: str) -> dict:
    doc = _load_session(session_id, user_id)
    _reject_if_expired(doc)
    return _session_out(doc)


def submit_answer(
    session_id: str,
    user_id: str,
    question_index: int,
    audio_bytes: bytes,
    content_type: str,
    filename: str,
) -> dict:
    doc = _load_session(session_id, user_id)
    _reject_if_expired(doc)
    if doc.get("status") != "in_progress":
        raise TrainerError("This interview is already complete", 409)
    questions = doc.get("questions") or []
    if not any(q.get("index") == question_index for q in questions):
        raise TrainerError("That question is not part of this interview", 400)
    if not audio_bytes:
        raise TrainerError("Audio file is empty", 400)
    max_bytes = int(settings.PERSONALITY_TRAINER_MAX_BYTES or 16 * 1024 * 1024)
    if len(audio_bytes) > max_bytes:
        logger.info(
            "Personality trainer audio rejected: %s bytes over limit %s",
            len(audio_bytes),
            max_bytes,
        )
        raise TrainerError("Audio file is too large", 400)
    normalized_type = _normalize_audio_type(content_type, filename)
    transcript, duration = transcribe_audio(audio_bytes, filename or "answer.wav", normalized_type)
    max_seconds = float(settings.PERSONALITY_TRAINER_MAX_SECONDS or 120)
    if duration is not None and float(duration) > max_seconds + _DURATION_GRACE_SECONDS:
        raise TrainerError("Recording is longer than 2 minutes", 400)
    text = (transcript or "").strip()
    if not text:
        raise TrainerError("No speech was detected in that recording", 400)
    answers = [a for a in (doc.get("answers") or []) if a.get("index") != question_index]
    answers.append(
        {
            "index": question_index,
            "transcript": text,
            "durationSeconds": float(duration) if duration is not None else None,
        }
    )
    answers.sort(key=lambda item: item.get("index", 0))
    _collection(SESSIONS_COLLECTION).update_one(
        {"_id": doc["_id"]},
        {"$set": {"answers": answers, "updatedAt": datetime.now(UTC)}},
    )
    return {
        "index": question_index,
        "transcript": text,
        "durationSeconds": float(duration) if duration is not None else None,
    }


def complete_session(session_id: str, user_id: str) -> dict:
    doc = _load_session(session_id, user_id)
    if doc.get("status") == "completed" and isinstance(doc.get("result"), dict):
        return doc["result"]
    _reject_if_expired(doc)
    questions = doc.get("questions") or []
    answers = {a.get("index"): a for a in (doc.get("answers") or [])}
    missing = [
        q.get("index")
        for q in questions
        if not (answers.get(q.get("index")) or {}).get("transcript")
    ]
    if missing:
        raise TrainerError("Answer every question before finishing the interview", 400)
    user = _load_user(user_id)
    model = _selected_model(user)
    pairs = []
    for question in questions:
        answer = answers.get(question.get("index")) or {}
        pairs.append(
            {
                "index": question.get("index"),
                "prompt": question.get("prompt") or "",
                "transcript": answer.get("transcript") or "",
            }
        )
    traits, letter_instruction, model_used = score_answers(pairs, model)
    profile = _upsert_ai_profile(user, letter_instruction)
    now = datetime.now(UTC)
    _collection(ASSESSMENTS_COLLECTION).insert_one(
        {
            "userId": user_id,
            "profileId": AI_GENERATED_PROFILE_ID,
            "sessionId": str(doc["_id"]),
            "traits": traits,
            "transcripts": pairs,
            "modelId": model_used,
            "transcribeModel": settings.PERSONALITY_TRAINER_TRANSCRIBE_MODEL or "whisper-1",
            "createdAt": now,
        }
    )
    result = {
        "sessionId": str(doc["_id"]),
        "status": "completed",
        "profile": profile,
        "traits": traits,
    }
    _collection(SESSIONS_COLLECTION).update_one(
        {"_id": doc["_id"]},
        {
            "$set": {
                "status": "completed",
                "result": result,
                "updatedAt": now,
            }
        },
    )
    _invalidate_profile_cache(user)
    return result


def transcribe_audio(audio_bytes: bytes, filename: str, content_type: str) -> tuple[str, Optional[float]]:
    api_key = (settings.OPENAI_API_KEY or "").strip()
    if not api_key:
        raise TrainerError("Transcription is not configured", 503)
    try:
        from openai import OpenAI
    except ImportError as exc:
        raise TrainerError("Transcription is not available", 503) from exc
    client = OpenAI(api_key=api_key, timeout=90.0)
    model = (settings.PERSONALITY_TRAINER_TRANSCRIBE_MODEL or "whisper-1").strip()
    try:
        response = client.audio.transcriptions.create(
            model=model,
            file=(filename, io.BytesIO(audio_bytes), content_type),
            response_format="verbose_json",
        )
    except Exception as exc:
        logger.exception("Personality trainer transcription failed")
        raise TrainerError(
            "That recording could not be transcribed. Try again.",
            502,
        ) from exc
    if isinstance(response, dict):
        text = response.get("text") or ""
        duration = response.get("duration")
    else:
        text = getattr(response, "text", "") or ""
        duration = getattr(response, "duration", None)
    return text, float(duration) if duration is not None else None


def chat_completion(model: str, messages: list[dict]) -> str:
    from app.utils.grok_client import grok_chat_completions, is_grok_model
    from app.utils.openrouter_client import openrouter_chat, openrouter_configured, use_openrouter

    if use_openrouter() and openrouter_configured():
        return openrouter_chat(
            app_model=model,
            messages=messages,
            temperature=0.3,
            max_tokens=1500,
            timeout=120,
        )
    if is_grok_model(model) or (model or "").strip().lower() == "grok":
        return grok_chat_completions(messages, temperature=0.3, max_tokens=1500, timeout=120)
    api_key = (settings.OPENAI_API_KEY or "").strip()
    if not api_key:
        raise TrainerError("Scoring is not configured", 503)
    from openai import OpenAI

    client = OpenAI(api_key=api_key)
    response = client.chat.completions.create(
        model=model or "gpt-5.5",
        messages=messages,
        temperature=0.3,
        max_tokens=1500,
    )
    content = response.choices[0].message.content
    return content or ""


def score_answers(pairs: list[dict], model: str) -> tuple[dict, str, str]:
    payload = json.dumps(pairs, ensure_ascii=False)
    messages = [
        {
            "role": "system",
            "content": (
                "You score a spoken personality interview for a cover letter. "
                "Return one JSON object and no other text. "
                "bigFive has openness, conscientiousness, extraversion, agreeableness, "
                "and emotionalStability. Each is an object with score (0-100) and evidence "
                "(one short sentence from the answers). "
                "tone has formality, warmth, confidence, specificity, and humor as numbers 0-100. "
                "letterInstruction is written as orders to a cover-letter model: how to sound "
                "like this person, in second person to the writer model, with no mention of scores."
            ),
        },
        {"role": "user", "content": payload},
    ]
    raw = chat_completion(model, messages)
    try:
        data = _parse_json_object(raw)
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        logger.warning("Personality trainer scoring returned invalid JSON: %s", exc)
        raise TrainerError("Could not score this interview", 502) from exc
    traits = {
        "bigFive": _normalize_big_five(data.get("bigFive")),
        "tone": _normalize_tone(data.get("tone")),
    }
    instruction = data.get("letterInstruction")
    if not isinstance(instruction, str) or not instruction.strip():
        raise TrainerError("Could not score this interview", 502)
    return traits, instruction.strip(), model


def _upsert_ai_profile(user: dict, description: str) -> dict:
    prefs = user.get("preferences") if isinstance(user.get("preferences"), dict) else {}
    app_settings = prefs.get("appSettings") if isinstance(prefs.get("appSettings"), dict) else {}
    profiles = app_settings.get("personalityProfiles")
    if not isinstance(profiles, list):
        profiles = []
    profile = {
        "id": AI_GENERATED_PROFILE_ID,
        "name": AI_GENERATED_PROFILE_NAME,
        "description": description,
    }
    replaced = False
    updated: list[dict] = []
    for item in profiles:
        if isinstance(item, dict) and item.get("id") == AI_GENERATED_PROFILE_ID:
            updated.append(profile)
            replaced = True
        elif isinstance(item, dict):
            updated.append(
                {
                    "id": item.get("id", ""),
                    "name": item.get("name", ""),
                    "description": item.get("description", ""),
                }
            )
    if not replaced:
        updated.append(profile)
    _collection(USERS_COLLECTION).update_one(
        {"_id": user["_id"]},
        {
            "$set": {
                "preferences.appSettings.personalityProfiles": updated,
                "dateUpdated": datetime.now(UTC),
            }
        },
    )
    return profile


def _invalidate_profile_cache(user: dict) -> None:
    try:
        from app.services.cover_letter_service import invalidate_user_profile_cache

        email = user.get("email")
        invalidate_user_profile_cache(
            user_id=str(user["_id"]),
            user_email=email if isinstance(email, str) else None,
        )
    except Exception:
        logger.warning("Could not clear the cover-letter profile cache", exc_info=True)


def _selected_model(user: dict) -> str:
    try:
        model = user["preferences"]["appSettings"]["selectedModel"]
    except Exception:
        model = None
    if isinstance(model, str) and model.strip():
        return model.strip()
    return "gpt-5.5"


def _load_user(user_id: str) -> dict:
    oid = _object_id(user_id, "User not found")
    user = _collection(USERS_COLLECTION).find_one({"_id": oid})
    if not user:
        raise TrainerError("User not found", 404)
    return user


def _active_question_docs() -> list[dict]:
    docs = [
        doc
        for doc in list(_collection(QUESTIONS_COLLECTION).find({}))
        if doc.get("active", True) and (doc.get("prompt") or "").strip()
    ]
    docs.sort(key=_question_sort_key)
    return docs


def _load_session(session_id: str, user_id: str) -> dict:
    oid = _object_id(session_id, "Interview session not found")
    doc = _collection(SESSIONS_COLLECTION).find_one({"_id": oid})
    if not doc or doc.get("userId") != user_id:
        raise TrainerError("Interview session not found", 404)
    return doc


def _reject_if_expired(doc: dict) -> None:
    if doc.get("status") == "completed":
        return
    expires = doc.get("expiresAt")
    if isinstance(expires, datetime):
        exp = expires if expires.tzinfo else expires.replace(tzinfo=UTC)
        if exp < datetime.now(UTC):
            raise TrainerError("This interview session has expired. Start a new one.", 410)


def _session_out(doc: dict) -> dict:
    answers = {a.get("index"): a for a in (doc.get("answers") or []) if isinstance(a, dict)}
    questions = []
    for question in doc.get("questions") or []:
        answer = answers.get(question.get("index"))
        questions.append(
            {
                "index": question.get("index"),
                "questionId": question.get("questionId"),
                "prompt": question.get("prompt") or "",
                "answered": bool(answer and answer.get("transcript")),
                "transcript": (answer or {}).get("transcript"),
            }
        )
    return {
        "sessionId": str(doc["_id"]),
        "status": doc.get("status") or "in_progress",
        "questions": questions,
        "expiresAt": _iso(doc.get("expiresAt")),
    }


def _question_out(doc: dict) -> dict:
    return {
        "id": str(doc["_id"]),
        "prompt": doc.get("prompt") or "",
        "sortOrder": int(doc.get("sortOrder") or 0),
        "active": bool(doc.get("active", True)),
        "createdAt": _iso(doc.get("createdAt")),
        "updatedAt": _iso(doc.get("updatedAt")),
    }


def _question_sort_key(doc: dict) -> tuple:
    order = doc.get("sortOrder")
    if not isinstance(order, (int, float)):
        order = 0
    return (int(order), str(doc.get("_id")))


def _collection(name: str):
    coll = get_collection(name)
    if coll is None:
        raise TrainerError("Database is not available", 503)
    return coll


def _object_id(value: str, missing_detail: str) -> ObjectId:
    try:
        return ObjectId(value)
    except Exception as exc:
        raise TrainerError(missing_detail, 404) from exc


def _require_prompt(prompt: str) -> str:
    text = (prompt or "").strip()
    if not text:
        raise TrainerError("Prompt is required", 400)
    return text


def _normalize_audio_type(content_type: str, filename: str) -> str:
    base = (content_type or "").split(";")[0].strip().lower()
    if base in ALLOWED_AUDIO_TYPES:
        return base
    ext = os.path.splitext(filename or "")[1].lower()
    mapped = _EXT_TYPES.get(ext)
    if mapped:
        return mapped
    raise TrainerError("Unsupported audio type", 400)


def _parse_json_object(raw: str) -> dict:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start < 0 or end <= start:
            raise
        data = json.loads(text[start : end + 1])
    if not isinstance(data, dict):
        raise TypeError("Scoring result was not an object")
    return data


def _clamp_score(value: Any) -> int:
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = 0
    return max(0, min(100, int(round(number))))


def _normalize_big_five(raw: Any) -> dict:
    source = raw if isinstance(raw, dict) else {}
    out = {}
    for key in _BIG_FIVE:
        item = source.get(key)
        if isinstance(item, dict):
            evidence = item.get("evidence") if isinstance(item.get("evidence"), str) else ""
            score = _clamp_score(item.get("score"))
        else:
            evidence = ""
            score = _clamp_score(item)
        out[key] = {"score": score, "evidence": evidence.strip()}
    return out


def _normalize_tone(raw: Any) -> dict:
    source = raw if isinstance(raw, dict) else {}
    out = {}
    for key in _TONE:
        item = source.get(key)
        if isinstance(item, dict):
            out[key] = _clamp_score(item.get("score"))
        else:
            out[key] = _clamp_score(item)
    return out


def _iso(value: Any) -> Optional[str]:
    if isinstance(value, datetime):
        return value.isoformat()
    return None
