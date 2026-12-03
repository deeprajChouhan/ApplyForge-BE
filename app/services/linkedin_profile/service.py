"""
DB layer for the LinkedIn Profile Optimizer. Every query filters by user_id.

audit()      — own-profile check, snapshot, deterministic review (no LLM)
rewrites()   — grounded rewrites for one review (one LLM call, verified)
import_pdf() — same review from a LinkedIn "Save to PDF" export

Own-profile rule: ApplyForge only reviews the user's own profile. The expected
slug comes from user_profiles.linkedin_url, else the parsed resume's LinkedIn
URL. If neither is known yet, the extension must report owner-only controls on
the page ("Edit intro"); the slug is then remembered and every later review of
a different /in/ page is refused.
"""
from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace

import structlog
from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.linkedin_profile import LinkedInProfileAudit, LinkedInProfileSnapshot
from app.models.models import JobApplication, UserProfile
from app.services.ai.factory import get_llm_provider
from app.services.linkedin_profile.consistency import check_consistency
from app.services.linkedin_profile.gaps import MAX_JOBS, analyses_from_rows, collect_target_terms, keyword_gaps
from app.services.linkedin_profile.profile import LinkedInProfile, canonical_url, slug_from_url
from app.services.linkedin_profile.rewriter import LinkedInRewriter
from app.services.linkedin_profile.scorer import SCORER_VERSION, score_profile, tier
from app.services.resume_tailoring.source import SourceResume, load_source_resume

logger = structlog.get_logger(__name__)

SIGNAL_ORDER = ("completeness", "headline", "about", "quantified_results", "skills_match", "resume_consistency")


def _loads(s: str | None, default):
    try:
        v = json.loads(s) if s else default
        return v if isinstance(v, type(default)) else default
    except (json.JSONDecodeError, TypeError):
        return default


class LinkedInProfileService:
    def __init__(self, db: Session, user_id: int, llm=None):
        self.db = db
        self.user_id = user_id
        self._llm = llm

    # ── inputs ─────────────────────────────────────────────────────────
    def _user_profile(self) -> UserProfile | None:
        return self.db.query(UserProfile).filter_by(user_id=self.user_id).first()

    def _resume(self) -> SourceResume | None:
        # No application in play: newest parsed resume, profile tables fill the gaps.
        src = load_source_resume(self.db, self.user_id, SimpleNamespace(id=0, selected_resume_id=None))
        if not (src.experiences or src.skills or src.summary or src.education):
            return None
        return src

    def _resume_slug(self, src: SourceResume | None) -> str | None:
        if not src:
            return None
        for c in src.contact:
            s = slug_from_url(c) if "linkedin" in c.lower() else None
            if s:
                return s
        return None

    def _job_rows(self) -> list[JobApplication]:
        return (
            self.db.query(JobApplication)
            .filter(JobApplication.user_id == self.user_id, JobApplication.deleted_at.is_(None))
            .order_by(JobApplication.created_at.desc(), JobApplication.id.desc())
            .limit(MAX_JOBS)
            .all()
        )

    def _targets(self) -> list[str]:
        p = self._user_profile()
        roles = _loads(p.target_roles if p else None, [])
        return [str(r) for r in roles if isinstance(r, str) and r.strip()][:5]

    # ── own-profile check ──────────────────────────────────────────────
    def expected_slug(self, src: SourceResume | None = None) -> str | None:
        p = self._user_profile()
        return slug_from_url(p.linkedin_url if p else None) or self._resume_slug(src)

    def _check_owner(self, slug: str | None, is_owner_view: bool, src: SourceResume | None, source: str) -> list[str]:
        warnings: list[str] = []
        expected = self.expected_slug(src)
        if not slug:
            if source == "extension":
                raise HTTPException(status_code=422, detail={
                    "error": "not_a_profile", "message": "Open your own LinkedIn profile (linkedin.com/in/…) to review it."})
            if expected is None:
                warnings.append("We couldn't find your LinkedIn URL in this PDF, so we couldn't confirm it's yours.")
            return warnings
        if expected and slug != expected:
            raise HTTPException(status_code=409, detail={
                "error": "not_own_profile",
                "message": "ApplyForge only reviews your own LinkedIn profile.",
                "expected_url": canonical_url(expected),
            })
        if not expected:
            if source == "extension" and not is_owner_view:
                raise HTTPException(status_code=409, detail={
                    "error": "not_own_profile",
                    "message": "We couldn't confirm this is your profile. Add your LinkedIn URL in Settings, "
                               "or open your profile while signed in to LinkedIn.",
                    "expected_url": None,
                })
            p = self._user_profile()
            if p is None:
                p = UserProfile(user_id=self.user_id)
                self.db.add(p)
            p.linkedin_url = canonical_url(slug)
        return warnings

    # ── review ─────────────────────────────────────────────────────────
    def audit(self, payload: dict, source: str = "extension", is_owner_view: bool = False,
              parse_confidence: float | None = None) -> dict:
        profile = LinkedInProfile.from_payload(payload)
        src = self._resume()
        slug = slug_from_url(profile.linkedin_url)
        warnings = self._check_owner(slug, is_owner_view, src, source)
        if src is None:
            warnings.append("Upload a resume to check consistency and get grounded rewrites.")

        terms, jobs = collect_target_terms(analyses_from_rows(self._job_rows()))
        gaps = keyword_gaps(profile, src, terms, jobs)
        consistency = check_consistency(profile, src)
        score, breakdown = score_profile(profile, src, gaps, consistency)

        profile_dict = profile.to_dict()
        if parse_confidence is not None:
            profile_dict["parse_confidence"] = parse_confidence
        snap = LinkedInProfileSnapshot(
            user_id=self.user_id, source=source, linkedin_url=profile.linkedin_url,
            profile_json=json.dumps(profile_dict, ensure_ascii=False),
        )
        self.db.add(snap)
        self.db.flush()
        row = LinkedInProfileAudit(
            user_id=self.user_id, snapshot_id=snap.id, source_resume_id=src.resume_id if src else None,
            score=score, tier=tier(score), scorer_version=SCORER_VERSION, jobs_considered=jobs,
            breakdown_json=json.dumps(breakdown), consistency_json=json.dumps(consistency, default=str),
            gaps_json=json.dumps(gaps, default=str), rewrites_status="none",
        )
        self.db.add(row)
        self.db.commit()
        self.db.refresh(row)
        logger.info("linkedin_profile_audited", user_id=self.user_id, audit_id=row.id, score=score,
                    source=source, jobs=jobs, add=len(gaps["add"]), gaps=len(gaps["unsupported_gaps"]),
                    mismatches=len(consistency))
        self._track("linkedin_profile_audited", row.id, {"score": score, "source": source})
        return self.to_out(row, snap, src, warnings)

    def import_pdf(self, content: bytes, filename: str) -> dict:
        from app.services.linkedin_profile.pdf_import import parse_linkedin_pdf
        payload, confidence = parse_linkedin_pdf(self.db, self.user_id, content, filename)
        out = self.audit(payload, source="pdf", parse_confidence=confidence)
        if confidence < 0.5:
            out["warnings"].append("We could only read part of this PDF. Check the results, or use the extension.")
        return out

    # ── reads ──────────────────────────────────────────────────────────
    def _row(self, audit_id: int) -> LinkedInProfileAudit:
        row = (self.db.query(LinkedInProfileAudit)
               .filter_by(id=audit_id, user_id=self.user_id).first())
        if not row:
            raise HTTPException(status_code=404, detail="Review not found")
        return row

    def _snap(self, row: LinkedInProfileAudit) -> LinkedInProfileSnapshot:
        return (self.db.query(LinkedInProfileSnapshot)
                .filter_by(id=row.snapshot_id, user_id=self.user_id).one())

    def get(self, audit_id: int) -> dict:
        row = self._row(audit_id)
        return self.to_out(row, self._snap(row))

    def latest(self) -> dict | None:
        row = (self.db.query(LinkedInProfileAudit).filter_by(user_id=self.user_id)
               .order_by(LinkedInProfileAudit.created_at.desc(), LinkedInProfileAudit.id.desc()).first())
        return self.to_out(row, self._snap(row)) if row else None

    def history(self, limit: int = 20) -> list[dict]:
        rows = (self.db.query(LinkedInProfileAudit, LinkedInProfileSnapshot.source)
                .join(LinkedInProfileSnapshot, LinkedInProfileSnapshot.id == LinkedInProfileAudit.snapshot_id)
                .filter(LinkedInProfileAudit.user_id == self.user_id,
                        LinkedInProfileSnapshot.user_id == self.user_id)
                .order_by(LinkedInProfileAudit.created_at.desc(), LinkedInProfileAudit.id.desc())
                .limit(max(1, min(limit, 100))).all())
        return [{"id": r.id, "created_at": r.created_at, "source": source, "score": r.score, "tier": r.tier,
                 "rewrites_status": r.rewrites_status} for r, source in rows]

    def _previous_score(self, row: LinkedInProfileAudit) -> int | None:
        prev = (self.db.query(LinkedInProfileAudit.score)
                .filter(LinkedInProfileAudit.user_id == self.user_id, LinkedInProfileAudit.id < row.id)
                .order_by(LinkedInProfileAudit.id.desc()).first())
        return prev[0] if prev else None

    def to_out(self, row: LinkedInProfileAudit, snap: LinkedInProfileSnapshot,
               src: SourceResume | None = None, warnings: list[str] | None = None) -> dict:
        breakdown = _loads(row.breakdown_json, {})
        profile = _loads(snap.profile_json, {})
        resume = {"id": row.source_resume_id, "parse_confidence": None}
        if src is not None:
            resume["parse_confidence"] = src.parse_confidence
        elif row.source_resume_id:
            from app.models.models import ParsedResumeData
            pr = (self.db.query(ParsedResumeData.confidence_score)
                  .filter_by(id=row.source_resume_id, user_id=self.user_id).first())
            resume["parse_confidence"] = float(pr[0]) if pr and pr[0] is not None else None
        return {
            "id": row.id,
            "created_at": row.created_at,
            "source": snap.source,
            "linkedin_url": snap.linkedin_url,
            "score": row.score,
            "tier": row.tier,
            "previous_score": self._previous_score(row),
            "scorer_version": row.scorer_version,
            "jobs_considered": row.jobs_considered,
            "breakdown": [{"key": k, **breakdown[k]} for k in SIGNAL_ORDER if k in breakdown],
            "consistency": _loads(row.consistency_json, []),
            "gaps": _loads(row.gaps_json, {}),
            "profile": profile,
            "resume": resume,
            "rewrites_status": row.rewrites_status,
            "rewrites": _loads(row.rewrites_json, {}) or None,
            "rewrites_at": row.rewrites_at,
            "warnings": list(warnings or []),
        }

    # ── rewrites (LLM) ─────────────────────────────────────────────────
    def _snippets(self, gaps: dict, targets: list[str]) -> list[str]:
        """RAG evidence from the user's knowledge base. Optional — vector search may be down."""
        terms = [t["term"] for t in gaps.get("add", []) + gaps.get("covered", [])][:8]
        query = " ".join(targets[:2] + terms).strip()
        if not query:
            return []
        try:
            from app.services.rag.service import RAGService
            hits = RAGService(self.db, self.user_id).search(query, top_k=4)
            return [c.content for c, _score in hits if getattr(c, "content", None)]
        except Exception as exc:
            logger.info("linkedin_rewrite_rag_unavailable", error=str(exc)[:200])
            return []

    def rewrites(self, audit_id: int, force: bool = False) -> dict:
        row = self._row(audit_id)
        snap = self._snap(row)
        if row.rewrites_status == "ready" and not force:
            return self.to_out(row, snap)
        src = self._resume()
        if src is None:
            raise HTTPException(status_code=422, detail="Upload a resume first. Rewrites are written only from your resume.")
        profile = LinkedInProfile.from_payload(_loads(snap.profile_json, {}))
        gaps = _loads(row.gaps_json, {})
        targets = self._targets()
        snippets = self._snippets(gaps, targets)

        llm = self._llm or get_llm_provider()
        result = LinkedInRewriter(llm).run(profile, src, gaps, snippets=snippets, targets=targets)
        result["generated_at"] = datetime.utcnow().isoformat() + "Z"
        row.rewrites_json = json.dumps(result, ensure_ascii=False, default=str)
        row.rewrites_status = "ready" if result["ai_used"] else "failed"
        row.rewrites_at = datetime.utcnow()
        self.db.commit()
        self.db.refresh(row)
        logger.info("linkedin_profile_rewritten", user_id=self.user_id, audit_id=row.id,
                    ai_used=result["ai_used"], flags=len(result["check"]["flags"]),
                    dropped=len(result["check"]["warnings"]), snippets=len(snippets))
        self._track("linkedin_profile_rewritten", row.id, {"ai_used": result["ai_used"]})
        return self.to_out(row, snap, src)

    def _track(self, name: str, audit_id: int, props: dict) -> None:
        try:
            from app.services.analytics.service import ProductEventService
            ProductEventService(self.db).track(name, user_id=self.user_id, entity_type="linkedin_profile_audit",
                                               entity_id=audit_id, properties=props)
        except Exception:  # analytics must never break the review
            pass
