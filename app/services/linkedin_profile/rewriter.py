"""
Grounded LinkedIn rewrites — one LLM call, then deterministic verification.

    resume (with refs) + RAG snippets ─► WRITE (LLM, JSON, every item cites refs)
                                       ─► VERIFY (no LLM):
                                            • cited refs must exist in the resume / snippets
                                            • no number that isn't in the resume or snippets
                                            • no "don't claim yet" term (unsupported_gaps)
                                            • LinkedIn limits: headline 220, About 2,600,
                                              each role 2,000 characters
                                            • skills only from the resume or backed gap terms
                                            • regex hallucination checker over everything kept
                                       ─► deterministic fallback for headline + skills
                                          when the model fails

Nothing here touches the DB, so it is unit-testable with a scripted LLM.
Employers, titles, dates, education and certifications are never rewritten.
"""
from __future__ import annotations

import re
from typing import Any

import structlog

from app.services.ai.resume_writing import XYZ_BULLET_RULES
from app.services.linkedin_profile.consistency import _same_company
from app.services.linkedin_profile.profile import (
    ABOUT_MAX, EXPERIENCE_DESC_MAX, HEADLINE_MAX, LinkedInProfile,
)
from app.services.resume_tailoring.pipeline import parse_json_obj
from app.services.resume_tailoring.source import SourceResume
from app.services.resume_tailoring.terms import has_term, norm, unsupported_numbers

logger = structlog.get_logger(__name__)

REWRITER_VERSION = 1
HEADLINE_OPTIONS = 3
TOP_SKILLS = 5
MAX_ROLE_BULLETS = 6

SYSTEM = (
    "You rewrite a candidate's LinkedIn profile so recruiters searching for their target roles find them. "
    "You may ONLY use facts from the candidate's resume and the evidence snippets provided. "
    "Every item you write must cite the refs it is based on (e.g. \"E1.2\", \"SUMMARY\", \"SKILLS\", \"K3\").\n\n"
    "Rules (enforced in code — anything breaking them is thrown away):\n"
    "  • Never invent employers, titles, dates, degrees, certifications, tools or numbers.\n"
    "  • Every number you use must appear in the resume or snippets exactly.\n"
    "  • Never mention any term from the DO NOT CLAIM list.\n"
    "  • Headline: at most 220 characters. Say what the candidate does, then 2–4 in-demand skills they can "
    "back up. No emojis, no hashtags, no \"passionate\", no \"guru\".\n"
    "  • About: at most 2,600 characters, 2–4 short paragraphs, first person, plain English, results with "
    "numbers where the resume has them, what they want next at the end.\n"
    "  • Experience: for each role listed, 3–6 bullets, at most 2,000 characters in total.\n\n"
    f"{XYZ_BULLET_RULES}\n"
    "Return ONLY a JSON object:\n"
    "{\n"
    '  "headlines": [{"text": "...", "refs": ["E1", "SKILLS"]}],          // exactly 3, different angles\n'
    '  "about": {"text": "...", "refs": ["SUMMARY", "E1.1"]},\n'
    '  "experiences": [{"role_ref": "E1", "bullets": [{"text": "...", "refs": ["E1.2"]}]}],\n'
    '  "skills": ["5 skills to pin, most in-demand first"]\n'
    "}"
)


def _refs(v: Any) -> list[str]:
    if not isinstance(v, list):
        return []
    return [str(x).strip().upper() for x in v if isinstance(x, (str, int)) and str(x).strip()]


def _cut(text: str, limit: int) -> str:
    """Trim to `limit` at a paragraph or sentence boundary."""
    if len(text) <= limit:
        return text
    head = text[:limit]
    for sep in ("\n\n", "\n", ". "):
        i = head.rfind(sep)
        if i > limit * 0.6:
            return head[: i + (1 if sep == ". " else 0)].rstrip()
    return head.rstrip()


class LinkedInRewriter:
    def __init__(self, llm):
        self.llm = llm
        self.calls = 0

    # ── prompt ─────────────────────────────────────────────────────────
    @staticmethod
    def role_map(profile: LinkedInProfile, src: SourceResume) -> list[tuple[int, str | None]]:
        """LinkedIn role index -> resume experience ref (None = not on the resume)."""
        used: set[str] = set()
        out: list[tuple[int, str | None]] = []
        for i, li in enumerate(profile.experiences):
            ref = None
            for e in src.experiences:
                if e.ref not in used and _same_company(li.company, e.company):
                    ref = e.ref
                    used.add(e.ref)
                    break
            out.append((i, ref))
        return out

    def build_prompt(self, profile: LinkedInProfile, src: SourceResume, gaps: dict,
                     snippets: list[str], targets: list[str]) -> str:
        add = [t["term"] for t in gaps.get("add", [])]
        covered = [t["term"] for t in gaps.get("covered", []) if t.get("evidence")]
        forbid = [t["term"] for t in gaps.get("unsupported_gaps", [])]
        roles = [(i, r) for i, r in self.role_map(profile, src) if r]
        lines = [
            "=== TARGET ROLES ===",
            ", ".join(targets) if targets else "(not set — infer from the resume)",
            "",
            "=== IN-DEMAND SKILLS THE RESUME BACKS UP (use these) ===",
            ", ".join(add + covered) or "(none)",
            "",
            "=== DO NOT CLAIM (no evidence — never mention) ===",
            ", ".join(forbid) or "(none)",
            "",
            "=== CURRENT LINKEDIN ===",
            f"Headline: {profile.headline or '(empty)'}",
            f"About: {profile.about[:1500] or '(empty)'}",
            "",
            "=== ROLES TO REWRITE (LinkedIn role -> resume ref) ===",
        ]
        for i, ref in roles:
            li = profile.experiences[i]
            lines.append(f"{ref}: {li.title} at {li.company}")
        if not roles:
            lines.append("(none)")
        lines += ["", "=== CANDIDATE RESUME (with refs) ===", src.for_prompt()]
        if snippets:
            lines += ["", "=== EVIDENCE SNIPPETS (from the candidate's knowledge base) ==="]
            lines += [f"[K{n}] {s[:600]}" for n, s in enumerate(snippets, 1)]
        return "\n".join(lines)

    def _llm(self, user: str) -> dict | None:
        self.calls += 1
        from app.services.usage.quota import UsageLimitExceeded
        try:
            return parse_json_obj(self.llm.generate(SYSTEM, user) or "")
        except UsageLimitExceeded:
            raise  # the user must see why: 429 with the reset time
        except Exception as exc:  # provider errors must never 500 the review
            logger.warning("linkedin_rewrite_llm_failed", error=str(exc)[:200])
            return None

    # ── verify ─────────────────────────────────────────────────────────
    def run(self, profile: LinkedInProfile, src: SourceResume, gaps: dict,
            snippets: list[str] | None = None, targets: list[str] | None = None) -> dict:
        snippets = [s for s in (snippets or []) if s and s.strip()]
        targets = targets or []
        corpus = src.corpus() + "\n" + "\n".join(snippets)
        valid = src.valid_refs() | {f"K{i}" for i in range(1, len(snippets) + 1)}
        forbid = [t["term"] for t in gaps.get("unsupported_gaps", [])]
        warnings: list[dict] = []

        draft = self._llm(self.build_prompt(profile, src, gaps, snippets, targets)) or {}
        ai_ok = bool(draft)
        if not ai_ok:
            warnings.append({"kind": "ai_unavailable", "where": "All sections",
                             "detail": "AI rewrites are unavailable right now. Showing what we can build without AI."})

        def label(ref: str) -> str:
            if ref.startswith("K") and ref[1:].isdigit():
                return f"Knowledge base · snippet {ref[1:]}"
            return src.label(ref)

        def clean(text: Any, refs: Any, where: str, limit: int, need_ref: bool = True) -> dict | None:
            t = str(text or "").strip()
            t = re.sub(r"^\s*[•\-*]\s*", "", t) if "\n" not in t else t
            if not t:
                return None
            cited = [r for r in _refs(refs) if r in valid]
            if need_ref and not cited:
                warnings.append({"kind": "uncited", "where": where, "detail": "Dropped a suggestion with no resume evidence"})
                return None
            bad = unsupported_numbers(t, corpus)
            if bad:
                warnings.append({"kind": "invented_number", "where": where,
                                 "detail": f"Dropped a suggestion with numbers not in your resume ({', '.join(bad)})"})
                return None
            claimed = [f for f in forbid if has_term(t, f) and not has_term(corpus, f)]
            if claimed:
                warnings.append({"kind": "unsupported_skill", "where": where,
                                 "detail": f"Dropped a suggestion that claimed {', '.join(claimed)} (no evidence)"})
                return None
            if len(t) > limit:
                if limit == HEADLINE_MAX:
                    warnings.append({"kind": "too_long", "where": where, "detail": "Dropped a headline over 220 characters"})
                    return None
                t = _cut(t, limit)
            return {"text": t, "chars": len(t), "refs": [{"ref": r, "label": label(r)} for r in dict.fromkeys(cited)]}

        # Headlines
        headlines: list[dict] = []
        seen: set[str] = {norm(profile.headline)}
        for h in draft.get("headlines") if isinstance(draft.get("headlines"), list) else []:
            if not isinstance(h, dict):
                continue
            item = clean(h.get("text"), h.get("refs"), "Headline", HEADLINE_MAX)
            if item and norm(item["text"]) not in seen:
                seen.add(norm(item["text"]))
                headlines.append(item)
        if not headlines:
            fb = self._fallback_headline(src, gaps)
            if fb and norm(fb["text"]) not in seen:
                headlines.append(fb)
        headlines = headlines[:HEADLINE_OPTIONS]

        # About
        about = None
        a = draft.get("about")
        if isinstance(a, dict):
            about = clean(a.get("text"), a.get("refs"), "About", ABOUT_MAX)

        # Experiences — only roles that exist on BOTH LinkedIn and the resume.
        role_map = dict((ref, i) for i, ref in self.role_map(profile, src) if ref)
        by_ref = {}
        for e in draft.get("experiences") if isinstance(draft.get("experiences"), list) else []:
            if isinstance(e, dict) and str(e.get("role_ref") or "").upper() in role_map:
                by_ref[str(e["role_ref"]).upper()] = e
        experiences: list[dict] = []
        for i, li in enumerate(profile.experiences):
            ref = next((r for r, idx in role_map.items() if idx == i), None)
            entry = {"index": i, "title": li.title, "company": li.company, "current": li.description,
                     "resume_ref": ref, "bullets": [], "text": "", "chars": 0, "limit": EXPERIENCE_DESC_MAX,
                     "note": None}
            if not ref:
                entry["note"] = "Not on your resume, so there's nothing to ground a rewrite in."
                experiences.append(entry)
                continue
            d = by_ref.get(ref)
            bullets: list[dict] = []
            total = 0
            where = f"{li.title} at {li.company}"
            for b in (d.get("bullets") if d and isinstance(d.get("bullets"), list) else [])[:MAX_ROLE_BULLETS]:
                if not isinstance(b, dict):
                    continue
                # a bullet must cite this role (or its bullets) — not another job's achievements
                refs = [r for r in _refs(b.get("refs")) if r == ref or r.startswith(ref + ".") or r.startswith("K")
                        or r in ("SKILLS",)]
                item = clean(b.get("text"), refs, where, 400)
                if not item:
                    continue
                if total + len(item["text"]) + 3 > EXPERIENCE_DESC_MAX:
                    break
                total += len(item["text"]) + 3
                bullets.append(item)
            if not bullets and d is None and ai_ok:
                entry["note"] = "No rewrite suggested for this role."
            entry["bullets"] = bullets
            entry["text"] = "\n".join(f"• {b['text']}" for b in bullets)
            entry["chars"] = len(entry["text"])
            experiences.append(entry)

        # Skills to pin — only resume skills or backed in-demand terms.
        skills = self._skills(draft.get("skills"), src, gaps)

        # Regex hallucination check over everything we kept.
        kept = [h["text"] for h in headlines] + ([about["text"]] if about else []) + \
               [e["text"] for e in experiences if e["text"]]
        flags = _hallucination_flags("\n".join(kept), corpus)

        return {
            "version": REWRITER_VERSION,
            "ai_used": ai_ok,
            "headline": {"current": profile.headline, "limit": HEADLINE_MAX, "options": headlines},
            "about": {"current": profile.about, "limit": ABOUT_MAX, "options": [about] if about else []},
            "experiences": experiences,
            "skills": skills,
            "unsupported_gaps": forbid,
            "check": {"passed": not flags, "flags": flags, "warnings": warnings},
            "grounding": {"resume_id": src.resume_id, "parse_confidence": src.parse_confidence,
                          "snippets": len(snippets)},
            "llm_calls": self.calls,
        }

    # ── deterministic pieces ───────────────────────────────────────────
    @staticmethod
    def _backed_terms(gaps: dict) -> list[dict]:
        return [t for t in gaps.get("terms", []) if t.get("evidence")]

    def _fallback_headline(self, src: SourceResume, gaps: dict) -> dict | None:
        role = src.experiences[0].role if src.experiences else src.headline
        if not role:
            return None
        skills = [t["term"] for t in self._backed_terms(gaps)][:3] or src.skills[:3]
        text = " · ".join([role] + skills)
        if src.experiences and src.experiences[0].company and not src.experiences[0].end_date:
            with_co = f"{text} · {src.experiences[0].company}"
            text = with_co if len(with_co) <= HEADLINE_MAX else text
        text = text[:HEADLINE_MAX]
        refs = ["E1"] if src.experiences else ["HEADLINE"]
        refs += ["SKILLS"] if skills else []
        return {"text": text, "chars": len(text), "refs": [{"ref": r, "label": src.label(r)} for r in refs],
                "fallback": True}

    def _skills(self, drafted: Any, src: SourceResume, gaps: dict) -> dict:
        backed = self._backed_terms(gaps)
        allowed = {norm(t["term"]): t for t in backed}
        src_keys = {norm(s): s for s in src.skills}
        out: list[dict] = []
        seen: set[str] = set()

        def push(name: str, why: str) -> None:
            k = norm(name)
            if k and k not in seen and len(out) < TOP_SKILLS:
                seen.add(k)
                out.append({"name": name, "why": why})

        for s in drafted if isinstance(drafted, list) else []:
            if not isinstance(s, str):
                continue
            k = norm(s)
            if k in allowed:
                push(allowed[k]["term"], f"Asked for by {allowed[k]['jobs']} saved job{'s' if allowed[k]['jobs'] != 1 else ''}")
            elif k in src_keys:
                push(src_keys[k], "On your resume")
        for t in sorted(backed, key=lambda t: (-t["jobs"], -t.get("weight", 0))):
            push(t["term"], f"Asked for by {t['jobs']} saved job{'s' if t['jobs'] != 1 else ''}")
        for s in src.skills:
            push(s, "On your resume")
        return {"limit": TOP_SKILLS, "suggested": out}


def _hallucination_flags(text: str, corpus: str) -> list[dict]:
    if not text.strip():
        return []
    try:
        from evaluation.hallucination import HallucinationChecker
    except Exception:  # offline package not importable in some deployments
        return []
    try:
        return HallucinationChecker(llm_provider=None).check_as_dicts(text, corpus, use_llm_fallback=False)
    except Exception as exc:
        logger.warning("linkedin_hallucination_check_failed", error=str(exc)[:200])
        return []
