"""Authenticated personality trainer interview routes."""
from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool

from app.core.auth import get_current_user
from app.models.user import UserResponse
from app.services.personality_trainer_service import (
    TrainerError,
    analyze_answer_voice,
    complete_session,
    create_modify_session,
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


@router.post("/sessions/modify")
def modify_session(user: UserResponse = Depends(get_current_user)):
    return _call(create_modify_session, user.id)


@router.get("/sessions/current")
def read_current_session(user: UserResponse = Depends(get_current_user)):
    return {"session": find_resumable_session(user.id)}


@router.get("/sessions/{session_id}")
def read_session(session_id: str, user: UserResponse = Depends(get_current_user)):
    return _call(get_session, session_id, user.id)


@router.post("/sessions/{session_id}/answers")
async def answer_question(
    session_id: str,
    background_tasks: BackgroundTasks,
    questionIndex: int = Form(...),
    file: UploadFile = File(...),
    user: UserResponse = Depends(get_current_user),
):
    audio = await file.read()
    filename = file.filename or "answer.wav"
    answer = await run_in_threadpool(
        _call,
        submit_answer,
        session_id,
        user.id,
        questionIndex,
        audio,
        file.content_type or "",
        filename,
    )
    background_tasks.add_task(
        analyze_answer_voice,
        session_id,
        user.id,
        questionIndex,
        audio,
        filename,
        answer.get("transcript") or "",
        answer.get("durationSeconds"),
    )
    return answer


@router.post("/sessions/{session_id}/complete")
def finish_session(session_id: str, user: UserResponse = Depends(get_current_user)):
    return _call(complete_session, session_id, user.id)
