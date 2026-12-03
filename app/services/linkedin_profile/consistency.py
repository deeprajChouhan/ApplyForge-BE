"""
Resume vs LinkedIn consistency — deterministic, no LLM.

Recruiters cross-check the two. We flag what they would notice:
  title_mismatch      same employer, different job title
  start_date_mismatch same employer, start dates 2+ months apart (or different years)
  end_date_mismatch   same employer, one says "Present" and the other has an end date,
                      or end dates 2+ months apart
  missing_on_linkedin a recent role (or a degree) on the resume that LinkedIn doesn't show
  missing_on_resume   a LinkedIn role the resume doesn't have (informational)

The resume is NOT assumed to be right: the UI says "fix whichever one is wrong".
"""
from __future__ import annotations

import re
from datetime import date

from app.services.linkedin.service import _tokenise, fuzzy_company_match
from app.services.linkedin_profile.profile import LinkedInProfile, months_apart, norm_date, pretty_date
from app.services.resume_tailoring.source import SourceResume, SrcExperience
from app.services.resume_tailoring.terms import norm

RECENT_YEARS = 10
SEVERITY_PENALTY = {"medium": 3, "low": 1}


def _same_company(a: str, b: str) -> bool:
    if not a or not b:
        return False
    if norm(a) == norm(b):
        return True
    return fuzzy_company_match(a, b)


def _title_tokens(t: str) -> list[str]:
    return re.findall(r"[a-z0-9+#]+", norm(t))


def _title_relation(a: str, b: str) -> str:
    """'same' | 'close' (one contains the other, e.g. a seniority prefix) | 'different'."""
    ta, tb = _title_tokens(a), _title_tokens(b)
    if not ta or not tb:
        return "same"
    if ta == tb:
        return "same"
    sa, sb = set(ta), set(tb)
    if sa <= sb or sb <= sa:
        return "close"
    return "different"


def _is_recent(e: SrcExperience, today: date) -> bool:
    end = norm_date(e.end_date)
    if not end:
        return True
    return int(end[:4]) >= today.year - RECENT_YEARS


def check_consistency(profile: LinkedInProfile, src: SourceResume | None, today: date | None = None) -> list[dict]:
    if src is None:
        return []
    today = today or date.today()
    issues: list[dict] = []
    used_li: set[int] = set()

    for e in src.experiences:
        match_idx = None
        for i, li in enumerate(profile.experiences):
            if i in used_li:
                continue
            if _same_company(e.company, li.company):
                match_idx = i
                break
        if match_idx is None:
            if _is_recent(e, today) and e.company:
                issues.append({
                    "kind": "missing_on_linkedin", "severity": "medium", "field": "experience",
                    "company": e.company, "linkedin": None, "resume": f"{e.role} at {e.company}",
                    "message": f"{e.role or 'Your role'} at {e.company} is on your resume but not on LinkedIn",
                })
            continue
        used_li.add(match_idx)
        li = profile.experiences[match_idx]
        company = e.company or li.company

        rel = _title_relation(li.title, e.role)
        if rel != "same":
            issues.append({
                "kind": "title_mismatch", "severity": "medium" if rel == "different" else "low",
                "field": "title", "company": company, "linkedin": li.title, "resume": e.role,
                "message": f"Job title at {company}",
            })

        rs, ls = norm_date(e.start_date), norm_date(li.start_date)
        gap = months_apart(rs, ls)
        if gap is not None and gap >= 2:
            issues.append({
                "kind": "start_date_mismatch", "severity": "medium", "field": "start_date",
                "company": company, "linkedin": pretty_date(ls), "resume": pretty_date(rs),
                "message": f"Start date at {company}",
            })

        re_, le = norm_date(e.end_date), norm_date(li.end_date)
        if bool(re_) != bool(le):
            issues.append({
                "kind": "end_date_mismatch", "severity": "medium", "field": "end_date",
                "company": company, "linkedin": pretty_date(le), "resume": pretty_date(re_),
                "message": f"End date at {company}",
            })
        else:
            gap = months_apart(re_, le)
            if gap is not None and gap >= 2:
                issues.append({
                    "kind": "end_date_mismatch", "severity": "medium", "field": "end_date",
                    "company": company, "linkedin": pretty_date(le), "resume": pretty_date(re_),
                    "message": f"End date at {company}",
                })

    for i, li in enumerate(profile.experiences):
        if i not in used_li and li.company:
            issues.append({
                "kind": "missing_on_resume", "severity": "low", "field": "experience",
                "company": li.company, "linkedin": f"{li.title} at {li.company}".strip(), "resume": None,
                "message": f"{li.title or 'A role'} at {li.company} is on LinkedIn but not on your resume",
            })

    # Education: every resume degree should be findable on LinkedIn.
    li_schools = [_tokenise(ed.school) for ed in profile.education if ed.school]
    for edu in src.education:
        edu_tokens = _tokenise(edu)
        if not edu_tokens:
            continue
        found = any(s and len(s & edu_tokens) / len(s) >= 0.6 for s in li_schools)
        if not found:
            issues.append({
                "kind": "missing_on_linkedin", "severity": "medium", "field": "education",
                "company": None, "linkedin": None, "resume": edu,
                "message": f"{edu} is on your resume but not on LinkedIn",
            })
    return issues


def consistency_penalty(issues: list[dict]) -> int:
    return sum(SEVERITY_PENALTY.get(i.get("severity"), 0) for i in issues)
