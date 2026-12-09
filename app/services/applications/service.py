from __future__ import annotations

import json
import re
from typing import List
from sqlalchemy import or_
from sqlalchemy.orm import Session
from fastapi import HTTPException

from app.models.models import (
    ApplicationChat, ApplicationCustomization, ApplicationStatusHistory, Certification,
    Education, GeneratedDocument, JobApplication, Project, Skill, User, UserProfile,
    WorkExperience,
)
from app.models.enums import ApplicationStatus, DocumentType
from app.services.ai.exceptions import AIProviderError
from app.services.ai.factory import get_llm_provider
from app.services.analytics.service import ProductEventService
from app.services.audit.service import AuditService
from app.services.common.soft_delete import soft_delete
from app.services.rag.service import RAGService
from app.services.scoring.service import CompetitionScorer, FitScorer, PriorityScorer
from app.services.usage.service import UsageTracker


class ApplicationService:
    def __init__(self, db: Session, user_id: int, llm=None):
        self.db = db
        self.user_id = user_id
        self.llm = llm or get_llm_provider()

    # ── CRUD ──────────────────────────────────────────────────────────────

    def create(self, payload: dict) -> JobApplication:
        app = JobApplication(user_id=self.user_id, **payload)
        self.db.add(app)
        self.db.flush()
        self.db.add(ApplicationStatusHistory(application_id=app.id, old_status=None, new_status=app.status))
        self.db.commit()
        self.db.refresh(app)
        return app

    def get(self, app_id: int) -> JobApplication:
        app = (
            self.db.query(JobApplication)
            .filter_by(id=app_id, user_id=self.user_id)
            .filter(JobApplication.deleted_at.is_(None))
            .first()
        )
        if not app:
            raise HTTPException(status_code=404, detail="Application not found")
        return app

    def update(self, app_id: int, payload: dict) -> JobApplication:
        app = self.get(app_id)
        for k, v in payload.items():
            if v is not None:
                setattr(app, k, v)
        self.db.commit()
        self.db.refresh(app)
        return app

    def list(self, status: ApplicationStatus | None = None):
        q = self.db.query(JobApplication).filter_by(user_id=self.user_id).filter(JobApplication.deleted_at.is_(None))
        if status:
            q = q.filter_by(status=status)
        return q.order_by(JobApplication.created_at.desc()).all()

    def list_paginated(
        self,
        status: ApplicationStatus | None = None,
        search: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[JobApplication], int]:
        q = self.db.query(JobApplication).filter_by(user_id=self.user_id).filter(JobApplication.deleted_at.is_(None))
        if status:
            q = q.filter_by(status=status)
        if search:
            like = f"%{search}%"
            q = q.filter(or_(JobApplication.company_name.ilike(like), JobApplication.role_title.ilike(like)))
        total = q.count()
        items = q.order_by(JobApplication.created_at.desc()).offset((page - 1) * page_size).limit(page_size).all()
        return items, total

    def change_status(self, app_id: int, new_status: ApplicationStatus, note: str | None) -> JobApplication:
        app = self.get(app_id)
        old_status = app.status
        app.status = new_status
        self.db.add(ApplicationStatusHistory(application_id=app.id, old_status=old_status, new_status=new_status, note=note))
        self.db.commit()
        self.db.refresh(app)
        return app

    def set_resume(self, app_id: int, parsed_resume_id: int | None) -> JobApplication:
        """Pin a specific parsed resume to this application, or clear it (None = use latest)."""
        app = self.get(app_id)
        app.selected_resume_id = parsed_resume_id
        self.db.commit()
        self.db.refresh(app)
        return app

    def delete(self, app_id: int, reason: str | None = None) -> None:
        """Archive (soft delete) an application. Related docs/chat/history are kept."""
        app = self.get(app_id)  # raises 404 if not found / wrong user
        before = {"id": app.id, "company_name": app.company_name, "role_title": app.role_title, "status": app.status.value}
        soft_delete(self.db, app, deleted_by=self.user_id, reason=reason)
        AuditService(self.db).log(
            action="application_archived",
            entity_type="job_application",
            entity_id=app.id,
            actor_user_id=self.user_id,
            actor_role="user",
            before=before,
            metadata={"reason": reason} if reason else None,
        )

    # ── Profile skill helper ──────────────────────────────────────────────

    def _get_profile_skills(self) -> List[str]:
        """
        Return a deduplicated list of skill name strings for this user.

        Priority order (same as _build_structured_profile):
          1. Skill table rows (manually added or synced from a resume parse)
          2. skills[] array inside the latest ParsedResumeData.structured_json

        Using this merged set ensures the scorer sees all known skills even
        when the user never explicitly pressed "save skills" after uploading
        their resume.
        """
        from app.models.models import ParsedResumeData

        seen: set[str] = set()
        skills: list[str] = []

        for s in self.db.query(Skill).filter_by(user_id=self.user_id).all():
            key = s.name.lower().strip()
            if key not in seen:
                seen.add(key)
                skills.append(s.name)

        # Fallback / supplement: parsed resume skills
        parsed = (
            self.db.query(ParsedResumeData)
            .filter_by(user_id=self.user_id)
            .filter(ParsedResumeData.deleted_at.is_(None))
            .order_by(ParsedResumeData.created_at.desc())
            .first()
        )
        if parsed:
            try:
                rd: dict = json.loads(parsed.structured_json) or {}
            except (json.JSONDecodeError, TypeError):
                rd = {}
            for rs in rd.get("skills", []):
                key = rs.lower().strip()
                if key not in seen:
                    seen.add(key)
                    skills.append(rs)

        return skills

    def _load_customizations(self, app_id: int) -> dict:
        """
        Return the parsed customizations_json for this application, or an
        empty dict if none has been saved yet.
        """
        row = (
            self.db.query(ApplicationCustomization)
            .filter_by(application_id=app_id, user_id=self.user_id)
            .first()
        )
        if not row:
            return {}
        try:
            return json.loads(row.customizations_json) or {}
        except (json.JSONDecodeError, TypeError):
            return {}

    # ── Profile builder ───────────────────────────────────────────────────

    def _rag_evidence(self, app: JobApplication, query: str, top_k: int) -> list[str]:
        """RAG search scoped to the resume pinned to this application, falling back to all chunks."""
        rag = RAGService(self.db, self.user_id)
        hits = []
        if app.selected_resume_id:
            hits = rag.search(query, top_k=top_k, parsed_resume_id=app.selected_resume_id)
        if not hits:
            hits = rag.search(query, top_k=top_k)
        return [c.content for c, _ in hits]

    def _build_structured_profile(self, app: JobApplication | None = None) -> str:
        """
        Build structured profile block for LLM resume generation.
        Priority: DB profile tables > latest parsed resume structured_json (fallback).
        Guarantees real data, no [placeholder] gaps regardless of how the user added data.
        """
        from app.models.models import ParsedResumeData

        # Edited for this job? That resume is the one to write from.
        if app is not None:
            from app.services.resume_editor.app_resume import effective_resume, get_snapshot
            if get_snapshot(self.db, self.user_id, app.id) is not None:
                from app.services.resume_editor.editor import build_source
                rd_e, _, _ = effective_resume(self.db, self.user_id, app)
                src = build_source(rd_e)
                contact = [f"Name: {src.name or 'Not provided'}"] + [f"Contact: {c}" for c in src.contact]
                return ("=== CONTACT INFORMATION ===\n" + "\n".join(contact)
                        + "\n\n=== RESUME (edited for this job) ===\n" + src.for_prompt())

        user    = self.db.query(User).filter_by(id=self.user_id).first()
        profile = self.db.query(UserProfile).filter_by(user_id=self.user_id).first()
        exps    = self.db.query(WorkExperience).filter_by(user_id=self.user_id).order_by(WorkExperience.start_date.desc()).all()
        edus    = self.db.query(Education).filter_by(user_id=self.user_id).order_by(Education.start_date.desc()).all()
        skills  = self.db.query(Skill).filter_by(user_id=self.user_id).all()
        projs   = self.db.query(Project).filter_by(user_id=self.user_id).all()
        certs   = self.db.query(Certification).filter_by(user_id=self.user_id).all()

        # Parsed resume as fallback for any missing sections — the one pinned to
        # this application when set, else the newest.
        parsed_q = (
            self.db.query(ParsedResumeData)
            .filter_by(user_id=self.user_id)
            .filter(ParsedResumeData.deleted_at.is_(None))
        )
        parsed = None
        if app is not None and app.selected_resume_id:
            parsed = parsed_q.filter(ParsedResumeData.id == app.selected_resume_id).first()
        if parsed is None:
            parsed = parsed_q.order_by(ParsedResumeData.created_at.desc()).first()
        rd: dict = {}
        if parsed:
            try:
                rd = json.loads(parsed.structured_json) or {}
            except (json.JSONDecodeError, TypeError):
                rd = {}

        lines: list[str] = []

        # Contact — merge profile DB + parsed resume
        lines.append("=== CONTACT INFORMATION ===")
        name     = (profile.full_name if profile and profile.full_name else None) or rd.get("full_name") or "Not provided"
        email    = (user.email        if user                           else None) or rd.get("email")    or "Not provided"
        location = (profile.location  if profile and profile.location   else None) or rd.get("location") or ""
        headline = (profile.headline  if profile and profile.headline   else None) or rd.get("headline") or ""
        phone    = rd.get("phone")    or ""
        linkedin = rd.get("linkedin") or ""
        github   = rd.get("github")   or ""
        lines.append(f"Name:     {name}")
        lines.append(f"Email:    {email}")
        if location: lines.append(f"Location: {location}")
        if headline: lines.append(f"Headline: {headline}")
        if phone:    lines.append(f"Phone:    {phone}")
        if linkedin: lines.append(f"LinkedIn: {linkedin}")
        if github:   lines.append(f"GitHub:   {github}")

        # Summary
        summary = (profile.summary if profile and profile.summary else None) or rd.get("summary")
        if summary:
            lines.append("\n=== PROFESSIONAL SUMMARY ===")
            lines.append(summary)

        # Work Experience: DB first, parsed resume as fallback
        if exps:
            lines.append("\n=== WORK EXPERIENCE ===")
            for e in exps:
                lines.append(f"Role:    {e.role}")
                lines.append(f"Company: {e.company}")
                lines.append(f"Period:  {e.start_date or 'Unknown'} – {e.end_date or 'Present'}")
                if e.description: lines.append(f"Details:\n{e.description}")
                lines.append("")
        elif rd.get("work_experience"):
            lines.append("\n=== WORK EXPERIENCE ===")
            for e in rd["work_experience"]:
                lines.append(f"Role:    {e.get('role', '')}")
                lines.append(f"Company: {e.get('company', '')}")
                lines.append(f"Period:  {e.get('start_date', '')} – {e.get('end_date', 'Present')}")
                if e.get("description"): lines.append(f"Details:\n{e['description']}")
                lines.append("")

        # Education: DB first, parsed resume as fallback
        if edus:
            lines.append("=== EDUCATION ===")
            for ed in edus:
                start  = str(ed.start_date) if ed.start_date else ""
                end    = str(ed.end_date)   if ed.end_date   else "Present"
                lines.append(f"Institution: {ed.institution}")
                lines.append(f"Degree:      {ed.degree or 'N/A'} in {ed.field_of_study or 'N/A'}")
                lines.append(f"Period:      {start} – {end}")
                lines.append("")
        elif rd.get("education"):
            lines.append("=== EDUCATION ===")
            for e in rd["education"]:
                lines.append(f"Institution: {e.get('institution', '')}")
                lines.append(f"Degree:      {e.get('degree', 'N/A')} in {e.get('field_of_study', 'N/A')}")
                lines.append(f"Period:      {e.get('start_date', '')} – {e.get('end_date', '')}")
                lines.append("")

        # Skills: ALWAYS merge DB profile skills + parsed resume skills (deduplicated)
        merged_skill_names: list[str] = []
        seen_skills: set[str] = set()

        # DB skills first (they have level info)
        db_skill_parts: list[str] = []
        for s in skills:
            key = s.name.lower().strip()
            if key not in seen_skills:
                seen_skills.add(key)
                db_skill_parts.append(f"{s.name} ({s.level})" if s.level else s.name)
                merged_skill_names.append(s.name)

        # Then add any extra skills from parsed resume not already present in DB
        resume_extra_skills: list[str] = []
        for rs in rd.get("skills", []):
            key = rs.lower().strip()
            if key not in seen_skills:
                seen_skills.add(key)
                resume_extra_skills.append(rs)
                merged_skill_names.append(rs)

        all_skill_parts = db_skill_parts + resume_extra_skills
        if all_skill_parts:
            lines.append("=== SKILLS ===")
            lines.append(", ".join(all_skill_parts))

        # Projects: DB first, parsed resume as fallback
        if projs:
            lines.append("\n=== PROJECTS ===")
            for p in projs:
                lines.append(f"Project: {p.name}")
                if p.technologies: lines.append(f"Tech:    {p.technologies}")
                if p.description:  lines.append(p.description)
                lines.append("")
        elif rd.get("projects"):
            lines.append("\n=== PROJECTS ===")
            for p in rd["projects"]:
                lines.append(f"Project: {p.get('name', '')}")
                if p.get("technologies"): lines.append(f"Tech:    {p['technologies']}")
                if p.get("description"):  lines.append(p["description"])
                lines.append("")

        # Certifications: DB first, parsed resume as fallback
        if certs:
            lines.append("=== CERTIFICATIONS ===")
            for c in certs:
                lines.append(f"• {c.name}{f' — {c.issuer}' if c.issuer else ''}{f' ({c.issue_date})' if c.issue_date else ''}")
        elif rd.get("certifications"):
            lines.append("=== CERTIFICATIONS ===")
            for c in rd["certifications"]:
                cname   = c.get("name", "")
                cissuer = f" \u2014 {c['issuer']}" if c.get("issuer") else ""
                cdate   = f" ({c['issue_date']})" if c.get("issue_date") else ""
                lines.append(f"\u2022 {cname}{cissuer}{cdate}")

        return "\n".join(lines)

    # ── JD Analysis ───────────────────────────────────────────────────────

    def analyze_jd(self, app_id: int, jd: str) -> dict:
        evidence_chunks = self._rag_evidence(self.get(app_id), jd, top_k=6)
        evidence_text = "\n\n".join(evidence_chunks) if evidence_chunks else "No resume evidence available."

        system_prompt = (
            "You are an expert recruiter and career coach. "
            "You are given a job description AND the candidate's parsed resume data (extracted via RAG). "
            "Analyse how well the candidate's ACTUAL background matches this role. "
            "Return ONLY a valid JSON object with no markdown fences. Use this exact schema:\n"
            "{\n"
            '  "keywords": ["top 10 important keywords/phrases from the JD"],\n'
            '  "suggested_keywords": ["keywords from the JD that match or complement the candidate resume and SHOULD be woven naturally into their documents"],\n'
            '  "required_skills": ["explicitly required skills listed in the JD"],\n'
            '  "preferred_skills": ["nice-to-have or preferred skills from the JD"],\n'
            '  "strengths": ["areas where the candidate resume clearly matches the JD requirements"],\n'
            '  "unsupported_gaps": ["requirements in the JD that the candidate resume does NOT clearly support"],\n'
            '  "fit_summary": "2-3 sentence overall fit assessment based on the candidate\'s actual resume data"\n'
            "}"
        )
        user_prompt = (
            f"=== JOB DESCRIPTION ===\n{jd}\n\n"
            f"=== CANDIDATE RESUME DATA (RAG-extracted) ===\n{evidence_text}"
        )

        try:
            response_text = self.llm.generate(system_prompt, user_prompt).strip()
            if response_text.startswith("```"):
                parts = response_text.split("```")
                inner = parts[1]
                if inner.startswith("json"):
                    inner = inner[4:]
                response_text = inner
            result = json.loads(response_text.strip())
        except Exception:
            words = re.findall(r'\b[A-Za-z][A-Za-z+#.]{2,}\b', jd)
            freq: dict[str, int] = {}
            stopwords = {'the', 'and', 'for', 'are', 'with', 'this', 'that', 'have', 'will', 'you', 'our', 'they', 'from', 'your'}
            for w in words:
                wl = w.lower()
                if wl not in stopwords:
                    freq[wl] = freq.get(wl, 0) + 1
            keywords = [w for w, _ in sorted(freq.items(), key=lambda x: -x[1])[:10]]
            result = {
                "keywords": keywords,
                "suggested_keywords": keywords[:5],
                "required_skills": [],
                "preferred_skills": [],
                "strengths": ["Resume evidence retrieved — manual review recommended"] if evidence_chunks else [],
                "unsupported_gaps": ["LLM analysis unavailable — please retry"],
                "fit_summary": "Automated analysis could not be completed. Please retry or review manually.",
            }

        app = self.get(app_id)
        app.jd_analysis_json = json.dumps(result)

        # Auto-compute and persist scores right after analysis
        profile_skills   = self._get_profile_skills()
        work_experiences = self.db.query(WorkExperience).filter_by(user_id=self.user_id).order_by(WorkExperience.start_date.desc()).all()
        educations       = self.db.query(Education).filter_by(user_id=self.user_id).all()

        fit, fit_breakdown = FitScorer.score(
            result, profile_skills,
            jd_text=jd,
            work_experiences=work_experiences,
            educations=educations,
            role_title=app.role_title,
        )
        comp     = CompetitionScorer.score(jd, app.company_name)
        composed = PriorityScorer.compose(fit, comp, fit_breakdown)

        app.fit_score         = composed["fit_score"]
        app.competition_score = composed["competition_score"]
        app.priority_score    = composed["priority_score"]

        self.db.commit()
        # Merge score data into response so the frontend gets everything in one call
        result["_scores"] = composed
        return result

    def compute_priority_score(self, app_id: int) -> dict:
        """
        (Re)compute and persist Priority Score for an existing application.
        Requires jd_analysis_json to already be present — run analyze_jd first.

        Per-application AI suggestion overrides (applied skills, updated experience
        descriptions, added projects) are merged in before scoring so Recalculate
        reflects the improvements the user has already applied.
        """
        from types import SimpleNamespace

        app = self.get(app_id)
        if not app.jd_analysis_json:
            raise HTTPException(
                status_code=422,
                detail="Run JD analysis first — Priority Score requires it.",
            )

        jd_analysis    = json.loads(app.jd_analysis_json)

        # Score the resume this application actually sends: its edited resume, or the
        # base resume + applied suggestions + tailoring (when switched on). Falls back
        # to the profile tables only when there is no resume content at all.
        from app.services.resume_editor.app_resume import effective_resume, score_inputs
        try:
            eff, _, _ = effective_resume(self.db, self.user_id, app)
            eff_skills, eff_exps, eff_edus = score_inputs(eff)
        except Exception:  # never block scoring on the resume merge
            eff_skills, eff_exps, eff_edus = [], [], []
        use_effective = bool(eff_skills or eff_exps)

        profile_skills = eff_skills if use_effective else self._get_profile_skills()
        work_experiences = eff_exps if use_effective else self.db.query(WorkExperience).filter_by(user_id=self.user_id).order_by(WorkExperience.start_date.desc()).all()
        educations       = (eff_edus or self.db.query(Education).filter_by(user_id=self.user_id).all()) if use_effective else self.db.query(Education).filter_by(user_id=self.user_id).all()

        # ── Merge per-application AI suggestion overrides before scoring ──────
        # (already inside the effective resume; kept for the profile-table fallback)
        customizations = {} if use_effective else self._load_customizations(app_id)
        exp_overrides  = customizations.get("experiences_update", {})
        extra_skills   = customizations.get("skills_add", [])
        extra_projects = customizations.get("projects_add", [])

        # 1. Merge applied skills
        seen_skills = {s.lower().strip() for s in profile_skills}
        for skill_payload in extra_skills:
            name = (skill_payload.get("name") or "").strip()
            if name and name.lower() not in seen_skills:
                profile_skills.append(name)
                seen_skills.add(name.lower())

        # 2. Apply experience description overrides without mutating ORM objects
        if exp_overrides:
            patched = []
            for exp in work_experiences:
                override = exp_overrides.get(str(exp.id), {})
                if override and "description" in override:
                    ns = SimpleNamespace(
                        id=exp.id, role=exp.role, company=exp.company,
                        description=override["description"],
                        start_date=exp.start_date, end_date=exp.end_date,
                    )
                    patched.append(ns)
                else:
                    patched.append(exp)
            work_experiences = patched  # type: ignore[assignment]

        # 3. Project technologies as extra skill signals
        for proj in extra_projects:
            techs = (proj.get("technologies") or "").replace(",", " ").split()
            for tech in techs:
                tech = tech.strip()
                if tech and tech.lower() not in seen_skills:
                    profile_skills.append(tech)
                    seen_skills.add(tech.lower())

        # 4. Re-evaluate cached JD gaps against the NOW-updated profile.
        #
        #    jd_analysis_json was produced at analysis time and encodes
        #    unsupported_gaps from the original profile.  After applying
        #    suggestions the gap list is stale: FitScorer's Strengths/Gaps
        #    signal (15 pts) would never move without this step.
        #
        #    If a gap's text overlaps substantially with any skill now in the
        #    profile it is promoted to strengths and dropped from gaps.
        jd_analysis = dict(jd_analysis)   # shallow copy
        live_gaps: list = []
        promoted:  list = []
        for gap in jd_analysis.get("unsupported_gaps", []):
            gap_l     = gap.lower()
            gap_words = {w for w in re.split(r"\W+", gap_l) if len(w) > 2}
            covered   = any(
                gap_l in sk or sk in gap_l
                or bool(gap_words & {w for w in re.split(r"\W+", sk) if len(w) > 2})
                for sk in seen_skills
            )
            (promoted if covered else live_gaps).append(gap)

        if promoted:
            jd_analysis["unsupported_gaps"] = live_gaps
            jd_analysis["strengths"] = jd_analysis.get("strengths", []) + promoted

        fit, fit_breakdown = FitScorer.score(
            jd_analysis, profile_skills,
            jd_text=app.job_description,
            work_experiences=work_experiences,
            educations=educations,
            role_title=app.role_title,
        )
        comp     = CompetitionScorer.score(app.job_description, app.company_name)
        composed = PriorityScorer.compose(fit, comp, fit_breakdown)
        composed["competition_breakdown"] = CompetitionScorer.breakdown(app.job_description, app.company_name)

        app.fit_score         = composed["fit_score"]
        app.competition_score = composed["competition_score"]
        app.priority_score    = composed["priority_score"]
        self.db.commit()
        return composed

    # ── Document generation ───────────────────────────────────────────────

    def generate_docs(self, app_id: int, doc_types: List) -> List[GeneratedDocument]:
        def _key(dt) -> str:
            return dt.value if hasattr(dt, "value") else str(dt)

        # The resume goes through the evidence-mapped tailoring pipeline
        # (JD analysis -> evidence map -> placement plan -> rewrite -> verify).
        # It falls back to the legacy single-prompt path only if the pipeline errors.
        tailored_docs: dict[str, GeneratedDocument] = {}
        if any(_key(dt) == "resume" for dt in doc_types):
            from app.services.resume_tailoring.service import ResumeTailoringService
            try:
                _, doc = ResumeTailoringService(self.db, self.user_id, llm=self.llm).tailor(app_id)
                tailored_docs["resume"] = doc
            except HTTPException:
                raise
            except Exception as exc:  # pragma: no cover - defensive fallback
                import structlog
                structlog.get_logger(__name__).warning("resume_tailoring_fallback", app_id=app_id, error=str(exc)[:300])
                self.db.rollback()
        doc_types = [dt for dt in doc_types if _key(dt) not in tailored_docs]
        if not doc_types:
            return list(tailored_docs.values())

        # Phase 1: Fetch all needed data from DB quickly
        app = self.get(app_id)
        job_description = app.job_description
        application_id  = app.id

        # RAG evidence for non-resume docs — scoped to the resume pinned to this application
        evidence = "\n\n".join(self._rag_evidence(app, job_description, top_k=8))
        evidence_block = evidence if evidence else "No profile evidence found. Use general best practices."

        # JD analysis context so cover letters / outreach lead with verified strengths,
        # use the JD's vocabulary, and never claim the unsupported gaps.
        try:
            _jda = json.loads(app.jd_analysis_json) if app.jd_analysis_json else {}
        except (json.JSONDecodeError, TypeError):
            _jda = {}
        if _jda:
            ctx = []
            if _jda.get("strengths"):
                ctx.append("Verified strengths to lead with: " + "; ".join(map(str, _jda["strengths"][:6])))
            if _jda.get("suggested_keywords"):
                ctx.append("Use these JD terms where the evidence supports them: " + ", ".join(map(str, _jda["suggested_keywords"][:12])))
            if _jda.get("unsupported_gaps"):
                ctx.append("Do NOT claim experience with: " + "; ".join(map(str, _jda["unsupported_gaps"][:8])))
            evidence_block += "\n\n=== JD ANALYSIS (verified against the resume) ===\n" + "\n".join(ctx)

        # Full structured profile for the resume (real data, no placeholders)
        structured_profile = self._build_structured_profile(app)

        # Version counts
        prior_counts = {
            dt: self.db.query(GeneratedDocument).filter_by(application_id=application_id, doc_type=dt).count()
            for dt in doc_types
        }

        # Release session — return connection to pool before LLM calls
        self.db.expire_all()

        # Phase 2: LLM calls (no DB connection held)
        from app.services.ai.resume_writing import ATS_FORMAT_RULES, XYZ_BULLET_RULES

        RESUME_SYSTEM = (
            "You are an expert ATS-optimised resume writer with 15+ years of experience. "
            "Your task is to produce a clean, ATS-friendly resume using ONLY the candidate data provided below.\n\n"
            + ATS_FORMAT_RULES
            + "\n"
            + XYZ_BULLET_RULES
            + "\nCONTENT RULES:\n"
            "• OMIT any section entirely if no data was provided for it — no placeholder text or invented content\n"
            "• ONLY include CERTIFICATIONS if certifications are explicitly listed in the candidate data\n"
            "• DO NOT invent any information not present in the candidate data — this includes employers, "
            "titles, dates, metrics, certifications, awards, publications and courses\n"
            "• DO NOT use placeholders like [Your Email] — use only the exact data provided\n"
        )

        def resume_prompt(profile: str, jd: str) -> str:
            return (
                f"=== CANDIDATE PROFILE DATA ===\n{profile}\n\n"
                f"=== TARGET JOB DESCRIPTION ===\n{jd}\n\n"
                "Write a complete ATS-optimised resume using the EXACT candidate data above. "
                "Rewrite every work-experience and project bullet with the XYZ formula, using only "
                "metrics that appear in the candidate data. Mirror keywords from the JD. Use the real "
                "email and location from the profile — never write placeholders."
            )

        doc_prompts: dict[str, tuple] = {
            "resume": (RESUME_SYSTEM, resume_prompt),
            "cover_letter": (
                "You are an expert cover letter writer. "
                "Write a compelling, personalised cover letter that connects the candidate's background to this specific role. "
                "Structure: Opening hook, 2-3 body paragraphs matching skills to JD requirements, strong closing. "
                "Tone: Professional but authentic. Length: 3-4 paragraphs. "
                "Use ONLY the provided evidence — do not fabricate experience.",
                lambda ev, jd: (
                    f"=== CANDIDATE EVIDENCE ===\n{ev}\n\n"
                    f"=== JOB DESCRIPTION ===\n{jd}\n\n"
                    "Write a tailored cover letter for this application."
                )
            ),
            "cold_email": (
                "You are a professional communication coach. Write a polite, concise cold/follow-up email for a job application. "
                "Keep it under 200 words. Express genuine interest, reference 1-2 specific things about the role, "
                "and ask for next steps respectfully. Include a subject line at the top.",
                lambda ev, jd: (
                    f"=== CANDIDATE EVIDENCE ===\n{ev}\n\n"
                    f"=== JOB DESCRIPTION ===\n{jd}\n\n"
                    "Write a cold outreach email for this job application."
                )
            ),
            "cold_message": (
                "You are a networking expert. Write a concise, compelling LinkedIn DM to a recruiter or hiring manager. "
                "Keep it under 300 words. Be specific to the role. Open with a personalised hook, "
                "mention 1-2 relevant strengths, end with a clear call to action. Do not be generic.",
                lambda ev, jd: (
                    f"=== CANDIDATE EVIDENCE ===\n{ev}\n\n"
                    f"=== JOB DESCRIPTION ===\n{jd}\n\n"
                    "Write a LinkedIn cold message for this role."
                )
            ),
        }

        generated_texts: dict[str, str] = {}
        for dt in doc_types:
            dt_key = dt.value if hasattr(dt, "value") else str(dt)
            entry = doc_prompts.get(dt_key)
            if not entry:
                system_prompt = "You are a professional career document writer. Generate high-quality content using ONLY the provided evidence."
                user_prompt   = f"=== CANDIDATE EVIDENCE ===\n{evidence_block}\n\n=== JOB DESCRIPTION ===\n{job_description}\n\nGenerate the document."
            else:
                system_prompt, build_prompt = entry
                # Resume uses structured_profile; others use RAG evidence
                if dt_key == "resume":
                    user_prompt = build_prompt(structured_profile, job_description)
                else:
                    user_prompt = build_prompt(evidence_block, job_description)
            try:
                generated_texts[dt_key] = self.llm.generate(system_prompt, user_prompt)
            except AIProviderError as exc:
                raise HTTPException(status_code=503, detail="Document generation provider is unavailable") from exc

        # Phase 3: Persist all results with a fresh DB round-trip
        out = []
        for dt in doc_types:
            dt_key = dt.value if hasattr(dt, "value") else str(dt)
            row = GeneratedDocument(
                user_id=self.user_id,
                application_id=application_id,
                doc_type=dt,
                version=prior_counts.get(dt, 0) + 1,
                content=generated_texts.get(dt_key, ""),
                format="txt",
            )
            self.db.add(row)
            out.append(row)

        self.db.commit()
        for row in out:
            self.db.refresh(row)
        return list(tailored_docs.values()) + out

    # ── One-click application package ─────────────────────────────────────

    def generate_package(self, app_id: int) -> tuple[List[GeneratedDocument], int, int]:
        """
        Generate a complete application package (resume + cover letter + cold email)
        in one call, enforcing the monthly package-generation limit for free users.

        Returns (documents, packages_used_this_month, monthly_package_limit).
        Raises HTTP 429 with a structured body if the user is at their limit.
        """
        user = self.db.query(User).filter_by(id=self.user_id).first()
        tracker = UsageTracker(self.db, self.user_id, model="")
        limit = tracker.monthly_package_limit(user)
        used = tracker.packages_used_this_month()

        if limit != -1 and used >= limit:
            ProductEventService(self.db).track(
                "package_limit_reached",
                user_id=self.user_id,
                entity_type="job_application",
                entity_id=app_id,
                properties={"used": used, "limit": limit},
            )
            raise HTTPException(
                status_code=429,
                detail={
                    "error": "package_limit_reached",
                    "used": used,
                    "limit": limit,
                    "message": f"You've used {used} of your {limit} monthly application packages. Upgrade your plan for unlimited packages.",
                },
            )

        docs = self.generate_docs(app_id, [DocumentType.resume, DocumentType.cover_letter, DocumentType.cold_email])
        new_used = tracker.increment_packages_used()

        AuditService(self.db).log(
            action="package_generated",
            entity_type="job_application",
            entity_id=app_id,
            actor_user_id=self.user_id,
            actor_role="user",
            metadata={"used": new_used, "limit": limit},
        )
        ProductEventService(self.db).track(
            "package_generated",
            user_id=self.user_id,
            entity_type="job_application",
            entity_id=app_id,
            properties={"used": new_used, "limit": limit},
        )

        return docs, new_used, limit
