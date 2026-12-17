"""
Job URL analysis related Pydantic models
"""
from pydantic import BaseModel, HttpUrl
from typing import Optional


class JobURLAnalysisRequest(BaseModel):
    url: HttpUrl
    user_id: Optional[str] = None
    user_email: Optional[str] = None
    html_content: Optional[str] = None


class JobTextParseRequest(BaseModel):
    text: str
    user_id: Optional[str] = None
    user_email: Optional[str] = None

