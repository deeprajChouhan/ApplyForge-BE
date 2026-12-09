"""
Grounded AI edits for ONE resume section — one LLM call, then deterministic checks.

    section + resume (with refs) + raw text + the user's answers + target job terms
        ─► WRITE (LLM, JSON): either rewritten lines that each cite refs,
                              or questions when the evidence can't support the request
        ─► VERIFY (no LLM):
             • every line cites a ref that exists (resume item, [RAW] text, [A#] answer)
             • no number that isn't in the resume or the user's answers
             • no "do not claim" job term (the resume doesn't back it)
             • project technologies only if the evidence mentions them
             • regex hallucination checker over what's kept (flags, shown in the UI)

What the user asked for decides the pre-checks:
  • "Add numbers" with no figure anywhere for this item → ask first (no LLM call).
  • A new project with no answers yet → ask first (no LLM call).
  • Fewer lines than asked survive verification → partial result + follow-up questions.

Employers, titles, dates, degrees and certifications are never rewritten here.
Nothing in this module touches the DB, so it is unit-testable with a scripted LLM.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

import structlog

from app.services.ai.resume_writing import XYZ_BULLET_RULES
from app.services.resume_tailoring.pipeline import parse_json_obj
from app.services.resume_tailoring.source import SourceResume, SrcExperience, SrcProject
from app.services.resume_tailoring.terms import find_alias, has_term, norm, numbers_in, split_bullets, unsupported_numbers
from app.services.resume_editor.sections import AI_SECTIONS, get_item, items, skills_of

logger = structlog.get_logger(__name__)

EDITOR_VERSION = 1
MAX_LINE_CHARS = 260
MAX_QUESTIONS = 4
HEADLINE_MAX = 160
SUMMARY_MAX = 900

PRESETS: dict[str, str] = {
    "densify": "Expand it to {min}–{max} bullets, using every relevant detail in the evidence.",
    "numbers": "Add measurable results (users, %, time saved, money, scale, team size) — only figures that appear in the evidence.",
    "jd": "Use the target job's wording for the skills and terms the evidence backs up.",
    "ats": "Make it ATS-friendly: plain text, one accomplishment per bullet, a past-tense action verb first "
           "(present tense for a current role), keywords written out in full, no symbols or emojis.",
    "shorter": "Make it tighter: fewer, shorter bullets; keep the strongest results.",
    "impact": "Rewrite each bullet as outcome + measure + how (XYZ), with strong action verbs.",
}

NEW_PROJECT_QUESTIONS = [
    {"id": "name", "question": "What's the project called?", "why": "Shown as the project title."},
    {"id": "what", "question": "What does it do, and who is it for?", "why": "The first line of the project."},
    {"id": "built", "question": "What did you build yourself, and with which tools or languages?",
     "why": "Only tools you name here are listed."},
    {"id": "result", "question": "Any result or scale you can share (users, speed, money, stars, a launch)?",
     "why": "Numbers are used only if you give them. Leave blank if there aren't any."},
    {"id": "link", "question": "Link (GitHub, live site), if public?", "why": "Optional."},
]

SYSTEM = (
    "You edit ONE section of a candidate's resume, exactly as they ask. "
    "You may ONLY use facts from: the structured resume (refs like E1.2, P1, SUMMARY, SKILLS), the raw resume "
    "text [RAW], and the candidate's own answers [A1], [A2]…. Every line you write must cite the refs it uses.\n\n"
    "Rules (enforced in code — lines that break them are thrown away):\n"
    "  • Never invent employers, titles, dates, tools, features, results or numbers.\n"
    "  • Every number must appear in the evidence exactly. No estimates, no rounding up.\n"
    "  • Never mention a term from the DO NOT CLAIM list.\n"
    "  • Use the target job's wording only for terms listed as backed by the evidence.\n"
    "  • ATS: plain text, no first person, no emojis, no tables, each bullet at most ~30 words.\n"
    "  • If the request can't be met truthfully (e.g. they want 3–4 bullets or numbers but the evidence only "
    "supports one line, or has no figures), DO NOT pad or guess. Return up to 4 short, specific questions the "
    "candidate can answer in one line each instead (e.g. \"About how many businesses used Surfyn?\").\n"
    "  • If you can write part of it truthfully, write that part AND add questions for the rest.\n\n"
    f"{XYZ_BULLET_RULES}\n"
    "refs is ALWAYS a JSON array of strings, e.g. [\"E2.1\", \"A1\"]. Cite the line(s) of the item you are rewriting, "
    "[RAW] for facts from the raw text, or [A1]… for the candidate's answers.\n"
    "Return ONLY one JSON object:\n"
    '  experience / project: {"bullets": [{"text": "...", "refs": ["E1.1"]}], '
    '"technologies": "comma list (projects only) or null", "questions": [{"question": "...", "why": "..."}], '
    '"note": "one short line on what changed"}\n'
    '  summary / headline:   {"text": "...", "refs": ["SUMMARY", "E1.2"], "questions": [...], "note": "..."}\n'
    '  only questions:       {"questions": [{"question": "...", "why": "..."}]}'
)


# ── inputs ───────────────────────────────────────────────────────────────────

@dataclass
class JobContext:
    role: str = ""
    company: str = ""
    backed: list[str] = field(default_factory=list)   # terms the resume backs up
    forbid: list[str] = field(default_factory=list)   # terms with no evidence: never claim


@dataclass
class EditRequest:
    section: str
    index: int | None = None
    target_field: str | None = None       # header: only "headline" is AI-editable
    instruction: str = ""
    presets: list[str] = field(default_factory=list)
    min_lines: int = 2
    max_lines: int = 4
    answers: list[dict] = field(default_factory=list)  # [{id?, question, answer}]
    job: JobContext | None = None


def _s(v: Any) -> str:
    return "" if v is None else str(v).strip()


def build_source(rd: dict, raw_text: str = "", parse_id: int | None = None, confidence: float | None = None) -> SourceResume:
    """SourceResume straight from structured_json (indexes map 1:1 to refs: experience i → E{i+1})."""
    exps = [SrcExperience(ref=f"E{i + 1}", role=_s(e.get("role")), company=_s(e.get("company")),
                          location=_s(e.get("location")), start_date=_s(e.get("start_date")),
                          end_date=_s(e.get("end_date")), bullets=split_bullets(e.get("description")))
            for i, e in enumerate(items(rd, "experience"))]
    projs = [SrcProject(ref=f"P{i + 1}", name=_s(p.get("name")), technologies=_s(p.get("technologies")),
                        bullets=split_bullets(p.get("description")))
             for i, p in enumerate(items(rd, "project"))]
    certs = [" — ".join(x for x in (_s(c.get("name")), _s(c.get("issuer"))) if x) for c in items(rd, "certification")]
    edu = [", ".join(x for x in (_s(e.get("degree")), _s(e.get("field_of_study")), _s(e.get("institution"))) if x)
           for e in items(rd, "education")]
    return SourceResume(
        resume_id=parse_id, parse_confidence=confidence, name=_s(rd.get("full_name")),
        contact=[x for x in (_s(rd.get("email")), _s(rd.get("phone")), _s(rd.get("location")),
                             _s(rd.get("linkedin")), _s(rd.get("github"))) if x],
        headline=_s(rd.get("headline")), summary=_s(rd.get("summary")), skills=skills_of(rd),
        experiences=exps, projects=projs, certifications=[c for c in certs if c], education=[e for e in edu if e],
        raw_text=(raw_text or "")[:12000],
    )


def answers_text(answers: list[dict]) -> str:
    return "\n".join(f"{_s(a.get('question'))}\n{_s(a.get('answer'))}" for a in answers if _s(a.get("answer")))


def _on(text: str, term: str) -> bool:
    return bool(text) and (has_term(text, term) or find_alias(text, term) is not None)


_REF_RE = re.compile(r"\b(E\d+(?:\.\d+)?|P\d+(?:\.\d+)?|A\d+|K\d+|RAW|SUMMARY|SKILLS|HEADLINE|NEW)\b", re.IGNORECASE)
_STOP = frozenset("""a an and the of for to in on with by at from into via using use used as is are was were be been
that this these those it its their our your my we they them he she which who what when where how all any each more most
other some such than then very also just only over under across within while new built build""".split())


def _refs(v: Any) -> list[str]:
    """Refs however the model wrote them: ["E2.1"], "E2.1, E2", [{"ref": "E2.1"}], "[E2.1]"."""
    if isinstance(v, dict):
        v = v.get("ref") or v.get("refs") or ""
    if isinstance(v, list):
        v = " ".join(str(x.get("ref", "") if isinstance(x, dict) else x) for x in v)
    return [m.upper() for m in _REF_RE.findall(str(v or ""))]


def _content_words(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9+#.]+", norm(text)) if len(w) > 3 and w not in _STOP]


def grounded_by_content(text: str, corpus: str, threshold: float = 0.6) -> bool:
    """A line with no usable refs is kept only if most of its content words are already in the evidence."""
    words = _content_words(text)
    if len(words) < 3:
        return False
    have = set(_content_words(corpus))
    return sum(1 for w in words if w in have or w.rstrip("s") in have) / len(words) >= threshold


def _questions(raw: Any, limit: int = MAX_QUESTIONS) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()
    for i, q in enumerate(raw if isinstance(raw, list) else []):
        text = _s(q.get("question") if isinstance(q, dict) else q)[:200]
        if not text or norm(text) in seen:
            continue
        seen.add(norm(text))
        out.append({"id": f"q{i + 1}", "question": text,
                    "why": _s(q.get("why"))[:160] if isinstance(q, dict) else ""})
        if len(out) >= limit:
            break
    return out


# ── editor ───────────────────────────────────────────────────────────────────

class ResumeSectionEditor:
    def __init__(self, llm):
        self.llm = llm
        self.calls = 0

    def _target(self, rd: dict, req: EditRequest) -> tuple[str, str, dict]:
        """(ref, human label, current values) of the block being edited."""
        if req.section == "summary":
            return "SUMMARY", "Summary", {"text": _s(rd.get("summary"))}
        if req.section == "header":
            return "HEADLINE", "Headline", {"text": _s(rd.get("headline"))}
        if req.index is None:  # new project
            return "NEW", "New project", {"bullets": [], "technologies": ""}
        cur = get_item(rd, req.section, req.index)
        if req.section == "experience":
            label = " at ".join(x for x in (_s(cur.get("role")), _s(cur.get("company"))) if x) or f"Role {req.index + 1}"
            return f"E{req.index + 1}", label, {"bullets": split_bullets(cur.get("description"))}
        return (f"P{req.index + 1}", f"Project {_s(cur.get('name'))}".strip(),
                {"bullets": split_bullets(cur.get("description")), "technologies": _s(cur.get("technologies"))})

    def build_prompt(self, src: SourceResume, req: EditRequest, ref: str, label: str, current: dict) -> str:
        kind = "headline" if req.section == "header" else req.section
        lines = ["=== WHAT TO EDIT ===", f"Section: {kind} [{ref}] — {label}"]
        if "bullets" in current:
            lines.append("Current lines:" if current["bullets"] else "Current lines: (none)")
            lines += [f"  [{ref}.{i}] {b}" for i, b in enumerate(current["bullets"], 1)]
            if current.get("technologies") is not None:
                lines.append(f"Technologies: {current.get('technologies') or '(none)'}")
        else:
            lines.append(f"Current text: {current.get('text') or '(empty)'}")
        lines += ["", "=== WHAT THE CANDIDATE WANTS ==="]
        for p in req.presets:
            if p in PRESETS:
                lines.append("• " + PRESETS[p].format(min=req.min_lines, max=req.max_lines))
        if req.instruction:
            lines.append(f"• In their words: {req.instruction[:600]}")
        if not req.presets and not req.instruction:
            lines.append("• Improve it for ATS and impact without changing the facts.")
        if kind == "headline":
            lines.append(f"• Headline: one line, at most {HEADLINE_MAX} characters, role + 2–4 skills the resume backs.")
        if kind == "summary":
            lines.append(f"• Summary: 2–4 sentences, at most {SUMMARY_MAX} characters, no first person.")
        job = req.job
        lines += ["", "=== TARGET JOB ==="]
        if job and (job.role or job.backed or job.forbid):
            lines.append(" at ".join(x for x in (job.role, job.company) if x) or "(saved job)")
            lines.append("Backed by the evidence (use their wording): " + (", ".join(job.backed) or "(none)"))
            lines.append("DO NOT CLAIM (no evidence): " + (", ".join(job.forbid) or "(none)"))
        else:
            lines.append("(none chosen)")
        lines += ["", "=== CANDIDATE RESUME (with refs) ===", src.for_prompt()]
        if src.raw_text:
            lines += ["", "=== RAW RESUME TEXT [RAW] ===", src.raw_text[:6000]]
        ans = [a for a in req.answers if _s(a.get("answer"))]
        if ans:
            lines += ["", "=== CANDIDATE'S ANSWERS ==="]
            lines += [f"[A{i}] Q: {_s(a.get('question'))}\n     A: {_s(a.get('answer'))[:600]}" for i, a in enumerate(ans, 1)]
        return "\n".join(lines)

    def _llm(self, user: str) -> dict | None:
        self.calls += 1
        from app.services.usage.quota import UsageLimitExceeded
        try:
            return parse_json_obj(self.llm.generate(SYSTEM, user) or "")
        except UsageLimitExceeded:
            raise
        except Exception as exc:  # provider errors must never 500 the editor
            logger.warning("resume_editor_llm_failed", error=str(exc)[:200])
            return None

    # ── main ────────────────────────────────────────────────────────────
    def run(self, rd: dict, raw_text: str, req: EditRequest) -> dict:
        if req.section not in AI_SECTIONS or (req.section == "header" and (req.target_field or "headline") != "headline"):
            return {"status": "unsupported",
                    "message": "Names, contact details, dates, degrees and certificates are facts. Edit them by hand."}
        if req.section in ("experience",) and req.index is None:
            return {"status": "unsupported", "message": "Add the role by hand first, then improve it with AI."}

        src = build_source(rd, raw_text)
        ref, label, current = self._target(rd, req)
        answered = [a for a in req.answers if _s(a.get("answer"))]
        a_text = answers_text(answered)
        corpus = src.corpus() + "\n" + a_text
        valid = src.valid_refs() | {"RAW", "NEW"} | {f"A{i}" for i in range(1, len(answered) + 1)}
        forbid = [t for t in (req.job.forbid if req.job else []) if not _on(corpus, t)]

        # Pre-checks that don't need the model.
        if ref == "NEW" and not answered:
            return {"status": "questions", "message": "Tell us about the project. We only write what you say here.",
                    "questions": NEW_PROJECT_QUESTIONS}
        if "numbers" in req.presets and not req.answers:
            item_text = " ".join(current.get("bullets") or [current.get("text") or ""])
            if not numbers_in(item_text):
                return {"status": "questions",
                        "message": f"{label} has no numbers on your resume. Give us any you have and we'll use only those.",
                        "questions": [
                            {"id": "numbers", "question": f"Any figures for {label}? (users, %, time saved, money, requests/day, team size)",
                             "why": "Leave blank if there aren't any. We never estimate."},
                            {"id": "more", "question": "Anything else you did here that isn't on the resume yet?",
                             "why": "Optional. Helps when you want more lines."},
                        ]}

        draft = self._llm(self.build_prompt(src, req, ref, label, current))
        if not draft:
            return {"status": "error", "message": "AI editing is unavailable right now. Try again in a minute, or edit by hand."}

        warnings: list[dict] = []
        asked = _questions(draft.get("questions"))

        def label_of(r: str) -> str:
            if r == "RAW":
                return "Your resume text"
            if r.startswith("A") and r[1:].isdigit():
                return f"Your answer {r[1:]}"
            return src.label(r)

        def check(text: str, refs: Any, where: str, limit: int) -> dict | None:
            t = re.sub(r"^\s*(?:[•\-*▪●]|\d+[.)])\s*", "", _s(text))
            if not t:
                return None
            cited = [r for r in _refs(refs) if r in valid]
            if not cited:
                # The model often forgets refs. Keep the line only if its content is
                # already in the evidence; the number and skill checks below still apply.
                if grounded_by_content(t, corpus):
                    cited = [ref if ref in valid else "RAW"]
                else:
                    warnings.append({"kind": "uncited",
                                     "detail": f"Left out a {where} that isn't backed by your resume or answers: “{t[:90]}”"})
                    return None
            bad = unsupported_numbers(t, corpus)
            if bad:
                warnings.append({"kind": "invented_number",
                                 "detail": f"Left out a {where} with numbers you haven't given us ({', '.join(bad)}): “{t[:90]}”"})
                return None
            claimed = [f for f in forbid if _on(t, f)]
            if claimed:
                warnings.append({"kind": "unsupported_skill",
                                 "detail": f"Left out a {where} claiming {', '.join(claimed)}, which your resume doesn't show"})
                return None
            if len(t) > limit:
                warnings.append({"kind": "too_long", "detail": f"Dropped a {where} over {limit} characters"})
                return None
            return {"text": t, "refs": [{"ref": r, "label": label_of(r)} for r in dict.fromkeys(cited)]}

        result: dict[str, Any] = {"status": "proposal", "section": req.section, "index": req.index,
                                  "label": label, "before": current, "note": _s(draft.get("note"))[:200]}

        if "bullets" in current:
            kept: list[dict] = []
            seen: set[str] = set()
            for b in draft.get("bullets") if isinstance(draft.get("bullets"), list) else []:
                text, refs = (b.get("text"), b.get("refs")) if isinstance(b, dict) else (b, [])
                c = check(text, refs, "line", MAX_LINE_CHARS)
                if c and norm(c["text"]) not in seen:
                    seen.add(norm(c["text"]))
                    kept.append(c)
            cap = req.max_lines if "densify" in req.presets else 6
            kept = kept[:max(1, cap)]
            tech = current.get("technologies")
            if req.section == "project":
                proposed = [t.strip() for t in _s(draft.get("technologies")).split(",") if t.strip()]
                ok_tech = []
                for t in proposed:
                    if _on(corpus, t):
                        ok_tech.append(t)
                    else:
                        warnings.append({"kind": "unsupported_skill", "detail": f"Left out {t}: not mentioned on your resume or in your answers"})
                tech = ", ".join(dict.fromkeys(ok_tech)) or current.get("technologies") or ""
            if not kept:
                logger.info("resume_editor_all_dropped", section=req.section,
                            kinds=sorted({w["kind"] for w in warnings}), answered=len(answered))
                already_asked = {norm(_s(a.get("question"))) for a in req.answers}
                fresh = [q for q in asked if norm(q["question"]) not in already_asked]
                fallback = {"id": "more", "question": f"What did you do on {label}? (features, tools, who used it, results)",
                            "why": "We only write what's on your resume or in your answers."}
                if not fresh and norm(fallback["question"]) not in already_asked:
                    fresh = [fallback]
                if fresh:
                    return {"status": "questions",
                            "message": "We couldn't back up a rewrite with your resume yet. Answer this and we'll try again.",
                            "questions": fresh, "warnings": warnings}
                # Already answered and still nothing passes: say why instead of asking again.
                return {"status": "error",
                        "message": "Nothing we wrote could be backed by your resume and answers, so we didn't change it. "
                                   "Try fewer lines, or edit it by hand below.",
                        "warnings": warnings}
            result["after"] = {"bullets": kept, **({"technologies": tech} if req.section == "project" else {})}
            result["fields"] = {"description": "\n".join(f"• {b['text']}" for b in kept),
                                **({"technologies": tech or None} if req.section == "project" else {})}
            if ref == "NEW":
                name = next((_s(a.get("answer")) for a in answered if a.get("id") == "name"), "")
                if not name:
                    return {"status": "questions", "message": "What's the project called?",
                            "questions": [NEW_PROJECT_QUESTIONS[0]]}
                result["fields"]["name"] = name[:120]
                result["label"] = f"New project {name[:60]}"
            want = req.min_lines if "densify" in req.presets else 1
            if len(kept) < want:
                warnings.append({"kind": "short", "detail": f"Only {len(kept)} line{'s' if len(kept) != 1 else ''} could be backed by your resume. Answer the questions to add more."})
                if not asked:
                    asked = [{"id": "more", "question": f"What else did you do on {label}? (features, tools, users, results)",
                              "why": "Each answer can become a line."}]
            kept_text = "\n".join(b["text"] for b in kept) + ("\n" + tech if tech else "")
        else:
            limit = HEADLINE_MAX if req.section == "header" else SUMMARY_MAX
            c = check(draft.get("text"), draft.get("refs"), "headline" if req.section == "header" else "summary", limit)
            if not c:
                already_asked = {norm(_s(a.get("question"))) for a in req.answers}
                fresh = [q for q in asked if norm(q["question"]) not in already_asked]
                return {"status": "questions" if fresh else "error",
                        "message": "We couldn't write this truthfully from your resume." + (" Answer these and we'll try again." if fresh else " Try a different instruction, or edit it by hand."),
                        "questions": fresh, "warnings": warnings}
            result["after"] = {"text": c["text"], "refs": c["refs"]}
            result["fields"] = {"headline" if req.section == "header" else "summary": c["text"]}
            kept_text = c["text"]

        result["jd_terms_used"] = [t for t in (req.job.backed if req.job else []) if _on(kept_text, t)]
        result["follow_up_questions"] = asked
        result["warnings"] = warnings
        result["flags"] = _hallucination_flags(kept_text, corpus)
        result["editor_version"] = EDITOR_VERSION
        return result


def _hallucination_flags(text: str, corpus: str) -> list[dict]:
    try:
        from app.services.linkedin_profile.rewriter import _hallucination_flags as flags
        return flags(text, corpus)
    except Exception as exc:  # the checker must never break an edit
        logger.warning("resume_editor_hallucination_check_failed", error=str(exc)[:200])
        return []
