"""Personality trainer sessions, scoring, and the question bank."""
from __future__ import annotations

import copy
import unittest
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch

from bson import ObjectId

from app.services.personality_trainer_service import (
    AI_GENERATED_PROFILE_ID,
    AI_GENERATED_PROFILE_NAME,
    SEED_QUESTIONS,
    TrainerError,
    complete_session,
    create_session,
    delete_question,
    list_questions,
    seed_questions_if_empty,
    submit_answer,
    update_question,
)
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
  "letterInstruction": "Write in a warm, specific voice. Prefer concrete stories over slogans."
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
        self.assertEqual(set(first["profile"]), {"id", "name", "description"})
        self.assertEqual(first, second)

        user = self.cols[USERS_COLLECTION].find_one({"_id": self.user_id})
        profiles = user["preferences"]["appSettings"]["personalityProfiles"]
        ai_profiles = [p for p in profiles if p["id"] == AI_GENERATED_PROFILE_ID]
        self.assertEqual(len(ai_profiles), 1)
        self.assertEqual(ai_profiles[0]["name"], AI_GENERATED_PROFILE_NAME)
        self.assertEqual(
            user["preferences"]["appSettings"]["last_personality_profile_used"],
            "professional-default",
        )
        self.assertEqual(len(self.cols[ASSESSMENTS_COLLECTION].docs), 1)
        self.assertEqual(len(profiles), 2)

    def test_delete_question(self):
        questions = list_questions()
        delete_question(questions[0]["id"])
        remaining = list_questions()
        self.assertEqual(len(remaining), 4)
        self.assertNotIn(questions[0]["id"], [q["id"] for q in remaining])


if __name__ == "__main__":
    unittest.main()
