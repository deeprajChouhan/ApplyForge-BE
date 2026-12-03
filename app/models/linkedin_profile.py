"""
LinkedIn Profile Optimizer tables (consumer only — no rec_* references).

linkedin_profile_snapshots — what the user's own profile said at review time:
                             the extension scrape or a parsed "Save to PDF"
                             export. Kept so a re-review can show before/after.
linkedin_profile_audits    — the deterministic review of one snapshot (score,
                             breakdown, resume consistency, keyword gaps) plus
                             the grounded rewrites once the user asks for them.

Every row carries user_id with ON DELETE CASCADE; every query filters on it.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.models import TimestampMixin


class LinkedInProfileSnapshot(Base, TimestampMixin):
    __tablename__ = "linkedin_profile_snapshots"
    __table_args__ = (Index("ix_li_snapshots_user_created", "user_id", "created_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    # "extension" (scraped from the user's own /in/ page) | "pdf" (LinkedIn Save-to-PDF export)
    source: Mapped[str] = mapped_column(String(20), default="extension")
    linkedin_url: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Normalised profile (see services/linkedin_profile/profile.py :: LinkedInProfile.to_dict)
    profile_json: Mapped[str] = mapped_column(Text, default="{}")


class LinkedInProfileAudit(Base, TimestampMixin):
    __tablename__ = "linkedin_profile_audits"
    __table_args__ = (Index("ix_li_audits_user_created", "user_id", "created_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    snapshot_id: Mapped[int] = mapped_column(
        ForeignKey("linkedin_profile_snapshots.id", ondelete="CASCADE"), index=True
    )
    source_resume_id: Mapped[int | None] = mapped_column(
        ForeignKey("parsed_resume_data.id", ondelete="SET NULL"), nullable=True
    )
    score: Mapped[int] = mapped_column(Integer, default=0)
    tier: Mapped[str] = mapped_column(String(10), default="Low")
    scorer_version: Mapped[str] = mapped_column(String(40), default="")
    jobs_considered: Mapped[int] = mapped_column(Integer, default=0)
    # {signal: {points, max, detail, neutral}}
    breakdown_json: Mapped[str] = mapped_column(Text, default="{}")
    # [{kind, severity, field, linkedin, resume, message}]
    consistency_json: Mapped[str] = mapped_column(Text, default="[]")
    # {add: [...], unsupported_gaps: [...], covered: [...], jobs_considered}
    gaps_json: Mapped[str] = mapped_column(Text, default="{}")
    # "none" | "ready" | "failed"
    rewrites_status: Mapped[str] = mapped_column(String(20), default="none")
    rewrites_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    rewrites_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
