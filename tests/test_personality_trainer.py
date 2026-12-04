"""Personality trainer sessions, scoring, and the question bank."""
from __future__ import annotations

import copy
import math
import os
import struct
import subprocess
import tempfile
import unittest
import wave
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from bson import ObjectId

from app.services.personality_trainer_service import (
    AI_GENERATED_PROFILE_ID,
    AI_GENERATED_PROFILE_NAME,
    SEED_QUESTIONS,
    TrainerError,
    _run_answer_voice_analysis,
    analyze_answer_voice,
    complete_session,
    create_modify_session,
    create_session,
    delete_question,
    find_resumable_session,
    list_questions,
    merge_ai_generated_profile,
    seed_questions_if_empty,
    submit_answer,
    update_question,
)
from app.services.voice_metrics import measure_inflection, measure_voice, parse_emotion_tag
from app.utils.user_helpers import normalize_personality_profiles, user_doc_to_response
from app.services.personality_trainer_service import (
    ASSESSMENTS_COLLECTION,
    QUESTIONS_COLLECTION,
    SESSIONS_COLLECTION,
)
from app.utils.user_helpers import USERS_COLLECTION


def _match(doc, query):
    if not query:
        return True
    for key, expected in query.items():
        if doc.get(key) != expected:
            return False
    return True


def _set_path(doc, path, value):
    parts = path.split(".")
    cursor = doc
    for part in parts[:-1]:
        nxt = cursor.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cursor[part] = nxt
        cursor = nxt
    cursor[parts[-1]] = copy.deepcopy(value)


class MemCursor:
    def __init__(self, docs):
        self.docs = docs

    def __iter__(self):
        return iter(self.docs)


class MemColl:
    def __init__(self):
        self.docs = []

    def find_one(self, query):
        for doc in self.docs:
            if _match(doc, query):
                return doc
        return None

    def find(self, query=None):
        return MemCursor([doc for doc in self.docs if _match(doc, query or {})])

    def insert_one(self, doc):
        stored = copy.deepcopy(doc)
        stored.setdefault("_id", ObjectId())
        self.docs.append(stored)
        return SimpleNamespace(inserted_id=stored["_id"])

    def update_one(self, query, update):
        for doc in self.docs:
            if _match(doc, query):
                for path, value in (update.get("$set") or {}).items():
                    _set_path(doc, path, value)
                return SimpleNamespace(matched_count=1, modified_count=1)
        return SimpleNamespace(matched_count=0, modified_count=0)

    def delete_one(self, query):
        for index, doc in enumerate(self.docs):
            if _match(doc, query):
                self.docs.pop(index)
                return SimpleNamespace(deleted_count=1)
        return SimpleNamespace(deleted_count=0)

    def count_documents(self, query=None):
        return sum(1 for doc in self.docs if _match(doc, query or {}))


SCORE_JSON = """
{
  "bigFive": {
    "openness": {"score": 80, "evidence": "Chose a less obvious path."},
    "conscientiousness": {"score": 70, "evidence": "Took responsibility."},
    "extraversion": {"score": 40, "evidence": "Spoke carefully."},
    "agreeableness": {"score": 75, "evidence": "Helped someone else."},
    "emotionalStability": {"score": 60, "evidence": "Kept going."}
  },
  "tone": {
    "formality": 55,
    "warmth": 80,
    "confidence": 65,
    "specificity": 70,
    "humor": 20
  },
  "letterInstruction": "Write in a warm, specific voice. Prefer concrete stories over slogans.",
  "overview": "You tell specific stories and stay with a problem until it is finished."
}
"""


class PersonalityTrainerTests(unittest.TestCase):
    def setUp(self):
        self.cols = {
            QUESTIONS_COLLECTION: MemColl(),
            SESSIONS_COLLECTION: MemColl(),
            ASSESSMENTS_COLLECTION: MemColl(),
            USERS_COLLECTION: MemColl(),
        }
        self.user_id = ObjectId()
        self.cols[USERS_COLLECTION].insert_one(
            {
                "_id": self.user_id,
                "email": "person@example.com",
                "preferences": {
                    "appSettings": {
                        "selectedModel": "gpt-5.5",
                        "personalityProfiles": [
                            {
                                "id": "professional-default",
                                "name": "Professional",
                                "description": "Be professional.",
                            }
                        ],
                        "last_personality_profile_used": "professional-default",
                    }
                },
            }
        )
        self.patches = [
            patch(
                "app.services.personality_trainer_service.get_collection",
                side_effect=lambda name=None: self.cols.get(name),
            ),
            patch(
                "app.services.personality_trainer_service.transcribe_audio",
                return_value=("I took the lead when the launch slipped.", 30.0),
            ),
            patch(
                "app.services.personality_trainer_service.chat_completion",
                return_value=SCORE_JSON,
            ),
            patch(
                "app.services.cover_letter_service.invalidate_user_profile_cache",
            ),
        ]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)

    def test_seed_inserts_five_questions_once(self):
        seed_questions_if_empty()
        questions = list_questions()
        self.assertEqual(len(questions), 5)
        self.assertEqual([q["prompt"] for q in questions], SEED_QUESTIONS)
        self.assertTrue(all(q["active"] for q in questions))
        seed_questions_if_empty()
        self.assertEqual(len(list_questions()), 5)

    def test_session_keeps_prompts_after_question_edits(self):
        session = create_session(str(self.user_id))
        original = session["questions"][0]["prompt"]
        question_id = session["questions"][0]["questionId"]
        update_question(question_id, prompt="A different question?", active=False)
        kept = self.cols[SESSIONS_COLLECTION].find_one(
            {"_id": ObjectId(session["sessionId"])}
        )
        self.assertEqual(kept["questions"][0]["prompt"], original)
        self.assertEqual(len(kept["questions"]), 5)
        later = create_session(str(self.user_id))
        self.assertEqual(len(later["questions"]), 4)
        self.assertNotIn(question_id, [q["questionId"] for q in later["questions"]])

    def test_browser_rate_answer_under_two_minutes_is_accepted(self):
        # 0:29 left on the 2:00 clock is ~91s. At 48 kHz 16-bit mono that is
        # over the old 8 MB cap and was rejected before transcription.
        session = create_session(str(self.user_id))
        audio = bytes(91 * 48000 * 2)
        answer = submit_answer(
            session["sessionId"],
            str(self.user_id),
            0,
            audio,
            "audio/wav",
            "answer.wav",
        )
        self.assertEqual(answer["transcript"], "I took the lead when the launch slipped.")

    def test_audio_over_byte_cap_is_rejected(self):
        session = create_session(str(self.user_id))
        with patch(
            "app.services.personality_trainer_service.settings.PERSONALITY_TRAINER_MAX_BYTES",
            8,
        ):
            with self.assertRaises(TrainerError) as caught:
                submit_answer(
                    session["sessionId"],
                    str(self.user_id),
                    0,
                    b"0123456789",
                    "audio/wav",
                    "answer.wav",
                )
        self.assertIn("too large", caught.exception.detail)

    def test_resumable_session_is_the_unfinished_interview(self):
        session = create_session(str(self.user_id))
        found = find_resumable_session(str(self.user_id))
        self.assertEqual(found["sessionId"], session["sessionId"])
        self.assertTrue(any(not question["answered"] for question in found["questions"]))

        submit_answer(
            session["sessionId"],
            str(self.user_id),
            session["questions"][0]["index"],
            b"audio-bytes",
            "audio/wav",
            "answer.wav",
        )
        partial = find_resumable_session(str(self.user_id))
        self.assertEqual(partial["sessionId"], session["sessionId"])
        self.assertTrue(partial["questions"][0]["answered"])
        self.assertTrue(any(not question["answered"] for question in partial["questions"]))

        for question in session["questions"][1:]:
            submit_answer(
                session["sessionId"],
                str(self.user_id),
                question["index"],
                b"audio-bytes",
                "audio/wav",
                "answer.wav",
            )
        # All answers stored but completion never landed (e.g. the 502 after
        # "Saving your profile..."). The interview must still be resumable so
        # the client can retry completion instead of re-recording.
        unfinished = find_resumable_session(str(self.user_id))
        self.assertIsNotNone(unfinished)
        self.assertEqual(unfinished["sessionId"], session["sessionId"])
        self.assertTrue(all(q["answered"] for q in unfinished["questions"]))

        complete_session(session["sessionId"], str(self.user_id))
        self.assertIsNone(find_resumable_session(str(self.user_id)))

    def test_voice_analysis_spawns_a_child_process(self):
        session = create_session(str(self.user_id))
        answer = submit_answer(
            session["sessionId"],
            str(self.user_id),
            session["questions"][0]["index"],
            b"audio-bytes",
            "audio/wav",
            "answer.wav",
        )
        with (
            patch(
                "app.services.personality_trainer_service._spawn_voice_analysis",
            ) as spawn,
            patch(
                "app.services.personality_trainer_service.measure_inflection_voice",
            ) as measure_inflection,
            patch(
                "app.services.personality_trainer_service.measure_emotion_audio",
            ) as measure_emotion,
        ):
            analyze_answer_voice(
                session["sessionId"],
                str(self.user_id),
                session["questions"][0]["index"],
                b"audio-bytes",
                "answer.wav",
                answer["transcript"],
                answer["durationSeconds"],
            )
        # The web process never measures audio itself; the child does.
        spawn.assert_called_once()
        self.assertEqual(spawn.call_args.args[0], _run_answer_voice_analysis)
        measure_inflection.assert_not_called()
        measure_emotion.assert_not_called()

    def test_voice_analysis_flag_off_skips_spawn(self):
        session = create_session(str(self.user_id))
        answer = submit_answer(
            session["sessionId"],
            str(self.user_id),
            session["questions"][0]["index"],
            b"audio-bytes",
            "audio/wav",
            "answer.wav",
        )
        with (
            patch(
                "app.services.personality_trainer_service.settings.PERSONALITY_TRAINER_VOICE_ANALYSIS",
                "0",
            ),
            patch(
                "app.services.personality_trainer_service._spawn_voice_analysis",
            ) as spawn,
        ):
            analyze_answer_voice(
                session["sessionId"],
                str(self.user_id),
                session["questions"][0]["index"],
                b"audio-bytes",
                "answer.wav",
                answer["transcript"],
                answer["durationSeconds"],
            )
        spawn.assert_not_called()

    def test_modify_session_is_seeded_from_last_assessment(self):
        session = create_session(str(self.user_id))
        for question in session["questions"]:
            submit_answer(
                session["sessionId"],
                str(self.user_id),
                question["index"],
                b"audio-bytes",
                "audio/wav",
                "answer.wav",
            )
        complete_session(session["sessionId"], str(self.user_id))

        modify = create_modify_session(str(self.user_id))
        self.assertEqual(modify["mode"], "modify")
        self.assertTrue(all(question["answered"] for question in modify["questions"]))
        self.assertTrue(
            all((question.get("transcript") or "").strip() for question in modify["questions"])
        )
        again = create_modify_session(str(self.user_id))
        self.assertEqual(again["sessionId"], modify["sessionId"])

    def test_expired_interview_is_not_resumable(self):
        session = create_session(str(self.user_id))
        stored = self.cols[SESSIONS_COLLECTION].find_one(
            {"_id": ObjectId(session["sessionId"])}
        )
        stored["expiresAt"] = datetime.now(UTC) - timedelta(hours=1)
        self.assertIsNone(find_resumable_session(str(self.user_id)))

    def test_overlong_audio_is_rejected_and_not_stored(self):
        session = create_session(str(self.user_id))
        with patch(
            "app.services.personality_trainer_service.transcribe_audio",
            return_value=("too long", 180.0),
        ):
            with self.assertRaises(TrainerError) as caught:
                submit_answer(
                    session["sessionId"],
                    str(self.user_id),
                    0,
                    b"audio-bytes",
                    "audio/wav",
                    "answer.wav",
                )
        self.assertIn("2 minutes", caught.exception.detail)
        stored = self.cols[SESSIONS_COLLECTION].find_one(
            {"_id": ObjectId(session["sessionId"])}
        )
        self.assertEqual(stored["answers"], [])

    def test_complete_requires_every_answer_then_upserts_one_profile(self):
        session = create_session(str(self.user_id))
        with self.assertRaises(TrainerError):
            complete_session(session["sessionId"], str(self.user_id))

        for question in session["questions"]:
            submit_answer(
                session["sessionId"],
                str(self.user_id),
                question["index"],
                b"audio-bytes",
                "audio/wav",
                "answer.wav",
            )

        first = complete_session(session["sessionId"], str(self.user_id))
        second = complete_session(session["sessionId"], str(self.user_id))

        self.assertEqual(first["profile"]["id"], AI_GENERATED_PROFILE_ID)
        self.assertEqual(first["profile"]["name"], AI_GENERATED_PROFILE_NAME)
        self.assertEqual(
            first["profile"]["description"],
            "Write in a warm, specific voice. Prefer concrete stories over slogans.",
        )
        self.assertEqual(
            first["profile"]["overview"],
            "You tell specific stories and stay with a problem until it is finished.",
        )
        self.assertEqual(first["profile"]["traits"]["bigFive"]["openness"], 80)
        self.assertEqual(first, second)

        user = self.cols[USERS_COLLECTION].find_one({"_id": self.user_id})
        profiles = user["preferences"]["appSettings"]["personalityProfiles"]
        ai_profiles = [p for p in profiles if p["id"] == AI_GENERATED_PROFILE_ID]
        self.assertEqual(len(ai_profiles), 1)
        self.assertEqual(ai_profiles[0]["name"], AI_GENERATED_PROFILE_NAME)
        self.assertEqual(ai_profiles[0]["traits"]["bigFive"]["agreeableness"], 75)
        self.assertEqual(
            user["preferences"]["appSettings"]["last_personality_profile_used"],
            "professional-default",
        )
        self.assertEqual(len(self.cols[ASSESSMENTS_COLLECTION].docs), 1)
        self.assertEqual(len(profiles), 2)

    def test_voice_metrics_are_stored_and_survive_a_settings_save(self):
        session = create_session(str(self.user_id))
        voice = {
            "pitchHzMean": 180.0,
            "pitchHzRange": 42.0,
            "voicedFraction": 0.8,
            "loudnessRmsMean": 0.05,
            "loudnessRmsStd": 0.01,
            "wordsPerMinute": 140.0,
            "emotion": "NEUTRAL",
            "emotionModel": "FunAudioLLM/SenseVoiceSmall",
        }
        inflection = dict(voice)
        inflection["emotion"] = None
        inflection["emotionModel"] = None
        # Analysis now runs in a child process. Run the child body inline so
        # the test can observe the stored metrics without a real spawn or a
        # real Mongo connection.
        run_in_process = lambda _target, *args: _run_answer_voice_analysis(*args)
        with (
            patch(
                "app.services.personality_trainer_service.measure_inflection_voice",
                return_value=inflection,
            ) as measure_inflection,
            patch(
                "app.services.personality_trainer_service.measure_emotion_audio",
                return_value="NEUTRAL",
            ) as measure_emotion,
            patch(
                "app.services.personality_trainer_service._spawn_voice_analysis",
                side_effect=run_in_process,
            ),
            patch(
                "app.services.personality_trainer_service.connect_to_mongodb",
            ),
            patch(
                "app.services.personality_trainer_service.close_mongodb_connection",
            ),
        ):
            for question in session["questions"]:
                inflection_calls_before_submit = measure_inflection.call_count
                emotion_calls_before_submit = measure_emotion.call_count
                answer = submit_answer(
                    session["sessionId"],
                    str(self.user_id),
                    question["index"],
                    b"audio-bytes",
                    "audio/wav",
                    "answer.wav",
                )
                # The response does not wait for local model loading/inference.
                self.assertEqual(
                    measure_inflection.call_count,
                    inflection_calls_before_submit,
                )
                self.assertEqual(
                    measure_emotion.call_count,
                    emotion_calls_before_submit,
                )
                self.assertIsNone(answer["voice"]["emotion"])
                analyze_answer_voice(
                    session["sessionId"],
                    str(self.user_id),
                    question["index"],
                    b"audio-bytes",
                    "answer.wav",
                    answer["transcript"],
                    answer["durationSeconds"],
                )
        result = complete_session(session["sessionId"], str(self.user_id))
        self.assertEqual(
            result["profile"]["overview"],
            "You tell specific stories and stay with a problem until it is finished.",
        )
        self.assertEqual(result["profile"]["traits"]["bigFive"]["openness"], 80)
        self.assertEqual(result["profile"]["traits"]["bigFive"]["extraversion"], 40)
        assessment = self.cols[ASSESSMENTS_COLLECTION].docs[0]
        self.assertEqual(assessment["transcripts"][0]["voice"]["pitchHzMean"], 180.0)

        user = self.cols[USERS_COLLECTION].find_one({"_id": self.user_id})
        stored = user["preferences"]["appSettings"]["personalityProfiles"]
        stripped = [
            {
                "id": profile["id"],
                "name": profile["name"],
                "description": profile["description"],
            }
            for profile in stored
        ]
        merged = merge_ai_generated_profile(stored, stripped)
        ai_profile = next(profile for profile in merged if profile["id"] == AI_GENERATED_PROFILE_ID)
        self.assertEqual(ai_profile["overview"], result["profile"]["overview"])
        self.assertEqual(ai_profile["traits"]["bigFive"]["agreeableness"], 75)
        custom = next(profile for profile in merged if profile["id"] != AI_GENERATED_PROFILE_ID)
        self.assertNotIn("overview", custom)

        user["name"] = "Person"
        user["isActive"] = True
        user["isEmailVerified"] = True
        user["roles"] = ["user"]
        user["dateCreated"] = datetime.now(UTC)
        user["dateUpdated"] = datetime.now(UTC)
        user["preferences"]["appSettings"]["personalityProfiles"] = merged
        response = user_doc_to_response(user)
        returned = response.preferences["appSettings"]["personalityProfiles"]
        returned_ai = next(profile for profile in returned if profile["id"] == AI_GENERATED_PROFILE_ID)
        self.assertEqual(returned_ai["traits"]["bigFive"]["emotionalStability"], 60)
        normalized = normalize_personality_profiles(
            [
                {
                    "id": "custom",
                    "name": "Custom",
                    "description": "Plain.",
                    "overview": "Should not stick.",
                    "traits": {"bigFive": voice},
                }
            ]
        )
        self.assertEqual(set(normalized[0]), {"id", "name", "description"})

    def test_delete_question(self):
        questions = list_questions()
        delete_question(questions[0]["id"])
        remaining = list_questions()
        self.assertEqual(len(remaining), 4)
        self.assertNotIn(questions[0]["id"], [q["id"] for q in remaining])


class VoiceMetricTests(unittest.TestCase):
    def test_sine_wav_reports_pitch_near_the_tone(self):
        rate = 16000
        seconds = 1.5
        freq = 220.0
        path = tempfile.mktemp(suffix=".wav")
        try:
            with wave.open(path, "wb") as handle:
                handle.setnchannels(1)
                handle.setsampwidth(2)
                handle.setframerate(rate)
                frames = bytearray()
                for index in range(int(rate * seconds)):
                    sample = int(12000 * math.sin(2 * math.pi * freq * index / rate))
                    frames += struct.pack("<h", sample)
                handle.writeframes(frames)
            measured = measure_inflection(path)
        finally:
            if os.path.exists(path):
                os.remove(path)
        self.assertAlmostEqual(measured["pitchHzMean"], freq, delta=20)
        self.assertGreater(measured["voicedFraction"], 0.5)
        self.assertGreater(measured["loudnessRmsMean"], 0)

    def test_emotion_tag_is_read_from_sensevoice_text(self):
        self.assertEqual(
            parse_emotion_tag("<|en|><|HAPPY|><|Speech|>hello there"),
            "HAPPY",
        )
        self.assertIsNone(parse_emotion_tag("hello there"))

    def test_m4a_is_converted_before_measuring(self):
        def fake_ffmpeg(args, check, capture_output):
            out = args[-1]
            rate = 16000
            with wave.open(out, "wb") as handle:
                handle.setnchannels(1)
                handle.setsampwidth(2)
                handle.setframerate(rate)
                frames = bytearray()
                for index in range(rate):
                    sample = int(12000 * math.sin(2 * math.pi * 220.0 * index / rate))
                    frames += struct.pack("<h", sample)
                handle.writeframes(frames)
            return subprocess.CompletedProcess(args, 0)

        with patch("app.services.voice_metrics.subprocess.run", side_effect=fake_ffmpeg) as run:
            with patch("app.services.voice_metrics.measure_emotion", return_value="HAPPY"):
                voice = measure_voice(b"fake-m4a", "answer.m4a", "hello there", 10)
        self.assertEqual(run.call_args.args[0][0], "ffmpeg")
        self.assertAlmostEqual(voice["pitchHzMean"], 220.0, delta=20)
        self.assertEqual(voice["emotion"], "HAPPY")
        self.assertEqual(voice["emotionModel"], "FunAudioLLM/SenseVoiceSmall")

    def test_unreadable_audio_still_returns_speaking_rate(self):
        voice = measure_voice(b"not-audio", "answer.wav", "hello there", 10)
        self.assertIsNone(voice["pitchHzMean"])
        self.assertIsNone(voice["emotion"])
        self.assertEqual(voice["wordsPerMinute"], 12.0)


if __name__ == "__main__":
    unittest.main()
