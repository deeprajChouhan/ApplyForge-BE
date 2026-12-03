"""
LinkedIn Profile Optimizer (consumer). Needs the `linkedin_optimizer` feature.

  POST /linkedin-profile/audit                 review the user's own profile (extension scrape)
  POST /linkedin-profile/audit/pdf             same, from LinkedIn's "Save to PDF" export
  GET  /linkedin-profile/audits                score history, newest first
  GET  /linkedin-profile/audits/latest         latest review or null
  GET  /linkedin-profile/audits/{id}           one review
  POST /linkedin-profile/audits/{id}/rewrites  grounded rewrites for a review (LLM, metered)
  GET  /linkedin-profile/owner                 the LinkedIn URL ApplyForge treats as "yours"
  PUT  /linkedin-profile/owner                 set / change it

The review itself is deterministic (no LLM, no tokens). Only /rewrites spends tokens.
ApplyForge never edits LinkedIn: the user copies suggestions by hand.
"""
from fastapi import APIRouter, Body, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, require_feature
from app.db.session import get_db
from app.models.enums import FeatureFlag
from app.models.models import User, UserProfile
from app.schemas.linkedin_profile import (
    LinkedInAuditOut,
    LinkedInAuditSummary,
    LinkedInProfileAuditIn,
    LinkedInRewriteRequest,
)
from app.services.linkedin_profile.pdf_import import MAX_PDF_BYTES
from app.services.linkedin_profile.profile import canonical_url, slug_from_url
from app.services.linkedin_profile.service import LinkedInProfileService

router = APIRouter(
    prefix="/linkedin-profile",
    tags=["linkedin-profile"],
    dependencies=[Depends(require_feature(FeatureFlag.linkedin_optimizer))],
)


class OwnerUrl(BaseModel):
    linkedin_url: str | None = Field(default=None, max_length=300)


@router.post("/audit", response_model=LinkedInAuditOut)
def audit_profile(payload: LinkedInProfileAuditIn, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    data = payload.model_dump()
    owner = data.pop("is_owner_view", False)
    return LinkedInProfileService(db, user.id).audit(data, source="extension", is_owner_view=owner)


@router.post("/audit/pdf", response_model=LinkedInAuditOut)
async def audit_profile_pdf(file: UploadFile = File(...), user: User = Depends(get_current_user),
                            db: Session = Depends(get_db)):
    content = await file.read(MAX_PDF_BYTES + 1)
    return LinkedInProfileService(db, user.id).import_pdf(content, file.filename or "")


@router.get("/audits", response_model=list[LinkedInAuditSummary])
def list_audits(limit: int = 20, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return LinkedInProfileService(db, user.id).history(limit)


@router.get("/audits/latest", response_model=LinkedInAuditOut | None)
def latest_audit(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return LinkedInProfileService(db, user.id).latest()


@router.get("/audits/{audit_id}", response_model=LinkedInAuditOut)
def get_audit(audit_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return LinkedInProfileService(db, user.id).get(audit_id)


@router.post("/audits/{audit_id}/rewrites", response_model=LinkedInAuditOut)
def generate_rewrites(audit_id: int, payload: LinkedInRewriteRequest | None = Body(default=None),
                      user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return LinkedInProfileService(db, user.id).rewrites(audit_id, force=bool(payload and payload.force))


@router.get("/owner", response_model=OwnerUrl)
def get_owner(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    svc = LinkedInProfileService(db, user.id)
    return OwnerUrl(linkedin_url=canonical_url(svc.expected_slug(svc._resume())))


@router.put("/owner", response_model=OwnerUrl)
def set_owner(payload: OwnerUrl, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    slug = slug_from_url(payload.linkedin_url) if payload.linkedin_url else None
    if payload.linkedin_url and not slug:
        raise HTTPException(status_code=422, detail="Use your profile link, like linkedin.com/in/your-name")
    profile = db.query(UserProfile).filter_by(user_id=user.id).first()
    if profile is None:
        profile = UserProfile(user_id=user.id)
        db.add(profile)
    profile.linkedin_url = canonical_url(slug)
    db.commit()
    return OwnerUrl(linkedin_url=profile.linkedin_url)
