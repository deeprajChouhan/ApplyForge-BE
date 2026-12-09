"""
Resume editor (consumer). Needs the `resume` feature. Metered as profile/resume.

  POST /profile/resume/parsed/{parse_id}/ai-edit      grounded AI rewrite of one section (LLM) — proposal or questions; saves nothing
  POST /profile/resume/parsed/{parse_id}/edits        save a manual or accepted AI edit; the first edit creates an Edited version
  GET  /profile/resume/parsed/{parse_id}/edits        edit history (this resume and the upload it came from)
  GET  /profile/resume/parsed/{parse_id}/skill-advice keep / consider removing / restore / add / upgrade (no LLM)
"""
from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, require_feature
from app.db.session import get_db
from app.models.enums import FeatureFlag
from app.models.models import User
from app.services.resume_editor.service import ResumeEditorService

router = APIRouter(
    prefix="/profile/resume/parsed",
    tags=["resume-editor"],
    dependencies=[Depends(require_feature(FeatureFlag.resume))],
)

Section = Literal["header", "summary", "skills", "experience", "project", "education", "certification"]
Preset = Literal["densify", "numbers", "jd", "ats", "shorter", "impact"]


class Answer(BaseModel):
    id: str | None = Field(default=None, max_length=40)
    question: str = Field(default="", max_length=300)
    answer: str = Field(default="", max_length=1500)


class AiEditIn(BaseModel):
    section: Section
    index: int | None = Field(default=None, ge=0)
    field: str | None = Field(default=None, max_length=30)
    instruction: str = Field(default="", max_length=1000)
    presets: list[Preset] = Field(default_factory=list, max_length=6)
    min_lines: int = Field(default=2, ge=1, le=8)
    max_lines: int = Field(default=4, ge=1, le=8)
    application_id: int | None = None
    answers: list[Answer] = Field(default_factory=list, max_length=10)


class SaveEditIn(BaseModel):
    section: Section
    op: Literal["update", "add", "remove"] = "update"
    index: int | None = Field(default=None, ge=0)
    fields: dict[str, str | None] | None = None
    skills: list[str] | None = Field(default=None, max_length=120)
    source: Literal["manual", "ai"] = "manual"
    instruction: str | None = Field(default=None, max_length=1000)
    answers: list[Answer] = Field(default_factory=list, max_length=10)


@router.post("/{parse_id}/ai-edit")
def ai_edit(parse_id: int, payload: AiEditIn, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return ResumeEditorService(db, user.id).propose(parse_id, payload.model_dump())


@router.post("/{parse_id}/edits")
def save_edit(parse_id: int, payload: SaveEditIn, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return ResumeEditorService(db, user.id).save(parse_id, payload.model_dump())


@router.get("/{parse_id}/edits")
def list_edits(parse_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return ResumeEditorService(db, user.id).events(parse_id)


@router.get("/{parse_id}/skill-advice")
def skill_advice(parse_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return ResumeEditorService(db, user.id).skill_advice(parse_id)
