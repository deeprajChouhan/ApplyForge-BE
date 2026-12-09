"""
Resume Suggestion Engine
========================
Generates contextual, job-specific resume improvement suggestions by
cross-referencing the user's saved profile against the JD analysis that
was already produced by the JD Analyze step.

Three categories of suggestions are produced:

  missing_skill   – Skills that appear in the JD (required or preferred)
                    and are implied by the user's experience/projects but
                    are NOT explicitly listed in their Skills section.

  bullet_point    – Rewrites of weak experience description bullets with
                    stronger action verbs and (where possible) quantified
                    impact, tailored to the target role.

  gap             – Specific JD requirements the user doesn't currently
                    satisfy; suggestions on what to add (new project,
                    certification note, highlighted experience) to address
                    each gap.

The LLM is asked to return a structured JSON list so we can parse it
deterministically and attach the correct profile API payloads.
"""
from __future__ import annotations

import json
import uuid
from typing import Any

import structlog
from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.models import (
    ParsedResumeData,
    Certification,
    Education,
    JobApplication,
    Project,
    Skill,
    User,
    UserProfile,
    WorkExperience,
)
from app.schemas.suggestions import ApplySuggestionRequest, CustomizationOut, SuggestionOut, SuggestionsResponse
from app.services.ai.factory import get_llm_provider

from app.services.ai.resume_writing import XYZ_BULLET_RULES

logger = structlog.get_logger(__name__)


class SuggestionService:
    def __init__(self, db: Session, user_id: int):
        self.db = db
        self.user_id = user_id
        self.llm = get_llm_provider()

    # ── Public API ────────────────────────────────────────────────────────

    def generate(self, app_id: int) -> SuggestionsResponse:
        """
        Main entry-point.  Fetches the application + profile, calls the LLM,
        parses the response, and returns a SuggestionsResponse.
        """
        app = self._get_application(app_id)
        jd_analysis = self._parse_jd_analysis(app)

        if not jd_analysis:
            raise HTTPException(
                status_code=400,
                detail="Run JD Analysis first before generating suggestions.",
            )

        profile_block = self._build_profile_block(app)
        experiences = self._get_experiences()
        existing_skills = self._get_existing_skills()

        raw_suggestions = self._call_llm(
            app=app,
            jd_analysis=jd_analysis,
            profile_block=profile_block,
            existing_skills=existing_skills,
        )

        suggestions = self._hydrate(raw_suggestions, experiences)
        logger.info(
            "suggestion_result",
            app_id=app_id,
            user_id=self.user_id,
            raw_count=len(raw_suggestions),
            kept_count=len(suggestions),
        )
        return SuggestionsResponse(application_id=app_id, suggestions=suggestions)

    # ── Private helpers ───────────────────────────────────────────────────

    def _get_application(self, app_id: int) -> JobApplication:
        app = (
            self.db.query(JobApplication)
            .filter_by(id=app_id, user_id=self.user_id)
            .first()
        )
        if not app:
            raise HTTPException(status_code=404, detail="Application not found")
        return app

    def _parse_jd_analysis(self, app: JobApplication) -> dict | None:
        if not app.jd_analysis_json:
            return None
        raw = app.jd_analysis_json
        if isinstance(raw, str):
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                return None
        return raw

    def _get_existing_skills(self) -> list[str]:
        return [s.name for s in self.db.query(Skill).filter_by(user_id=self.user_id).all()]

    def _get_experiences(self) -> list[WorkExperience]:
        return (
            self.db.query(WorkExperience)
            .filter_by(user_id=self.user_id)
            .order_by(WorkExperience.start_date.desc())
            .all()
        )

    # Cap on parsed-resume text sent as extra grounding (keeps the prompt cheap).
    _RESUME_TEXT_CHARS = 6000

    def _get_resume_text(self, app: JobApplication) -> str:
        """
        Raw text of the resume this application uses (selected_resume_id on Pro,
        otherwise the latest parsed resume). Users whose profile lives mainly in
        the parsed resume have few or no WorkExperience/Skill rows — without this
        the LLM had nothing to ground suggestions in and returned nothing usable.
        """
        q = self.db.query(ParsedResumeData).filter(
            ParsedResumeData.user_id == self.user_id,
            ParsedResumeData.deleted_at.is_(None),
        )
        resume = None
        if app.selected_resume_id:
            resume = q.filter(ParsedResumeData.id == app.selected_resume_id).first()
        if resume is None:
            resume = q.order_by(ParsedResumeData.id.desc()).first()
        if resume is None or not resume.raw_text:
            return ""
        return resume.raw_text.strip()[: self._RESUME_TEXT_CHARS]

    def _build_profile_block(self, app: JobApplication) -> str:
        """
        Compact text representation of the user's profile for LLM context.
        Includes: skills, experiences (with descriptions), projects, plus the
        application's parsed resume text as additional evidence.
        """
        lines: list[str] = []

        # Skills
        skills = self._get_existing_skills()
        if skills:
            lines.append(f"CURRENT SKILLS: {', '.join(skills)}")

        # Experiences
        exps = self._get_experiences()
        if exps:
            lines.append("\nWORK EXPERIENCE:")
            for e in exps:
                period = f"{e.start_date or '?'} – {e.end_date or 'Present'}"
                lines.append(f"  [{e.id}] {e.role} @ {e.company} ({period})")
                if e.description:
                    # Indent each bullet
                    for line in e.description.strip().splitlines():
                        lines.append(f"      {line}")

        # Projects
        projs = self.db.query(Project).filter_by(user_id=self.user_id).all()
        if projs:
            lines.append("\nPROJECTS:")
            for p in projs:
                lines.append(f"  [{p.id}] {p.name}")
                if p.technologies:
                    lines.append(f"      Tech: {p.technologies}")
                if p.description:
                    lines.append(f"      {p.description[:200]}")

        resume_text = self._get_resume_text(app)
        if resume_text:
            lines.append(
                "\nRESUME TEXT (the candidate's own resume — evidence only; "
                "experiences listed here without an [id] cannot be targeted by bullet_point):"
            )
            lines.append(resume_text)

        return "\n".join(lines) or "No profile data found."

    # ── LLM call ─────────────────────────────────────────────────────────

    _SYSTEM_PROMPT = """\
You are an expert resume coach and career strategist.
You are given:
  1. A job description analysis (keywords, required skills, preferred skills, gaps).
  2. The candidate's current resume profile (skills, work experience with IDs, projects).

Your task: generate a JSON array of resume improvement suggestions.

Each suggestion MUST follow this exact schema:
{
  "type": "missing_skill" | "bullet_point" | "gap",
  "title": "Short action title, e.g. 'Add skill: Docker'",
  "reason": "1-2 sentence explanation of why this improves the candidate's fit",
  "section": "skills" | "experiences" | "projects",
  "action": "add" | "update",
  "payload": { ...the data to apply to the profile... },
  "target_id": <integer experience/project id if action=update, else null>,
  "target_label": "Human-readable label of what is being updated, else null"
}

Rules:
- missing_skill suggestions: Only suggest skills that (a) appear in required_skills or preferred_skills
  AND (b) are NOT already in the candidate's CURRENT SKILLS list.
  Payload must be: { "name": "<skill name>", "level": "intermediate" }
  Set action="add", section="skills", target_id=null.

- bullet_point suggestions: Create ONE suggestion for EVERY work experience listed under
  WORK EXPERIENCE with an [id] (not just a few). Never invent an id; if there are no [id]
  experiences, produce no bullet_point suggestions. Rewrite the ENTIRE experience description so every bullet follows the
  XYZ formula below, one bullet per line, each line starting with "• ".
  Use the experience [id] shown in the profile.
  Payload must be: { "description": "<full rewritten description, bullets separated by newlines>" }
  Set action="update", section="experiences", target_id=<the [id] integer>.
  In "reason", say which bullets still lack a real metric (if any) so the candidate can add
  the true number themselves — e.g. "Bullets 2 and 3 have no metric in your data; add one if you have it."

- gap suggestions: For each unsupported gap, suggest a concrete addition grounded in what the
  CANDIDATE PROFILE or RESUME TEXT actually shows (surface real experience the resume
  under-sells; do not invent employers, projects or credentials the candidate doesn't have).
  If it is a skill: set section="skills", action="add", payload={"name":"...","level":"beginner"}.
  If it is experience/project based: set section="projects", action="add",
  payload={"name":"...","description":"...","technologies":"..."}.

Return ONLY a valid JSON array. No markdown, no commentary.
If the JD analysis lists gaps or required skills that are missing from CURRENT SKILLS, the array
must not be empty.
At most 6 missing_skill/gap suggestions, plus one bullet_point suggestion per work experience.

""" + XYZ_BULLET_RULES

    def _call_llm(
        self,
        app: JobApplication,
        jd_analysis: dict,
        profile_block: str,
        existing_skills: list[str],
    ) -> list[dict]:
        jd_ctx = (
            f"Role: {app.role_title} at {app.company_name}\n\n"
            f"Required Skills: {', '.join(jd_analysis.get('required_skills', []))}\n"
            f"Preferred Skills: {', '.join(jd_analysis.get('preferred_skills', []))}\n"
            f"Gaps: {', '.join(jd_analysis.get('unsupported_gaps', []))}\n"
            f"Strengths: {', '.join(jd_analysis.get('strengths', []))}\n"
            f"Fit Summary: {jd_analysis.get('fit_summary', '')}"
        )

        user_prompt = (
            f"=== JOB DESCRIPTION ANALYSIS ===\n{jd_ctx}\n\n"
            f"=== CANDIDATE PROFILE ===\n{profile_block}"
        )

        logger.info("suggestion_llm_call", app_id=app.id, user_id=self.user_id)

        try:
            raw = self.llm.generate(self._SYSTEM_PROMPT, user_prompt).strip()
        except Exception as exc:
            logger.error("suggestion_llm_error", error=str(exc))
            raise HTTPException(status_code=502, detail=f"AI provider error: {exc}")

        # Strip markdown fences if present
        if raw.startswith("```"):
            parts = raw.split("```")
            raw = parts[1]
            if raw.startswith("json"):
                raw = raw[4:]
            raw = raw.strip()

        suggestions = self._parse_llm_json(raw)
        if suggestions is None:
            logger.error("suggestion_parse_error", raw=raw[:500])
            raise HTTPException(
                status_code=502,
                detail="Failed to parse AI response. Please try again.",
            )
        return suggestions

    @staticmethod
    def _parse_llm_json(raw: str) -> list[dict] | None:
        """
        Accept a bare array, an object wrapping one ({"suggestions": [...]}),
        or an array surrounded by stray prose. Returns None if nothing parses.
        """
        candidates = [raw]
        start, end = raw.find("["), raw.rfind("]")
        if 0 <= start < end:
            candidates.append(raw[start : end + 1])

        for text in candidates:
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                continue
            if isinstance(data, list):
                return [d for d in data if isinstance(d, dict)]
            if isinstance(data, dict):
                for value in data.values():
                    if isinstance(value, list):
                        return [d for d in value if isinstance(d, dict)]
        return None

    # ── Per-application customizations ───────────────────────────────────

    def apply_suggestion(self, app_id: int, suggestion: SuggestionOut) -> CustomizationOut:
        """
        Persist a suggestion as an application-specific override.
        The global profile (skills / experiences / projects tables) is
        NOT touched — only this application's customizations_json changes.
        """
        from app.models.models import ApplicationCustomization

        # Verify ownership
        self._get_application(app_id)

        # Load or create the customization record
        customization = (
            self.db.query(ApplicationCustomization)
            .filter_by(application_id=app_id, user_id=self.user_id)
            .first()
        )
        if not customization:
            customization = ApplicationCustomization(
                application_id=app_id,
                user_id=self.user_id,
                customizations_json="{}",
            )
            self.db.add(customization)

        try:
            data: dict = json.loads(customization.customizations_json or "{}")
        except json.JSONDecodeError:
            data = {}

        data.setdefault("skills_add", [])
        data.setdefault("experiences_update", {})
        data.setdefault("projects_add", [])
        data.setdefault("applied_suggestions", [])

        # Merge the incoming suggestion into the right payload bucket
        if suggestion.action == "add" and suggestion.section == "skills":
            existing_names = {s.get("name", "").lower() for s in data["skills_add"]}
            if suggestion.payload.get("name", "").lower() not in existing_names:
                data["skills_add"].append(suggestion.payload)

        elif (
            suggestion.action == "update"
            and suggestion.section == "experiences"
            and suggestion.target_id is not None
        ):
            payload = dict(suggestion.payload or {})
            # Store role/company alongside the rewrite so renderers can match it
            # to experiences that come from the parsed resume (which carry no
            # DB id) as well as to WorkExperience rows.
            exp_row = (
                self.db.query(WorkExperience)
                .filter_by(id=suggestion.target_id, user_id=self.user_id)
                .first()
            )
            if exp_row is not None:
                payload.setdefault("role", exp_row.role)
                payload.setdefault("company", exp_row.company)
            data["experiences_update"][str(suggestion.target_id)] = payload

        elif suggestion.action == "add" and suggestion.section == "projects":
            data["projects_add"].append(suggestion.payload)

        # Also store the full suggestion object so the UI can show a
        # "Previously Applied" list without needing to re-call the LLM.
        existing_ids = {s.get("id") for s in data["applied_suggestions"]}
        if suggestion.id not in existing_ids:
            data["applied_suggestions"].append(suggestion.model_dump())

        customization.customizations_json = json.dumps(data)

        # Edited for this job? The edited resume is what's shown, so apply it there too.
        from app.services.resume_editor.app_resume import bake_customization, get_snapshot
        snap = get_snapshot(self.db, self.user_id, app_id)
        if snap is not None:
            payload = dict(suggestion.payload or {})
            if suggestion.section == "experiences" and suggestion.target_id is not None:
                payload = data["experiences_update"].get(str(suggestion.target_id), payload)
            try:
                current = json.loads(snap.structured_json or "{}")
            except json.JSONDecodeError:
                current = {}
            snap.structured_json = json.dumps(
                bake_customization(current, suggestion.section, suggestion.action, payload), ensure_ascii=False)
        self.db.commit()

        logger.info(
            "suggestion_applied_to_app",
            app_id=app_id,
            user_id=self.user_id,
            section=suggestion.section,
            action=suggestion.action,
        )

        return self._build_customization_out(app_id, data)

    def get_customizations(self, app_id: int) -> CustomizationOut:
        """Return the current per-application customizations (read-only)."""
        from app.models.models import ApplicationCustomization

        self._get_application(app_id)

        customization = (
            self.db.query(ApplicationCustomization)
            .filter_by(application_id=app_id, user_id=self.user_id)
            .first()
        )
        if not customization:
            return CustomizationOut(application_id=app_id)

        try:
            data = json.loads(customization.customizations_json or "{}") or {}
        except json.JSONDecodeError:
            data = {}

        return self._build_customization_out(app_id, data)

    @staticmethod
    def _build_customization_out(app_id: int, data: dict) -> CustomizationOut:
        skills_add          = data.get("skills_add", [])
        experiences_update  = data.get("experiences_update", {})
        projects_add        = data.get("projects_add", [])
        applied_suggestions = data.get("applied_suggestions", [])
        return CustomizationOut(
            application_id=app_id,
            skills_add=skills_add,
            experiences_update=experiences_update,
            projects_add=projects_add,
            applied_count=len(applied_suggestions) or (
                len(skills_add) + len(experiences_update) + len(projects_add)
            ),
            applied_suggestions=applied_suggestions,
        )

    # ── Hydration ─────────────────────────────────────────────────────────

    def _hydrate(
        self,
        raw: list[dict],
        experiences: list[WorkExperience],
    ) -> list[SuggestionOut]:
        """
        Validate and enrich each raw suggestion dict, assigning stable UUIDs.
        Malformed suggestions are skipped with a warning rather than crashing.
        """
        exp_map: dict[int, WorkExperience] = {e.id: e for e in experiences}
        result: list[SuggestionOut] = []

        for item in raw:
            try:
                suggestion_type = item.get("type")
                if suggestion_type not in ("missing_skill", "bullet_point", "gap"):
                    continue

                section = item.get("section")
                if section not in ("skills", "experiences", "projects"):
                    continue

                action = item.get("action")
                if action not in ("add", "update"):
                    continue

                raw_target = item.get("target_id")
                try:
                    target_id: int | None = (
                        int(raw_target) if raw_target not in (None, "", "null") else None
                    )
                except (TypeError, ValueError):
                    target_id = None
                target_label: str | None = item.get("target_label")

                # Auto-generate target_label for experience updates; skip if id invalid
                if action == "update" and section == "experiences" and target_id:
                    exp = exp_map.get(target_id)
                    if exp:
                        target_label = target_label or f"{exp.role} @ {exp.company}"
                    else:
                        logger.warning(
                            "suggestion_invalid_exp_id",
                            target_id=target_id,
                            user_id=self.user_id,
                        )
                        continue

                payload: dict[str, Any] = item.get("payload", {})
                if not isinstance(payload, dict) or not payload:
                    continue

                # ExperienceIn requires company + role — merge from the existing
                # DB record so a description-only LLM payload passes validation.
                if action == "update" and section == "experiences" and target_id:
                    exp = exp_map.get(target_id)
                    if exp:
                        base: dict[str, Any] = {"company": exp.company, "role": exp.role}
                        if exp.start_date:
                            base["start_date"] = str(exp.start_date)
                        if exp.end_date:
                            base["end_date"] = str(exp.end_date)
                        # LLM payload (improved description etc.) takes precedence
                        base.update(payload)
                        payload = base

                result.append(
                    SuggestionOut(
                        id=str(uuid.uuid4()),
                        type=suggestion_type,
                        title=str(item.get("title", "Improvement suggestion")),
                        reason=str(item.get("reason", "")),
                        section=section,
                        action=action,
                        payload=payload,
                        target_id=target_id,
                        target_label=target_label,
                    )
                )
            except Exception as exc:
                logger.warning("suggestion_hydration_skip", item=item, error=str(exc))
                continue

        return result
