"""Authenticated personality trainer interview routes."""
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile

from app.core.auth import get_current_user
from app.models.user import UserResponse
from app.services.personality_trainer_service import (
    TrainerError,
    complete_session,
    create_session,
    find_resumable_session,
    get_session,
    submit_answer,
)

router = APIRouter(prefix="/api/personality-trainer", tags=["personality-trainer"])


def _call(func, *args, **kwargs):
    try:
        return func(*args, **kwargs)
    except TrainerError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@router.post("/sessions")
def start_session(user: UserResponse = Depends(get_current_user)):
    return _call(create_session, user.id)


@router.get("/sessions/current")
def read_current_session(user: UserResponse = Depends(get_current_user)):
    return {"session": find_resumable_session(user.id)}


@router.get("/sessions/{session_id}")
def read_session(session_id: str, user: UserResponse = Depends(get_current_user)):
    return _call(get_session, session_id, user.id)


@router.post("/sessions/{session_id}/answers")
async def answer_question(
    session_id: str,
    questionIndex: int = Form(...),
    file: UploadFile = File(...),
    user: UserResponse = Depends(get_current_user),
):
    audio = await file.read()
    return _call(
        submit_answer,
        session_id,
        user.id,
        questionIndex,
        audio,
        file.content_type or "",
        file.filename or "answer.wav",
    )


@router.post("/sessions/{session_id}/complete")
def finish_session(session_id: str, user: UserResponse = Depends(get_current_user)):
    return _call(complete_session, session_id, user.id)
