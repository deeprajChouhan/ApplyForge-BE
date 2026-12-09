"""
Resume editor (DB layer). Every query is filtered by user_id.

Saving never changes an uploaded resume: the first edit copies it into an
"Edited" version (ParsedResumeData with source_parse_id set) and later edits
update that copy. The copy becomes the newest resume, so applications without
a pinned resume (and the extension, if the original was its default) pick it
up. Answers the user gives the AI are appended to the copy's raw_text, so the
RAG index — and every later tailoring and hallucination check — treats them
as evidence.
"""
from __future__ import annotations

import json
from datetime import datetime

import structlog
from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.models import JobApplication, ParsedResumeData, ResumeEditEvent, UploadedFile
from app.services.linkedin_profile.gaps import analyses_from_rows, collect_target_terms, MAX_JOBS
from app.services.resume_editor.editor import EditRequest, JobContext, ResumeSectionEditor, build_source, _on
from app.services.resume_editor.sections import EditError, apply_edit, skills_of
from app.services.resume_editor.skills import skill_advice

logger = structlog.get_logger(__name__)

MAX_JOB_TERMS = 20
ANSWERS_HEADER = "--- Details added in the ApplyForge resume editor"


def _loads(s: str | None) -> dict:
    try:
        v = json.loads(s or "{}")
        return v if isinstance(v, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}


def history_item(row: ParsedResumeData, filename: str | None) -> dict:
    return {
        "parse_id": row.id,
        "file_id": row.uploaded_file_id,
        "filename": filename,
        "confidence_score": row.confidence_score,
        "parsed_at": row.created_at.isoformat() if row.created_at else None,
        "structured_data": _loads(row.structured_json),
        "source_parse_id": row.source_parse_id,
        "edited_at": row.edited_at.isoformat() if row.edited_at else None,
    }


class ResumeEditorService:
    def __init__(self, db: Session, user_id: int, llm=None):
        self.db = db
        self.user_id = user_id
        self._llm = llm

    # ── lookups ─────────────────────────────────────────────────────────
    def _owned(self, parse_id: int) -> ParsedResumeData:
        row = (
            self.db.query(ParsedResumeData)
            .filter(ParsedResumeData.id == parse_id, ParsedResumeData.user_id == self.user_id,
                    ParsedResumeData.deleted_at.is_(None))
            .first()
        )
        if not row:
            raise HTTPException(status_code=404, detail="Resume not found")
        return row

    def _filename(self, row: ParsedResumeData) -> str | None:
        if not row.uploaded_file_id:
            return None
        f = self.db.query(UploadedFile).filter_by(id=row.uploaded_file_id, user_id=self.user_id).first()
        return f.filename if f else None

    def _existing_copy(self, original: ParsedResumeData) -> ParsedResumeData | None:
        return (
            self.db.query(ParsedResumeData)
            .filter(ParsedResumeData.user_id == self.user_id, ParsedResumeData.source_parse_id == original.id,
                    ParsedResumeData.deleted_at.is_(None))
            .order_by(ParsedResumeData.id.desc())
            .first()
        )

    def _job_context(self, application_id: int | None, corpus: str) -> JobContext | None:
        if not application_id:
            return None
        app = (
            self.db.query(JobApplication)
            .filter(JobApplication.id == application_id, JobApplication.user_id == self.user_id,
                    JobApplication.deleted_at.is_(None))
            .first()
        )
        if not app:
            raise HTTPException(status_code=404, detail="Application not found")
        terms, _ = collect_target_terms(analyses_from_rows([app]))
        backed = [t.term for t in terms if _on(corpus, t.term)][:MAX_JOB_TERMS]
        forbid = [t.term for t in terms if not _on(corpus, t.term)][:MAX_JOB_TERMS]
        return JobContext(role=app.role_title or "", company=app.company_name or "", backed=backed, forbid=forbid)

    def _analyses(self) -> list[dict]:
        rows = (
            self.db.query(JobApplication)
            .filter(JobApplication.user_id == self.user_id, JobApplication.deleted_at.is_(None))
            .order_by(JobApplication.created_at.desc(), JobApplication.id.desc())
            .limit(MAX_JOBS)
            .all()
        )
        return analyses_from_rows(rows)

    def _lineage(self, row: ParsedResumeData) -> list[int]:
        ids = [row.id]
        if row.source_parse_id:
            ids.append(row.source_parse_id)
        return ids

    def _removed_skills(self, row: ParsedResumeData) -> list[str]:
        evs = (
            self.db.query(ResumeEditEvent)
            .filter(ResumeEditEvent.user_id == self.user_id,
                    ResumeEditEvent.parsed_resume_id.in_(self._lineage(row)),
                    ResumeEditEvent.action.in_(("skill_removed", "skill_added")))
            .order_by(ResumeEditEvent.id.asc())
            .all()
        )
        state: dict[str, tuple[str, bool]] = {}
        for e in evs:
            name = _loads(e.after_json).get("name") or ""
            if name:
                state[name.lower()] = (name, e.action == "skill_removed")
        return [n for n, gone in state.values() if gone]

    # ── AI ──────────────────────────────────────────────────────────────
    def propose(self, parse_id: int, payload: dict) -> dict:
        row = self._owned(parse_id)
        rd = _loads(row.structured_json)
        src = build_source(rd, row.raw_text or "")
        answers = [a for a in (payload.get("answers") or []) if isinstance(a, dict)]
        corpus = src.corpus() + "\n" + "\n".join(str(a.get("answer") or "") for a in answers)
        req = EditRequest(
            section=payload["section"], index=payload.get("index"), target_field=payload.get("field"),
            instruction=(payload.get("instruction") or "")[:1000], presets=list(payload.get("presets") or []),
            min_lines=int(payload.get("min_lines") or 2), max_lines=int(payload.get("max_lines") or 4),
            answers=answers, job=self._job_context(payload.get("application_id"), corpus),
        )
        if req.max_lines < req.min_lines:
            req.max_lines = req.min_lines
        if req.index is not None:
            try:
                from app.services.resume_editor.sections import get_item
                get_item(rd, req.section, req.index)
            except EditError as exc:
                raise HTTPException(status_code=404, detail=str(exc))
        if self._llm is None:
            from app.services.ai.factory import get_llm_provider
            self._llm = get_llm_provider()
        return ResumeSectionEditor(self._llm).run(rd, row.raw_text or "", req)

    # ── save ────────────────────────────────────────────────────────────
    def _edit_target(self, row: ParsedResumeData) -> tuple[ParsedResumeData, bool]:
        if row.source_parse_id:
            return row, False
        existing = self._existing_copy(row)
        if existing:
            return existing, False
        copy = ParsedResumeData(
            user_id=self.user_id, uploaded_file_id=row.uploaded_file_id, raw_text=row.raw_text or "",
            structured_json=row.structured_json or "{}", confidence_score=row.confidence_score,
            source_parse_id=row.id, edited_at=datetime.utcnow(),
        )
        self.db.add(copy)
        self.db.flush()
        self._move_extension_default(row.id, copy.id)
        return copy, True

    def _move_extension_default(self, old_id: int, new_id: int) -> None:
        try:
            from app.schemas.extension import ExtensionSettingsUpdate
            from app.services.extension.service import ExtensionService
            svc = ExtensionService(self.db, self.user_id)
            if svc.get_settings().default_resume_id == old_id:
                svc.update_settings(ExtensionSettingsUpdate(default_resume_id=new_id))
        except Exception as exc:  # never block an edit on the extension setting
            logger.warning("resume_editor_default_move_failed", error=str(exc)[:200])

    def save(self, parse_id: int, payload: dict) -> dict:
        row = self._owned(parse_id)
        section, op = payload["section"], payload.get("op") or "update"
        # Edits always build on the Edited version when one exists, so editing
        # the original after earlier edits never throws those edits away.
        base = row if row.source_parse_id else (self._existing_copy(row) or row)
        rd = _loads(base.structured_json)
        try:
            new_rd, before, after, index = apply_edit(
                rd, section, op, payload.get("index"), payload.get("fields"), payload.get("skills"))
        except EditError as exc:
            raise HTTPException(status_code=422, detail=str(exc))

        target, created = self._edit_target(row)
        target.structured_json = json.dumps(new_rd)
        target.edited_at = datetime.utcnow()

        answers = [a for a in (payload.get("answers") or []) if isinstance(a, dict) and str(a.get("answer") or "").strip()]
        if answers:
            stamp = datetime.utcnow().strftime("%Y-%m-%d")
            block = "\n".join(f"Q: {str(a.get('question') or '').strip()}\nA: {str(a.get('answer')).strip()[:1000]}" for a in answers)
            target.raw_text = f"{(target.raw_text or '').rstrip()}\n\n{ANSWERS_HEADER} ({stamp}) ---\n{block}\n"

        source = "ai" if payload.get("source") == "ai" else "manual"
        if section == "skills":
            b = {s.lower(): s for s in (before or {}).get("skills", [])}
            a = {s.lower(): s for s in (after or {}).get("skills", [])}
            for k in b.keys() - a.keys():
                self._log(target, section, None, "skill_removed", source, None, None, {"name": b[k]})
            for k in a.keys() - b.keys():
                self._log(target, section, None, "skill_added", source, None, None, {"name": a[k]})
        else:
            self._log(target, section, index, op, source, payload.get("instruction"), before, after)
        self.db.commit()
        self.db.refresh(target)

        try:
            from app.services.rag.service import RAGService
            RAGService(self.db, self.user_id).rebuild_index_for_resume(target.id)
        except Exception as exc:  # evidence index lag is recoverable; the edit is saved
            logger.warning("resume_editor_reindex_failed", parse_id=target.id, error=str(exc)[:200])

        return {"parse_id": target.id, "created_version": created, "resume": history_item(target, self._filename(target))}

    def _log(self, target, section, index, action, source, instruction, before, after) -> None:
        self.db.add(ResumeEditEvent(
            user_id=self.user_id, parsed_resume_id=target.id, section=section, item_index=index,
            action=action, source=source, instruction=(instruction or None) and str(instruction)[:1000],
            before_json=json.dumps(before) if before is not None else None,
            after_json=json.dumps(after) if after is not None else None,
        ))

    # ── advice + history ────────────────────────────────────────────────
    def skill_advice(self, parse_id: int) -> dict:
        row = self._owned(parse_id)
        src = build_source(_loads(row.structured_json), row.raw_text or "")
        return skill_advice(src, self._analyses(), self._removed_skills(row))

    def events(self, parse_id: int, limit: int = 50) -> list[dict]:
        row = self._owned(parse_id)
        evs = (
            self.db.query(ResumeEditEvent)
            .filter(ResumeEditEvent.user_id == self.user_id,
                    ResumeEditEvent.parsed_resume_id.in_(self._lineage(row)))
            .order_by(ResumeEditEvent.id.desc())
            .limit(limit)
            .all()
        )
        return [{
            "id": e.id, "section": e.section, "index": e.item_index, "action": e.action, "source": e.source,
            "instruction": e.instruction, "before": json.loads(e.before_json) if e.before_json else None,
            "after": json.loads(e.after_json) if e.after_json else None,
            "created_at": e.created_at.isoformat() if e.created_at else None,
        } for e in evs]


__all__ = ["ResumeEditorService", "history_item", "skills_of"]
