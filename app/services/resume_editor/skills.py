"""
Skill advice — deterministic, no LLM, no tokens.

For every skill on the resume, how many of the user's saved jobs ask for it
(alias-aware: "Postgres" counts for "PostgreSQL") and whether the resume's
experience or projects actually show it. Then:

  keep               asked for by saved jobs
  keep_backed        not asked for, but shown in your experience
  consider_removing  not asked for and not shown anywhere but the skills list
  unknown            no saved jobs to compare against yet

Plus, from the saved jobs' most-asked terms:
  removed   skills the user took off; flagged "restore" when jobs still ask for them
  add       in demand and the resume backs it, but it's missing from Skills
  upgrade   in demand and NOT backed — learn it, or add a project that shows it
            (never written onto the resume for them)
"""
from __future__ import annotations

from app.services.linkedin_profile.gaps import SOURCE_WEIGHT, _evidence, collect_target_terms, term_key
from app.services.resume_tailoring.source import SourceResume
from app.services.resume_tailoring.terms import find_alias, has_term, norm

MAX_SUGGESTIONS = 8


def _on(text: str, term: str) -> bool:
    return bool(text) and (has_term(text, term) or find_alias(text, term) is not None)


def _job_blobs(analyses: list[dict]) -> list[str]:
    out = []
    for a in analyses:
        if not isinstance(a, dict):
            continue
        vals = []
        for k in SOURCE_WEIGHT:
            v = a.get(k)
            if isinstance(v, list):
                vals += [str(x) for x in v if isinstance(x, str)]
        if vals:
            out.append("\n".join(vals))
    return out


def _work_text(src: SourceResume) -> str:
    parts = []
    for e in src.experiences:
        parts += [e.role, *e.bullets]
    for p in src.projects:
        parts += [p.name, p.technologies, *p.bullets]
    parts.append(src.summary)
    return "\n".join(x for x in parts if x)


def skill_advice(src: SourceResume, analyses: list[dict], removed: list[str], scope: str = "library") -> dict:
    """scope="job": advice for one application (its own job description)."""
    blobs = _job_blobs(analyses)
    n_jobs = len(blobs)
    work = _work_text(src)

    def jobs_for(term: str) -> int:
        return sum(1 for b in blobs if _on(b, term))

    rows = []
    for s in src.skills:
        jobs = jobs_for(s)
        shown = _on(work, s)
        job = scope == "job"
        if n_jobs == 0:
            verdict = "unknown"
            reason = ("Analyse this job description to see which skills it asks for." if job
                      else "Save a few jobs and we'll show how often each skill is asked for.")
        elif jobs:
            verdict = "keep"
            reason = "This job asks for it." if job else f"Asked for in {jobs} of your {n_jobs} saved jobs."
        elif shown:
            verdict = "keep_backed"
            reason = ("This job doesn't ask for it, but your experience shows it." if job
                      else "Your saved jobs don't ask for it, but your experience shows it.")
        else:
            verdict = "consider_removing"
            reason = ("This job doesn't ask for it, and it isn't shown in your experience. Removing it makes room." if job
                      else f"None of your {n_jobs} saved jobs ask for it, and it isn't shown in your experience.")
        rows.append({"name": s, "verdict": verdict, "jobs": jobs, "shown_in_work": shown, "reason": reason})
    order = {"keep": 0, "keep_backed": 1, "unknown": 2, "consider_removing": 3}
    rows.sort(key=lambda r: (order[r["verdict"]], -r["jobs"]))

    have = {term_key(s) for s in src.skills}
    removed_rows = []
    for s in removed:
        if term_key(s) in have:
            continue
        jobs = jobs_for(s)
        if scope == "job":
            why = "You removed it, but this job asks for it." if jobs else "You removed it. This job doesn't ask for it."
        else:
            why = (f"You removed it, but {jobs} of your saved jobs ask for it." if jobs
                   else "You removed it. None of your saved jobs ask for it.")
        removed_rows.append({"name": s, "jobs": jobs, "verdict": "restore" if jobs else "fine", "reason": why})

    terms, _ = collect_target_terms(analyses)
    add, upgrade = [], []
    removed_keys = {term_key(s) for s in removed}
    for t in terms:
        if t.key in have or any(_on(s, t.term) for s in src.skills) or t.key in removed_keys:
            continue
        ev = _evidence(src, t.term)
        if not ev and src.raw_text and _on(src.raw_text, t.term):
            ev = {"ref": "RAW", "label": "Your resume text", "quote": ""}
        asked = "This job asks for it" if scope == "job" else f"Asked for in {t.jobs} saved jobs"
        if ev and len(add) < MAX_SUGGESTIONS:
            add.append({"term": t.term, "jobs": t.jobs, "evidence": ev,
                        "reason": f"{asked} and your resume already shows it."})
        elif not ev and len(upgrade) < MAX_SUGGESTIONS:
            upgrade.append({"term": t.term, "jobs": t.jobs,
                            "reason": f"{asked}, but nothing on your resume shows it yet. "
                                      "Learn it, or add a project that uses it."})
    return {"jobs_considered": n_jobs, "skills": rows, "removed": removed_rows, "add": add, "upgrade": upgrade,
            "summary": {
                "keep": sum(1 for r in rows if r["verdict"] in ("keep", "keep_backed")),
                "consider_removing": sum(1 for r in rows if r["verdict"] == "consider_removing"),
                "restore": sum(1 for r in removed_rows if r["verdict"] == "restore"),
            }}


__all__ = ["skill_advice", "norm"]
