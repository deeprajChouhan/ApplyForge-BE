from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field


class LIExperienceIn(BaseModel):
    title: str | None = Field(default=None, max_length=300)
    company: str | None = Field(default=None, max_length=300)
    start_date: str | None = Field(default=None, max_length=40)
    end_date: str | None = Field(default=None, max_length=40)
    location: str | None = Field(default=None, max_length=300)
    description: str | None = Field(default=None, max_length=6000)


class LIEducationIn(BaseModel):
    school: str | None = Field(default=None, max_length=300)
    degree: str | None = Field(default=None, max_length=300)
    field: str | None = Field(default=None, max_length=300)
    start_date: str | None = Field(default=None, max_length=40)
    end_date: str | None = Field(default=None, max_length=40)


class LICertificationIn(BaseModel):
    name: str | None = Field(default=None, max_length=300)
    issuer: str | None = Field(default=None, max_length=300)


class LinkedInProfileAuditIn(BaseModel):
    """What the extension scrapes from the user's own /in/<slug>/ page."""
    linkedin_url: str = Field(max_length=300)
    full_name: str | None = Field(default=None, max_length=300)
    headline: str | None = Field(default=None, max_length=600)
    location: str | None = Field(default=None, max_length=300)
    about: str | None = Field(default=None, max_length=8000)
    experiences: list[LIExperienceIn] = Field(default_factory=list, max_length=40)
    education: list[LIEducationIn] = Field(default_factory=list, max_length=15)
    certifications: list[LICertificationIn] = Field(default_factory=list, max_length=30)
    skills: list[str] = Field(default_factory=list, max_length=100)
    has_photo: bool | None = None
    has_banner: bool | None = None
    has_custom_url: bool | None = None
    open_to_work: bool | None = None
    # True when the page showed owner-only controls (e.g. "Edit intro"). Only used
    # the first time, before ApplyForge knows the user's own LinkedIn URL.
    is_owner_view: bool = False


class SignalOut(BaseModel):
    key: str
    label: str
    points: float
    max: int
    detail: str
    neutral: bool = False


class LinkedInAuditOut(BaseModel):
    id: int
    created_at: datetime | None = None
    source: str
    linkedin_url: str | None = None
    score: int
    tier: str
    previous_score: int | None = None
    scorer_version: str
    jobs_considered: int
    breakdown: list[SignalOut]
    consistency: list[dict[str, Any]]
    gaps: dict[str, Any]
    profile: dict[str, Any]
    resume: dict[str, Any]
    rewrites_status: str
    rewrites: dict[str, Any] | None = None
    rewrites_at: datetime | None = None
    warnings: list[str] = []


class LinkedInAuditSummary(BaseModel):
    id: int
    created_at: datetime | None = None
    source: str
    score: int
    tier: str
    rewrites_status: str


class LinkedInRewriteRequest(BaseModel):
    # Generate again even when this review already has rewrites (spends tokens).
    force: bool = False
