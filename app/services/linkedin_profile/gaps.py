"""
Keyword gaps: what the user's saved jobs keep asking for, split by evidence.

Deterministic — no LLM. Term matching reuses the tailoring matcher (word
boundaries + versioned alias groups), so "Java" never matches "JavaScript"
and "PostgreSQL" counts as evidence for "Postgres".

For every target term:
  covered          — already on the LinkedIn profile
  add              — NOT on LinkedIn, but the resume backs it up (with a quote)
  unsupported_gap  — NOT on LinkedIn and NO resume evidence: shown as
                     "don't claim yet" and never written into a rewrite
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field

from app.services.linkedin_profile.profile import LinkedInProfile
from app.services.resume_tailoring.aliases import ALIAS_INDEX
from app.services.resume_tailoring.source import SourceResume
from app.services.resume_tailoring.terms import find_alias, has_term, norm

MAX_TERMS = 25
MAX_JOBS = 30
TERM_MAX_WORDS = 4
SOURCE_WEIGHT = {"required_skills": 3, "suggested_keywords": 2, "key_skills": 2,
                 "preferred_skills": 1, "keywords": 1}

# Words that show up in JD keyword lists but are not skills anyone searches for.
GENERIC = frozenset({
    "experience", "experienced", "team", "teams", "skills", "work", "working", "strong", "ability",
    "years", "role", "job", "company", "candidate", "requirements", "responsibilities", "knowledge",
    "excellent", "good", "great", "understanding", "environment", "opportunity", "development",
    "about", "join", "including", "using", "who", "what", "will", "must", "should", "plus",
})


def term_key(term: str) -> str:
    """Alias-aware identity: 'Postgres' and 'PostgreSQL' share a key."""
    k = norm(term).strip(" .,;:")
    group = ALIAS_INDEX.get(k)
    return min(group) if group else k


@dataclass
class TargetTerm:
    term: str
    key: str
    jobs: int = 0
    weight: int = 0
    spellings: dict = field(default_factory=dict)


def collect_target_terms(analyses: list[dict]) -> tuple[list[TargetTerm], int]:
    """Aggregate terms across job analyses -> (ranked terms, jobs considered)."""
    by_key: dict[str, TargetTerm] = {}
    jobs = 0
    for a in analyses[:MAX_JOBS]:
        if not isinstance(a, dict):
            continue
        seen_here: dict[str, int] = {}
        for src_key, w in SOURCE_WEIGHT.items():
            vals = a.get(src_key)
            if not isinstance(vals, list):
                continue
            for raw in vals:
                if not isinstance(raw, str):
                    continue
                t = " ".join(raw.split()).strip(" .,;:")
                if not t or len(t) > 60 or len(t.split()) > TERM_MAX_WORDS:
                    continue
                if norm(t) in GENERIC or len(norm(t)) < 2:
                    continue
                k = term_key(t)
                seen_here[k] = max(seen_here.get(k, 0), w)
                tt = by_key.setdefault(k, TargetTerm(term=t, key=k))
                tt.spellings[t] = tt.spellings.get(t, 0) + 1
        if seen_here:
            jobs += 1
        for k, w in seen_here.items():
            by_key[k].jobs += 1
            by_key[k].weight += w
    terms = list(by_key.values())
    for t in terms:  # display the spelling the jobs use most
        t.term = max(t.spellings.items(), key=lambda kv: (kv[1], -len(kv[0])))[0]
    min_jobs = 2 if jobs >= 4 else 1
    terms = [t for t in terms if t.jobs >= min_jobs]
    terms.sort(key=lambda t: (-t.jobs, -t.weight, t.term.lower()))
    return terms[:MAX_TERMS], jobs


def analyses_from_rows(rows: list) -> list[dict]:
    """JobApplication rows -> analysis dicts (stored LLM analysis, else regex insights)."""
    from app.services.scoring.service import JDInsightExtractor
    out: list[dict] = []
    for r in rows:
        a: dict = {}
        if getattr(r, "jd_analysis_json", None):
            try:
                v = json.loads(r.jd_analysis_json)
                a = v if isinstance(v, dict) else {}
            except (json.JSONDecodeError, TypeError):
                a = {}
        if not any(isinstance(a.get(k), list) and a.get(k) for k in SOURCE_WEIGHT):
            jd = getattr(r, "job_description", "") or ""
            if len(jd) >= 50:
                a = JDInsightExtractor.extract(jd, r.company_name or "", r.role_title or "")
        if a:
            out.append(a)
    return out


def _on(text: str, term: str) -> bool:
    return bool(text) and (has_term(text, term) or find_alias(text, term) is not None)


def _evidence(src: SourceResume, term: str) -> dict | None:
    """First place in the resume that backs the term up: {ref, label, quote}."""
    for coll in (src.experiences, src.projects):
        for item in coll:
            for i, b in enumerate(item.bullets, 1):
                if _on(b, term):
                    ref = f"{item.ref}.{i}"
                    return {"ref": ref, "label": src.label(ref), "quote": b[:160]}
    for s in src.skills:
        if _on(s, term):
            return {"ref": "SKILLS", "label": "Skills", "quote": s}
    if _on(src.summary, term):
        return {"ref": "SUMMARY", "label": "Summary", "quote": src.summary[:160]}
    if _on(src.headline, term):
        return {"ref": "HEADLINE", "label": "Headline", "quote": src.headline}
    for p in src.projects:
        if _on(p.technologies, term):
            return {"ref": p.ref, "label": src.label(p.ref), "quote": p.technologies[:160]}
    for c in src.certifications:
        if _on(c, term):
            return {"ref": "CERTIFICATIONS", "label": "Certifications", "quote": c}
    return None


def keyword_gaps(profile: LinkedInProfile, src: SourceResume | None, terms: list[TargetTerm], jobs: int) -> dict:
    li_text = profile.text()
    rows = []
    for t in terms:
        on_profile = _on(li_text, t.term)
        ev = _evidence(src, t.term) if src else None
        if on_profile:
            status = "covered"
        elif ev:
            status = "add"
        else:
            status = "unsupported_gap"
        rows.append({"term": t.term, "jobs": t.jobs, "weight": t.weight, "status": status,
                     "on_profile": on_profile, "evidence": ev})
    return {
        "jobs_considered": jobs,
        "terms": rows,
        "add": [r for r in rows if r["status"] == "add"],
        "unsupported_gaps": [r for r in rows if r["status"] == "unsupported_gap"],
        "covered": [r for r in rows if r["status"] == "covered"],
    }
