"""
Per-application resume editing (consumer). Edits change ONE application's resume only.

  GET    /applications/{app_id}/resume                 the resume this application uses (edited or base+tailoring)
  POST   /applications/{app_id}/resume/ai-edit         grounded AI rewrite of one section, matched to this job (LLM, metered)
  POST   /applications/{app_id}/resume/edits           save an edit; the first one makes this job's own copy; rescores
  DELETE /applications/{app_id}/resume/edits           reset to the base resume; rescores
  GET    /applications/{app_id}/resume/edits           edit history for this application
  GET    /applications/{app_id}/resume/skill-advice    keep / remove / restore / add / learn — for this job (no LLM)
"""
from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, require_feature
from app.api.v1.routes.resume_editor import AiEditIn, SaveEditIn
from app.db.session import get_db
from app.models.enums import FeatureFlag
from app.models.models import User
from app.services.resume_editor.app_resume import ApplicationResumeService

router = APIRouter(
    prefix="/applications",
    tags=["application-resume"],
    dependencies=[Depends(require_feature(FeatureFlag.applications))],
)
_need_jd = Depends(require_feature(FeatureFlag.jd_analyze))


@router.get("/{app_id}/resume")
def get_app_resume(app_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return ApplicationResumeService(db, user.id).get(app_id)


@router.post("/{app_id}/resume/ai-edit", dependencies=[_need_jd])
def ai_edit_app_resume(app_id: int, payload: AiEditIn, user: User = Depends(get_current_user),
                       db: Session = Depends(get_db)):
    data = payload.model_dump()
    data.pop("application_id", None)  # always this application's job
    return ApplicationResumeService(db, user.id).propose(app_id, data)


@router.post("/{app_id}/resume/edits")
def save_app_resume_edit(app_id: int, payload: SaveEditIn, user: User = Depends(get_current_user),
                         db: Session = Depends(get_db)):
    return ApplicationResumeService(db, user.id).save(app_id, payload.model_dump())


@router.delete("/{app_id}/resume/edits")
def reset_app_resume(app_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return ApplicationResumeService(db, user.id).reset(app_id)


@router.get("/{app_id}/resume/edits")
def list_app_resume_edits(app_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return ApplicationResumeService(db, user.id).events(app_id)


@router.get("/{app_id}/resume/skill-advice")
def app_resume_skill_advice(app_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return ApplicationResumeService(db, user.id).skill_advice(app_id)
