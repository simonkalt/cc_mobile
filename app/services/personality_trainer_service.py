"""
Personality Trainer: question bank, voice-answer sessions, and scoring.

FastAPI stays in the routers. This module can be imported on its own.
"""
from __future__ import annotations

import io
import json
import logging
import multiprocessing
import os
import re
from datetime import UTC, datetime, timedelta
from typing import Any, Optional

from bson import ObjectId

from app.core.config import settings
from app.db.mongodb import close_mongodb_connection, connect_to_mongodb, get_collection
from app.services.voice_metrics import (
    EMOTION_MODEL,
    empty_voice,
    measure_emotion_audio,
    measure_inflection_voice,
    words_per_minute,
)
from app.utils.user_helpers import USERS_COLLECTION, ai_profile_metric_fields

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
    preserved.update(ai_profile_metric_fields(existing_ai))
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
            "mode": "interview",
            "questions": questions,
            "answers": [],
            "createdAt": now,
            "updatedAt": now,
            "expiresAt": now + SESSION_TTL,
        }
    )
    doc = _collection(SESSIONS_COLLECTION).find_one({"_id": result.inserted_id})
    return _session_out(doc)


def create_modify_session(user_id: str) -> dict:
    """Open a seeded interview so the user can re-record individual answers.

    Reuses an unfinished modify session when one exists. Otherwise copies the
    newest assessment's transcripts into a fresh in-progress session.
    """
    existing = _newest_in_progress_session(user_id, mode="modify")
    if existing:
        return _session_out(existing)

    assessment = _newest_assessment(user_id)
    if not assessment:
        raise TrainerError("No completed interview is available to modify", 404)

    transcripts = [
        item
        for item in (assessment.get("transcripts") or [])
        if isinstance(item, dict) and (item.get("transcript") or "").strip()
    ]
    if not transcripts:
        raise TrainerError("No completed interview is available to modify", 404)
    transcripts.sort(key=lambda item: int(item.get("index") or 0))

    now = datetime.now(UTC)
    questions = []
    answers = []
    for item in transcripts:
        index = int(item.get("index") or 0)
        prompt = item.get("prompt") or ""
        transcript = (item.get("transcript") or "").strip()
        questions.append(
            {
                "index": index,
                "questionId": item.get("questionId") or "",
                "prompt": prompt,
            }
        )
        answer = {
            "index": index,
            "transcript": transcript,
            "durationSeconds": item.get("durationSeconds"),
        }
        voice = item.get("voice")
        if isinstance(voice, dict):
            answer["voice"] = voice
        answers.append(answer)

    result = _collection(SESSIONS_COLLECTION).insert_one(
        {
            "userId": user_id,
            "status": "in_progress",
            "mode": "modify",
            "sourceAssessmentId": str(assessment.get("_id")),
            "questions": questions,
            "answers": answers,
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


def find_resumable_session(user_id: str) -> Optional[dict]:
    """Newest in-progress interview, even when every question is answered.

    A fully answered session can still be unfinished if the completion call
    failed (for example the service restarted mid-request). Resuming it lets
    the client retry completion instead of making the user re-record answers
    that are already stored.
    """
    doc = _newest_in_progress_session(user_id)
    return _session_out(doc) if doc else None


def _newest_in_progress_session(
    user_id: str,
    *,
    mode: Optional[str] = None,
) -> Optional[dict]:
    query: dict[str, Any] = {"userId": user_id, "status": "in_progress"}
    if mode:
        query["mode"] = mode
    docs = list(_collection(SESSIONS_COLLECTION).find(query))
    docs.sort(
        key=lambda doc: _as_utc(doc.get("updatedAt") or doc.get("createdAt")),
        reverse=True,
    )
    now = datetime.now(UTC)
    for doc in docs:
        expires = doc.get("expiresAt")
        if isinstance(expires, datetime) and _as_utc(expires) < now:
            continue
        if doc.get("questions"):
            return doc
    return None


def _newest_assessment(user_id: str) -> Optional[dict]:
    docs = list(_collection(ASSESSMENTS_COLLECTION).find({"userId": user_id}))
    docs.sort(key=lambda doc: _as_utc(doc.get("createdAt")), reverse=True)
    return docs[0] if docs else None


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
    logger.info(
        "Personality trainer transcription finished: session=%s question=%s duration=%s",
        session_id,
        question_index,
        duration,
    )
    max_seconds = float(settings.PERSONALITY_TRAINER_MAX_SECONDS or 120)
    if duration is not None and float(duration) > max_seconds + _DURATION_GRACE_SECONDS:
        raise TrainerError("Recording is longer than 2 minutes", 400)
    text = (transcript or "").strip()
    if not text:
        raise TrainerError("No speech was detected in that recording", 400)
    duration_seconds = float(duration) if duration is not None else None
    voice = empty_voice()
    voice["wordsPerMinute"] = words_per_minute(text, duration_seconds)
    answers = [a for a in (doc.get("answers") or []) if a.get("index") != question_index]
    answers.append(
        {
            "index": question_index,
            "transcript": text,
            "durationSeconds": duration_seconds,
            "voice": voice,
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
        "durationSeconds": duration_seconds,
        "voice": voice,
    }


def _voice_analysis_enabled() -> bool:
    return (settings.PERSONALITY_TRAINER_VOICE_ANALYSIS or "1").strip() != "0"


def analyze_answer_voice(
    session_id: str,
    user_id: str,
    question_index: int,
    audio_bytes: bytes,
    filename: str,
    expected_transcript: str,
    duration_seconds: Optional[float],
) -> None:
    """Hand an accepted answer to a child process for voice measurement.

    The HTTP response has already been sent. Running librosa/torch inside the
    web process let a memory spike restart the whole service (every request
    then failed with 502 while it came back). In a child process the same
    spike at worst kills the child, and the interview flow is unaffected.
    """
    if not _voice_analysis_enabled():
        logger.info(
            "Personality trainer voice analysis disabled: session=%s question=%s",
            session_id,
            question_index,
        )
        return
    _spawn_voice_analysis(
        _run_answer_voice_analysis,
        session_id,
        user_id,
        question_index,
        audio_bytes,
        filename,
        expected_transcript,
        duration_seconds,
    )


def _spawn_voice_analysis(target, *args) -> None:
    """Start the analysis in a fresh interpreter; never run it in-process."""
    try:
        # "spawn" (not "fork") so the child imports cleanly and opens its own
        # Mongo connection instead of sharing the parent's pymongo socket.
        context = multiprocessing.get_context("spawn")
        process = context.Process(target=target, args=args, daemon=True)
        process.start()
        logger.info("Personality trainer voice analysis spawned: pid=%s", process.pid)
    except Exception:
        # In-process fallback would risk another restart of the web service.
        # The transcript is already stored, so skipping is safe.
        logger.warning(
            "Personality trainer voice analysis could not be spawned; skipping",
            exc_info=True,
        )


def _run_answer_voice_analysis(
    session_id: str,
    user_id: str,
    question_index: int,
    audio_bytes: bytes,
    filename: str,
    expected_transcript: str,
    duration_seconds: Optional[float],
) -> None:
    """Child-process body: measure one accepted answer, then exit."""
    logger.info(
        "Personality trainer voice analysis started: session=%s question=%s",
        session_id,
        question_index,
    )
    try:
        connect_to_mongodb()
    except Exception:
        logger.warning(
            "Personality trainer voice analysis could not connect to MongoDB",
            exc_info=True,
        )
        return
    try:
        voice = measure_inflection_voice(
            audio_bytes,
            filename or "answer.wav",
            expected_transcript,
            duration_seconds,
        )
        if not _store_answer_voice(
            session_id,
            user_id,
            question_index,
            expected_transcript,
            voice,
        ):
            logger.info(
                "Personality trainer voice analysis discarded after answer changed: "
                "session=%s question=%s",
                session_id,
                question_index,
            )
            return
        logger.info(
            "Personality trainer inflection analysis finished: session=%s question=%s",
            session_id,
            question_index,
        )

        emotion = measure_emotion_audio(audio_bytes, filename or "answer.wav")
        if emotion:
            voice["emotion"] = emotion
            voice["emotionModel"] = EMOTION_MODEL
            _store_answer_voice(
                session_id,
                user_id,
                question_index,
                expected_transcript,
                voice,
            )
        logger.info(
            "Personality trainer voice analysis finished: session=%s question=%s "
            "emotion=%s",
            session_id,
            question_index,
            voice.get("emotion"),
        )
    except Exception:
        # Voice analysis is supplemental. A model/download/decode failure must
        # never put the accepted transcript back into a loading state.
        logger.exception(
            "Personality trainer background voice analysis failed: session=%s question=%s",
            session_id,
            question_index,
        )
    finally:
        close_mongodb_connection()


def _store_answer_voice(
    session_id: str,
    user_id: str,
    question_index: int,
    expected_transcript: str,
    voice: dict,
) -> bool:
    """Persist current metrics without overwriting a later redo of the answer."""
    doc = _load_session(session_id, user_id)
    answers = list(doc.get("answers") or [])
    changed = False
    for answer in answers:
        if (
            isinstance(answer, dict)
            and answer.get("index") == question_index
            and answer.get("transcript") == expected_transcript
        ):
            answer["voice"] = dict(voice)
            changed = True
            break
    if not changed:
        return False
    _collection(SESSIONS_COLLECTION).update_one(
        {"_id": doc["_id"]},
        {"$set": {"answers": answers, "updatedAt": datetime.now(UTC)}},
    )

    # Completion may have happened while the model was loading. Keep the
    # durable assessment in sync when it already exists.
    assessment = _collection(ASSESSMENTS_COLLECTION).find_one(
        {"sessionId": session_id, "userId": user_id}
    )
    if assessment:
        transcripts = list(assessment.get("transcripts") or [])
        assessment_changed = False
        for item in transcripts:
            if (
                isinstance(item, dict)
                and item.get("index") == question_index
                and item.get("transcript") == expected_transcript
            ):
                item["voice"] = dict(voice)
                assessment_changed = True
                break
        if assessment_changed:
            _collection(ASSESSMENTS_COLLECTION).update_one(
                {"_id": assessment["_id"]},
                {"$set": {"transcripts": transcripts}},
            )
    return True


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
    score_pairs = []
    for question in questions:
        answer = answers.get(question.get("index")) or {}
        pair = {
            "index": question.get("index"),
            "prompt": question.get("prompt") or "",
            "transcript": answer.get("transcript") or "",
        }
        voice = answer.get("voice")
        if isinstance(voice, dict):
            pair["voice"] = voice
        pairs.append(pair)
        score_pairs.append(
            {
                "index": pair["index"],
                "prompt": pair["prompt"],
                "transcript": pair["transcript"],
            }
        )
    voice_note = _voice_note(list(answers.values()))
    traits, letter_instruction, model_used, overview = score_answers(
        score_pairs,
        model,
        voice_note,
    )
    # Always store the Big Five chart from scoring. Overview is requested every
    # time; voice metrics only enrich the wording when they already landed.
    chart_scores = _chart_scores(traits)
    profile = _upsert_ai_profile(
        user,
        letter_instruction,
        overview,
        chart_scores,
    )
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
    from app.utils.llm_utils import (
        gemini_api_key,
        resolve_anthropic_model,
        resolve_gemini_model,
    )

    gemini_model = resolve_gemini_model(model)
    if gemini_model:
        key = gemini_api_key()
        if not key:
            raise TrainerError("Scoring is not configured", 503)
        from google import genai

        client = genai.Client(api_key=key)
        prompt = "\n\n".join(
            f"{item.get('role', 'user')}: {item.get('content', '')}" for item in messages
        )
        response = client.models.generate_content(model=gemini_model, contents=prompt)
        return response.text or ""

    anthropic_model = resolve_anthropic_model(model)
    if anthropic_model:
        api_key = (settings.ANTHROPIC_API_KEY or "").strip()
        if not api_key:
            raise TrainerError("Scoring is not configured", 503)
        import anthropic

        client = anthropic.Anthropic(api_key=api_key)
        system_parts = [
            item.get("content", "")
            for item in messages
            if item.get("role") == "system"
        ]
        user_messages = [
            {"role": item.get("role", "user"), "content": item.get("content", "")}
            for item in messages
            if item.get("role") != "system"
        ]
        response = client.messages.create(
            model=anthropic_model,
            system="\n\n".join(system_parts),
            messages=user_messages or [{"role": "user", "content": ""}],
            max_tokens=1500,
            temperature=0.3,
        )
        return response.content[0].text or ""

    if is_grok_model(model) or (model or "").strip().lower() == "grok":
        return grok_chat_completions(
            messages, model=model, temperature=0.3, max_tokens=1500, timeout=120
        )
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


def score_answers(
    pairs: list[dict],
    model: str,
    voice_note: Optional[str] = None,
) -> tuple[dict, str, str, Optional[str]]:
    system = (
        "You score a spoken personality interview for a cover letter. "
        "Return one JSON object and no other text. "
        "bigFive has openness, conscientiousness, extraversion, agreeableness, "
        "and emotionalStability. Each is an object with score (0-100) and evidence "
        "(one short sentence from the answers). "
        "tone has formality, warmth, confidence, specificity, and humor as numbers 0-100. "
        "letterInstruction is written as orders to a cover-letter model: how to sound "
        "like this person, in second person to the writer model, with no mention of scores. "
        "overview is two to four sentences about this person, written for them to read. "
        "Use plain language. Do not include scores. Do not write instructions to a writer model."
    )
    if voice_note:
        system += " You may mention how they spoke, using the voice note."
        user_content = json.dumps(
            {"answers": pairs, "voiceNote": voice_note},
            ensure_ascii=False,
        )
    else:
        user_content = json.dumps({"answers": pairs}, ensure_ascii=False)
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": user_content},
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
    overview = None
    raw_overview = data.get("overview")
    if isinstance(raw_overview, str) and raw_overview.strip():
        overview = raw_overview.strip()
    return traits, instruction.strip(), model, overview


def _upsert_ai_profile(
    user: dict,
    description: str,
    overview: Optional[str] = None,
    big_five: Optional[dict] = None,
) -> dict:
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
    if isinstance(overview, str) and overview.strip():
        profile["overview"] = overview.strip()
    if isinstance(big_five, dict) and big_five:
        profile["traits"] = {"bigFive": big_five}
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


def _as_utc(value: Any) -> datetime:
    if not isinstance(value, datetime):
        return datetime.min.replace(tzinfo=UTC)
    return value if value.tzinfo else value.replace(tzinfo=UTC)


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
        "mode": doc.get("mode") or "interview",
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


def _chart_scores(traits: dict) -> dict:
    big_five = traits.get("bigFive") if isinstance(traits, dict) else None
    if not isinstance(big_five, dict):
        return {}
    scores = {}
    for key in _BIG_FIVE:
        item = big_five.get(key)
        if isinstance(item, dict):
            scores[key] = _clamp_score(item.get("score"))
        else:
            scores[key] = _clamp_score(item)
    return scores


def _voice_note(answers: list) -> Optional[str]:
    ranges = []
    means = []
    rates = []
    emotions = []
    measured = False
    for answer in answers:
        voice = answer.get("voice") if isinstance(answer, dict) else None
        if not isinstance(voice, dict):
            continue
        pitch_mean = voice.get("pitchHzMean")
        pitch_range = voice.get("pitchHzRange")
        if isinstance(pitch_mean, (int, float)) or isinstance(pitch_range, (int, float)):
            measured = True
        if isinstance(pitch_mean, (int, float)):
            means.append(float(pitch_mean))
        if isinstance(pitch_range, (int, float)):
            ranges.append(float(pitch_range))
        rate = voice.get("wordsPerMinute")
        if isinstance(rate, (int, float)):
            measured = True
            rates.append(float(rate))
        emotion = voice.get("emotion")
        if isinstance(emotion, str) and emotion.strip():
            measured = True
            emotions.append(emotion.strip())
    if not measured:
        return None
    parts = []
    if rates:
        parts.append(f"average speaking rate {round(sum(rates) / len(rates))} words per minute")
    if means:
        parts.append(f"average pitch {round(sum(means) / len(means))} Hz")
    if ranges:
        parts.append(f"average pitch range {round(sum(ranges) / len(ranges))} Hz")
    if emotions:
        parts.append(f"most common emotion {_most_common(emotions)}")
    return "; ".join(parts) if parts else "voice metrics were measured"


def _most_common(values: list[str]) -> str:
    counts: dict[str, int] = {}
    for value in values:
        counts[value] = counts.get(value, 0) + 1
    return max(counts, key=counts.get)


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
