"""
Per-application resume (DB layer). Every query is filtered by user_id.

What an application "shows" is either:
  • its ApplicationResume, once the user has edited it on the application page, or
  • the base resume + applied suggestions + tailoring overlay (the old layering).

``effective_resume`` returns that as one structured dict (ParsedResumeData
shape), so the editor, the Priority Score, the tailoring source and the
exporter all read the same thing. The first edit freezes it into an
ApplicationResume; Reset deletes it. Library resumes and other applications
are never changed.
"""
from __future__ import annotations

import json
from datetime import date, datetime
from types import SimpleNamespace
from typing import Any

import structlog
from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.models import ApplicationResume, JobApplication, ResumeEditEvent, User
from app.services.resume_editor.editor import EditRequest, JobContext, ResumeSectionEditor, _on, build_source
from app.services.resume_editor.sections import EditError, apply_edit, get_item, items, list_key, skills_of
from app.services.resume_editor.skills import skill_advice
from app.services.resume_tailoring.terms import norm

logger = structlog.get_logger(__name__)

MAX_JOB_TERMS = 25


# ── pure helpers ─────────────────────────────────────────────────────────────

def _loads(s: str | None) -> dict:
    try:
        v = json.loads(s or "{}")
        return v if isinstance(v, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}


def _date_str(v: Any) -> Any:
    if isinstance(v, datetime):
        v = v.date()
    if isinstance(v, date):
        return f"{v.year:04d}-{v.month:02d}"
    return v


def _clean_item(d: dict, keys: tuple[str, ...]) -> dict:
    return {k: _date_str(d.get(k)) for k in keys if d.get(k) not in (None, "")}


def resume_data_to_dict(rd: Any) -> dict:
    """Exporter _ResumeData (base + suggestions + tailoring) -> structured_json shape."""
    return {
        "full_name": rd.full_name or None, "headline": rd.headline or None, "summary": rd.summary or None,
        "email": rd.email or None, "phone": rd.phone or None, "location": rd.location or None,
        "linkedin": rd.linkedin or None, "github": rd.website or None,
        "linkedin_label": getattr(rd, "linkedin_label", "") or None,
        "github_label": getattr(rd, "website_label", "") or None,
        "skills": [str(s.get("name")) for s in rd.skills if s.get("name")],
        "work_experience": [_clean_item(e, ("role", "company", "location", "start_date", "end_date", "description"))
                            for e in rd.experiences],
        "projects": [_clean_item(p, ("name", "technologies", "description")) for p in rd.projects],
        "education": [_clean_item(e, ("institution", "degree", "field_of_study", "start_date", "end_date"))
                      for e in rd.educations],
        "certifications": [_clean_item(c, ("name", "issuer", "issue_date")) for c in rd.certifications],
    }


def bake_overlay(snap: dict, t: dict) -> dict:
    """Write a tailoring overlay into an edited resume (Regenerate keeps one source of truth)."""
    out = json.loads(json.dumps(snap))
    if t.get("headline"):
        out["headline"] = str(t["headline"])
    if t.get("summary"):
        out["summary"] = str(t["summary"])
    if isinstance(t.get("skills"), list) and t["skills"]:
        out["skills"] = [str(n) for n in t["skills"] if str(n).strip()]
    by_rc = {f"{norm(e.get('role'))}::{norm(e.get('company'))}": e
             for e in t.get("experiences") or [] if isinstance(e, dict)}
    for e in items(out, "experience"):
        ov = by_rc.get(f"{norm(e.get('role'))}::{norm(e.get('company'))}")
        if ov and ov.get("description"):
            e["description"] = ov["description"]
    by_name = {norm(p.get("name")): p for p in t.get("projects") or [] if isinstance(p, dict)}
    for p in items(out, "project"):
        ov = by_name.get(norm(p.get("name")))
        if ov and ov.get("description"):
            p["description"] = ov["description"]
    return out


def bake_customization(snap: dict, section: str, action: str, payload: dict) -> dict:
    """Mirror of SuggestionService.apply_suggestion for an edited resume."""
    out = json.loads(json.dumps(snap))
    if action == "add" and section == "skills" and payload.get("name"):
        sk = skills_of(out)
        if payload["name"].lower() not in {s.lower() for s in sk}:
            out["skills"] = sk + [str(payload["name"])]
    elif action == "update" and section == "experiences" and payload.get("description"):
        for e in items(out, "experience"):
            if norm(e.get("role")) == norm(payload.get("role")) and norm(e.get("company")) == norm(payload.get("company")):
                e["description"] = payload["description"]
                break
    elif action == "add" and section == "projects" and payload.get("name"):
        key = list_key(out, "project")
        out[key] = items(out, "project") + [
            {k: payload.get(k) for k in ("name", "technologies", "description") if payload.get(k)}]
    return out


def score_inputs(rd: dict) -> tuple[list[str], list, list]:
    """Structured resume -> (skills, experience-like objects, education-like objects) for FitScorer."""
    from app.services.export.resume_exporter import _parse_date

    def d(v: Any) -> date | None:
        if v in (None, "") or (isinstance(v, str) and v.strip().lower() in {"present", "current", "now"}):
            return None
        return _parse_date(v)

    skills = skills_of(rd)
    seen = {s.lower() for s in skills}
    exps = [SimpleNamespace(role=e.get("role") or "", company=e.get("company") or "",
                            description=e.get("description") or "",
                            start_date=d(e.get("start_date")), end_date=d(e.get("end_date")))
            for e in items(rd, "experience")]
    for p in items(rd, "project"):
        # Projects count as evidence for keywords and domain, never for years of experience.
        exps.append(SimpleNamespace(role="", company="", start_date=None, end_date=None,
                                    description=" ".join(str(p.get(k) or "") for k in ("name", "technologies", "description"))))
        for tech in str(p.get("technologies") or "").split(","):
            t = tech.strip()
            if t and t.lower() not in seen:
                seen.add(t.lower())
                skills.append(t)
    edus = [SimpleNamespace(degree=e.get("degree"), field_of_study=e.get("field_of_study"),
                            institution=e.get("institution")) for e in items(rd, "education")]
    return skills, exps, edus


# ── DB helpers used by other services ────────────────────────────────────────

def get_snapshot(db: Session, user_id: int, app_id: int) -> ApplicationResume | None:
    return db.query(ApplicationResume).filter_by(user_id=user_id, application_id=app_id).first()


def effective_resume(db: Session, user_id: int, app: JobApplication) -> tuple[dict, str, bool]:
    """(structured resume, evidence raw text, edited?) for one application."""
    from app.services.export.resume_exporter import _ResumeData
    from app.services.resume_tailoring.source import resolve_parsed_resume

    base = resolve_parsed_resume(db, user_id, app)
    raw = (base.raw_text or "") if base else ""
    snap = get_snapshot(db, user_id, app.id)
    if snap:
        extra = f"\n\n--- Details you added for this job ---\n{snap.answers_text}" if snap.answers_text else ""
        return _loads(snap.structured_json), raw + extra, True
    user = db.query(User).filter_by(id=user_id).first()
    data = _ResumeData(db, user_id, user.email if user else "", app.id)
    return resume_data_to_dict(data), raw, False


# ── service ──────────────────────────────────────────────────────────────────

class ApplicationResumeService:
    def __init__(self, db: Session, user_id: int, llm=None):
        self.db = db
        self.user_id = user_id
        self._llm = llm

    def _app(self, app_id: int) -> JobApplication:
        app = (
            self.db.query(JobApplication)
            .filter(JobApplication.id == app_id, JobApplication.user_id == self.user_id,
                    JobApplication.deleted_at.is_(None))
            .first()
        )
        if not app:
            raise HTTPException(status_code=404, detail="Application not found")
        return app

    def _job(self, app: JobApplication, corpus: str) -> JobContext:
        from app.services.linkedin_profile.gaps import analyses_from_rows, collect_target_terms
        terms, _ = collect_target_terms(analyses_from_rows([app]))
        return JobContext(role=app.role_title or "", company=app.company_name or "",
                          backed=[t.term for t in terms if _on(corpus, t.term)][:MAX_JOB_TERMS],
                          forbid=[t.term for t in terms if not _on(corpus, t.term)][:MAX_JOB_TERMS])

    def _rescore(self, app: JobApplication) -> dict | None:
        if not app.jd_analysis_json:
            return None
        from app.services.applications.service import ApplicationService
        try:
            return ApplicationService(self.db, self.user_id).compute_priority_score(app.id)
        except HTTPException:
            return None
        except Exception as exc:  # the edit is saved even if scoring fails
            logger.warning("app_resume_rescore_failed", application_id=app.id, error=str(exc)[:200])
            self.db.rollback()
            return None

    def get(self, app_id: int) -> dict:
        app = self._app(app_id)
        rd, _, edited = effective_resume(self.db, self.user_id, app)
        snap = get_snapshot(self.db, self.user_id, app_id) if edited else None
        return {"application_id": app.id, "edited": edited, "resume": rd,
                "updated_at": snap.updated_at.isoformat() if snap and snap.updated_at else None}

    def propose(self, app_id: int, payload: dict) -> dict:
        app = self._app(app_id)
        rd, raw, _ = effective_resume(self.db, self.user_id, app)
        if payload.get("index") is not None:
            try:
                get_item(rd, payload["section"], payload["index"])
            except EditError as exc:
                raise HTTPException(status_code=404, detail=str(exc))
        answers = [a for a in (payload.get("answers") or []) if isinstance(a, dict)]
        corpus = build_source(rd, raw).corpus() + "\n" + "\n".join(str(a.get("answer") or "") for a in answers)
        presets = list(payload.get("presets") or [])
        req = EditRequest(
            section=payload["section"], index=payload.get("index"), target_field=payload.get("field"),
            instruction=(payload.get("instruction") or "")[:1000], presets=presets,
            min_lines=int(payload.get("min_lines") or 2), max_lines=max(int(payload.get("max_lines") or 4), int(payload.get("min_lines") or 2)),
            answers=answers, job=self._job(app, corpus),
        )
        if self._llm is None:
            from app.services.ai.factory import get_llm_provider
            self._llm = get_llm_provider()
        return ResumeSectionEditor(self._llm).run(rd, raw, req)

    def save(self, app_id: int, payload: dict) -> dict:
        app = self._app(app_id)
        rd, _, _ = effective_resume(self.db, self.user_id, app)
        section, op = payload["section"], payload.get("op") or "update"
        try:
            new_rd, before, after, index = apply_edit(rd, section, op, payload.get("index"),
                                                      payload.get("fields"), payload.get("skills"))
        except EditError as exc:
            raise HTTPException(status_code=422, detail=str(exc))

        snap = get_snapshot(self.db, self.user_id, app.id)
        created = snap is None
        if created:
            from app.services.resume_tailoring.source import resolve_parsed_resume
            base = resolve_parsed_resume(self.db, self.user_id, app)
            snap = ApplicationResume(user_id=self.user_id, application_id=app.id,
                                     base_parse_id=base.id if base else None, structured_json="{}")
            self.db.add(snap)
        snap.structured_json = json.dumps(new_rd, ensure_ascii=False)
        snap.updated_at = datetime.utcnow()
        answers = [a for a in (payload.get("answers") or []) if isinstance(a, dict) and str(a.get("answer") or "").strip()]
        if answers:
            block = "\n".join(f"Q: {str(a.get('question') or '').strip()}\nA: {str(a.get('answer')).strip()[:1000]}" for a in answers)
            snap.answers_text = f"{(snap.answers_text or '').rstrip()}\n{block}".strip()

        source = "ai" if payload.get("source") == "ai" else "manual"
        if section == "skills":
            b = {s.lower(): s for s in (before or {}).get("skills", [])}
            a = {s.lower(): s for s in (after or {}).get("skills", [])}
            for k in b.keys() - a.keys():
                self._log(app.id, section, None, "skill_removed", source, None, None, {"name": b[k]})
            for k in a.keys() - b.keys():
                self._log(app.id, section, None, "skill_added", source, None, None, {"name": a[k]})
        else:
            self._log(app.id, section, index, op, source, payload.get("instruction"), before, after)
        self.db.commit()
        return {"application_id": app.id, "edited": True, "created": created, "resume": new_rd,
                "score": self._rescore(app)}

    def reset(self, app_id: int) -> dict:
        app = self._app(app_id)
        snap = get_snapshot(self.db, self.user_id, app.id)
        if snap:
            self.db.delete(snap)
            self._log(app.id, "resume", None, "reset", "manual", None, None, None)
            self.db.commit()
        rd, _, _ = effective_resume(self.db, self.user_id, app)
        return {"application_id": app.id, "edited": False, "resume": rd, "score": self._rescore(app)}

    def _log(self, app_id, section, index, action, source, instruction, before, after) -> None:
        self.db.add(ResumeEditEvent(
            user_id=self.user_id, application_id=app_id, section=section, item_index=index, action=action,
            source=source, instruction=(instruction or None) and str(instruction)[:1000],
            before_json=json.dumps(before) if before is not None else None,
            after_json=json.dumps(after) if after is not None else None,
        ))

    def events(self, app_id: int, limit: int = 50) -> list[dict]:
        self._app(app_id)
        evs = (self.db.query(ResumeEditEvent)
               .filter(ResumeEditEvent.user_id == self.user_id, ResumeEditEvent.application_id == app_id)
               .order_by(ResumeEditEvent.id.desc()).limit(limit).all())
        return [{"id": e.id, "section": e.section, "index": e.item_index, "action": e.action, "source": e.source,
                 "instruction": e.instruction, "before": _loads(e.before_json) if e.before_json else None,
                 "after": _loads(e.after_json) if e.after_json else None,
                 "created_at": e.created_at.isoformat() if e.created_at else None} for e in evs]

    def skill_advice(self, app_id: int) -> dict:
        from app.services.linkedin_profile.gaps import analyses_from_rows
        app = self._app(app_id)
        rd, raw, _ = effective_resume(self.db, self.user_id, app)
        evs = (self.db.query(ResumeEditEvent)
               .filter(ResumeEditEvent.user_id == self.user_id, ResumeEditEvent.application_id == app_id,
                       ResumeEditEvent.action.in_(("skill_removed", "skill_added")))
               .order_by(ResumeEditEvent.id.asc()).all())
        state: dict[str, tuple[str, bool]] = {}
        for e in evs:
            name = _loads(e.after_json).get("name") or ""
            if name:
                state[name.lower()] = (name, e.action == "skill_removed")
        removed = [n for n, gone in state.values() if gone]
        return skill_advice(build_source(rd, raw), analyses_from_rows([app]), removed, scope="job")
