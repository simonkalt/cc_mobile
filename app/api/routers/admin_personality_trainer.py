"""Admin CRUD for personality trainer interview questions."""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel

from app.core.auth import get_current_admin_user
from app.services.personality_trainer_service import (
    TrainerError,
    create_question,
    delete_question,
    list_questions,
    update_question,
)

router = APIRouter(
    prefix="/api/admin/personality-trainer/questions",
    tags=["admin-personality-trainer"],
)


class QuestionCreateRequest(BaseModel):
    prompt: str
    sortOrder: Optional[int] = None
    active: bool = True


class QuestionUpdateRequest(BaseModel):
    prompt: Optional[str] = None
    sortOrder: Optional[int] = None
    active: Optional[bool] = None


def _call(func, *args, **kwargs):
    try:
        return func(*args, **kwargs)
    except TrainerError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@router.get("")
def admin_list_questions(_admin: dict = Depends(get_current_admin_user)):
    return {"questions": _call(list_questions)}


@router.post("", status_code=status.HTTP_201_CREATED)
def admin_create_question(
    body: QuestionCreateRequest,
    _admin: dict = Depends(get_current_admin_user),
):
    return _call(create_question, body.prompt, body.sortOrder, body.active)


@router.put("/{question_id}")
def admin_update_question(
    question_id: str,
    body: QuestionUpdateRequest,
    _admin: dict = Depends(get_current_admin_user),
):
    return _call(
        update_question,
        question_id,
        prompt=body.prompt,
        sort_order=body.sortOrder,
        active=body.active,
    )


@router.delete("/{question_id}", status_code=status.HTTP_204_NO_CONTENT)
def admin_delete_question(
    question_id: str,
    _admin: dict = Depends(get_current_admin_user),
):
    _call(delete_question, question_id)
    return None
