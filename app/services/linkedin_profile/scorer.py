"""
Profile Score — deterministic, explainable, 0–100. No LLM: the same profile,
resume and saved jobs always give the same number.

Signal budget (total max = 100 pts)
┌──────────────────────────────┬─────────┬──────────────────────────────────────┐
│ Signal                       │ Max pts │ Neutral fallback                     │
├──────────────────────────────┼─────────┼──────────────────────────────────────┤
│ completeness                 │   15    │ unknown photo/banner (PDF) = half    │
│ headline                     │   15    │ no saved jobs: skill part = half     │
│ about                        │   15    │ no saved jobs: skill part = half     │
│ quantified_results           │   20    │ —                                    │
│ skills_match                 │   20    │ no saved jobs / no backed terms = 10 │
│ resume_consistency           │   15    │ no resume = 10                       │
└──────────────────────────────┴─────────┴──────────────────────────────────────┘

Truthfulness: skills_match and the keyword parts of headline/about only count
terms the RESUME backs up. A profile never scores higher for claiming skills
the candidate has no evidence for.
"""
from __future__ import annotations

import re

from app.services.linkedin_profile.consistency import consistency_penalty
from app.services.linkedin_profile.profile import HEADLINE_MAX, LinkedInProfile
from app.services.resume_tailoring.source import SourceResume
from app.services.resume_tailoring.terms import find_alias, has_term, numbers_in

SCORER_VERSION = "2026-12-03.1"

MAX = {
    "completeness": 15,
    "headline": 15,
    "about": 15,
    "quantified_results": 20,
    "skills_match": 20,
    "resume_consistency": 15,
}
LABELS = {
    "completeness": "Profile complete",
    "headline": "Headline",
    "about": "About section",
    "quantified_results": "Results with numbers",
    "skills_match": "Skills your saved jobs ask for",
    "resume_consistency": "Matches your resume",
}


def tier(score: int) -> str:
    return "Strong" if score >= 75 else "Good" if score >= 50 else "Low"


def _on(text: str, term: str) -> bool:
    return bool(text) and (has_term(text, term) or find_alias(text, term) is not None)


def _has_metric(text: str) -> bool:
    """A number that reads as a result (not just a year)."""
    for n in numbers_in(text or ""):
        core = re.sub(r"[^\d.]", "", n)
        if not core:
            continue
        if re.fullmatch(r"(19|20)\d{2}", core) and not n.endswith(("%", "k", "m", "x")):
            continue
        return True
    return False


def _sentence(notes: list[str]) -> str:
    s = "; ".join(notes)
    return s[:1].upper() + s[1:]


def _sig(key: str, points: float, detail: str, neutral: bool = False) -> dict:
    p = max(0.0, min(float(MAX[key]), points))
    return {"label": LABELS[key], "points": round(p, 1), "max": MAX[key], "detail": detail, "neutral": neutral}


def score_profile(
    profile: LinkedInProfile,
    src: SourceResume | None,
    gaps: dict,
    consistency: list[dict],
) -> tuple[int, dict]:
    """Returns (score 0–100, breakdown {signal: {label, points, max, detail, neutral}})."""
    # Only terms the resume backs up ("add", or "covered" with resume evidence) count.
    backed = [t["term"] for t in gaps.get("terms", []) if t.get("evidence")]
    has_jobs = bool(gaps.get("jobs_considered"))
    breakdown: dict[str, dict] = {}

    # ── completeness (15) ────────────────────────────────────────────────
    pts, missing = 0.0, []
    for ok, w, name in (
        (profile.has_photo, 2, "photo"), (profile.has_banner, 1, "banner"),
        (profile.has_custom_url, 1, "custom URL"),
    ):
        if ok is None:
            pts += w / 2
        elif ok:
            pts += w
        else:
            missing.append(name)
    for ok, w, name in (
        (bool(profile.headline), 2, "headline"), (bool(profile.about), 2, "About"),
        (bool(profile.experiences), 3, "experience"), (len(profile.skills) >= 5, 2, "5+ skills"),
        (bool(profile.education) or not (src and src.education), 2, "education"),
    ):
        if ok:
            pts += w
        else:
            missing.append(name)
    breakdown["completeness"] = _sig(
        "completeness", pts, "Missing: " + ", ".join(missing) if missing else "Every section is filled in")

    # ── headline (15) ────────────────────────────────────────────────────
    h = profile.headline
    pts, notes = 0.0, []
    role_words = [src.experiences[0].role] if src and src.experiences and src.experiences[0].role else []
    if h:
        if role_words and _on(h, role_words[0]) or (src and src.headline and _on(h, src.headline)):
            pts += 5
        elif re.search(r"engineer|developer|manager|analyst|designer|scientist|consultant|lead|director|"
                       r"specialist|architect|officer|head|recruiter|marketer|accountant", h, re.I):
            pts += 4
        else:
            notes.append("doesn't say what you do")
        if backed:
            hits = [t for t in backed if _on(h, t)]
            pts += min(3, len(hits)) * 2.5
            if not hits:
                notes.append("no in-demand skills you can back up")
        else:
            pts += 3.75  # neutral: nothing to measure against
        if 60 <= len(h) <= HEADLINE_MAX:
            pts += 2.5
        else:
            notes.append("under 60 characters" if len(h) < 60 else "over 220 characters")
    else:
        notes.append("empty")
    breakdown["headline"] = _sig("headline", pts, _sentence(notes) if notes else "Says what you do, with in-demand skills",
                                 neutral=not backed)

    # ── about (15) ───────────────────────────────────────────────────────
    a = profile.about
    pts, notes = 0.0, []
    if a:
        n = len(a)
        pts += 5 if n >= 600 else 3 if n >= 200 else 1
        if n < 600:
            notes.append(f"{n} characters (aim for 600+)")
        if _has_metric(a):
            pts += 3
        else:
            notes.append("no results with numbers")
        if backed:
            hits = [t for t in backed if _on(a, t)]
            pts += 4 if len(hits) >= 3 else len(hits) * 1.3
            if len(hits) < 3:
                notes.append(f"{len(hits)} of your in-demand skills mentioned")
        else:
            pts += 2
        paras = [p for p in re.split(r"\n\s*\n|\n", a) if p.strip()]
        if len(paras) >= 2:
            pts += 3
        else:
            notes.append("one block of text")
    else:
        notes.append("empty")
    breakdown["about"] = _sig("about", pts, _sentence(notes) if notes else "Clear, specific and results-led",
                              neutral=not backed)

    # ── quantified results (20) ──────────────────────────────────────────
    exps = profile.experiences
    if exps:
        with_metric = sum(1 for e in exps if _has_metric(e.description))
        pts = 20 * with_metric / len(exps)
        detail = f"{with_metric} of {len(exps)} roles show a result with a number"
    else:
        pts, detail = 0, "No roles on your profile yet"
    breakdown["quantified_results"] = _sig("quantified_results", pts, detail)

    # ── skills match (20) ────────────────────────────────────────────────
    if not has_jobs:
        breakdown["skills_match"] = _sig("skills_match", 10, "Save a few jobs to measure this", neutral=True)
    elif not backed:
        breakdown["skills_match"] = _sig("skills_match", 10, "None of your saved jobs' skills are backed by your resume yet",
                                         neutral=True)
    else:
        weights = {t["term"]: t.get("weight", 1) or 1 for t in gaps["terms"]}
        total = sum(weights[t] for t in backed)
        hit = sum(weights[t] for t in backed if _on(profile.text(), t))
        missing_n = sum(1 for t in backed if not _on(profile.text(), t))
        breakdown["skills_match"] = _sig(
            "skills_match", 20 * hit / total if total else 10,
            f"{missing_n} skill{'s' if missing_n != 1 else ''} your resume backs up {'are' if missing_n != 1 else 'is'} missing"
            if missing_n else "Every in-demand skill you can back up is on your profile",
        )

    # ── resume consistency (15) ──────────────────────────────────────────
    if src is None or not (src.experiences or src.education):
        breakdown["resume_consistency"] = _sig("resume_consistency", 10, "Upload a resume to check this", neutral=True)
    else:
        pen = consistency_penalty(consistency)
        n = sum(1 for i in consistency if i.get("severity") == "medium")
        breakdown["resume_consistency"] = _sig(
            "resume_consistency", 15 - pen,
            f"{n} difference{'s' if n != 1 else ''} found" if n else "Lines up with your resume")

    total = round(sum(v["points"] for v in breakdown.values()))
    return max(0, min(100, total)), breakdown
