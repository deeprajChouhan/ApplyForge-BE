"""
AI edits for ONE resume section — the AI always writes, the candidate confirms.

    section + resume (with refs) + raw text + the user's answers + target job terms
        ─► WRITE (LLM, JSON): the full rewrite; each line cites the evidence it uses
        ─► REVIEW (no LLM) — nothing is dropped for content, every line is labelled:
             • verified: cites the resume / answers, or its content is already in them
             • needs a check, with the reason shown to the candidate:
                 – a [placeholder] figure to fill in
                 – a number that isn't on the resume
                 – a job skill the resume doesn't show
                 – content that isn't on the resume yet
             • regex hallucination checker over the result (flags, shown in the UI)

The candidate keeps or removes each flagged line before saving; kept lines are
saved as their own confirmed facts (evidence for later tailoring). A new project
with no details yet is the one case that asks first.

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

EDITOR_VERSION = 2
PLACEHOLDER_RE = re.compile(r"\[[^\]\n]{1,30}\]")
MAX_LINE_CHARS = 260
MAX_QUESTIONS = 4
HEADLINE_MAX = 160
SUMMARY_MAX = 900

PRESETS: dict[str, str] = {
    "densify": "Expand it to {min}–{max} bullets, using every relevant detail in the evidence.",
    "numbers": "Add measurable results (users, %, time saved, money, scale, team size). Use figures from the evidence; "
               "where there are none, write a [placeholder] for the candidate to fill in.",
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
    "You rewrite ONE section of a candidate's resume, exactly as they ask, for the target job. "
    "ALWAYS write the full rewrite. The candidate reviews every line before anything is saved.\n\n"
    "Evidence: the structured resume (refs like E1.2, P1, SUMMARY, SKILLS), the raw resume text [RAW] and the "
    "candidate's answers [A1], [A2]…. Build on that evidence first and cite the refs each line uses.\n\n"
    "You may expand and rephrase, and you may add specifics that are typical for this kind of work so the "
    "section reads strongly — the candidate will confirm or remove each one. But:\n"
    "  • Never change employers, job titles, dates, degrees or certificates.\n"
    "  • Never invent a number. When a result needs a figure the evidence doesn't have, write a placeholder in "
    "square brackets for the candidate to fill in: [X%], [N users], [N hours/week], [£X]. Use at most one per line.\n"
    "  • Use the target job's wording where it honestly fits the work described.\n"
    "  • ATS: plain text, no first person, no emojis, each bullet at most ~30 words, starting with a strong verb.\n"
    "  • Write the number of bullets asked for. Do not return questions instead of a rewrite.\n"
    "  • refs is ALWAYS a JSON array of strings, e.g. [\"E2.1\", \"A1\"]; use [] for a line with no evidence.\n\n"
    f"{XYZ_BULLET_RULES}\n"
    "Return ONLY the JSON object shown under OUTPUT FORMAT in the request — no wrapper keys, no markdown."
)

BULLETS_FORMAT = ('{"bullets": [{"text": "...", "refs": ["E1.1"]}, {"text": "...", "refs": []}], '
                  '"technologies": "comma list (projects only) or null", "note": "one short line on what changed"}')
TEXT_FORMAT = '{"text": "...", "refs": ["SUMMARY"], "note": "one short line on what changed"}'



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
            lines.append("Job terms the resume doesn't show yet (use only where it honestly fits; the candidate confirms): "
                         + (", ".join(job.forbid) or "(none)"))
        else:
            lines.append("(none chosen)")
        lines += ["", "=== CANDIDATE RESUME (with refs) ===", src.for_prompt()]
        if src.raw_text:
            lines += ["", "=== RAW RESUME TEXT [RAW] ===", src.raw_text[:6000]]
        lines += ["", "=== OUTPUT FORMAT (return exactly this shape) ===",
                  BULLETS_FORMAT if "bullets" in current else TEXT_FORMAT]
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

        # A new project has nothing to build on yet: ask first (no LLM call).
        if ref == "NEW" and not answered:
            return {"status": "questions", "message": "Tell us about the project and AI will write it up.",
                    "questions": NEW_PROJECT_QUESTIONS}

        prompt = self.build_prompt(src, req, ref, label, current)
        draft = self._llm(prompt)
        if not draft:
            return {"status": "error", "message": "AI editing is unavailable right now. Try again in a minute, or edit by hand."}
        want_bullets = "bullets" in current
        if not (extract_bullets(draft) if want_bullets else extract_text(draft)[0]):
            # Wrong shape (e.g. wrapped in {"project": {...}}): ask once more, strictly.
            logger.info("resume_editor_bad_shape", section=req.section, keys=sorted(draft.keys())[:10])
            retry = self._llm(prompt + "\n\nYour last reply was not in the required shape. Reply with ONLY: "
                              + (BULLETS_FORMAT if want_bullets else TEXT_FORMAT))
            if retry:
                draft = retry

        def label_of(r: str) -> str:
            if r == "RAW":
                return "Your resume text"
            if r.startswith("A") and r[1:].isdigit():
                return f"Your answer {r[1:]}"
            return src.label(r)

        job_terms = [t for t in (req.job.forbid if req.job else []) if not _on(corpus, t)]

        def review(text: Any, refs: Any, limit: int) -> dict | None:
            """Keep every line; attach what the candidate must confirm. Nothing is dropped for content."""
            t = re.sub(r"^\s*(?:[•\-*▪●]\s*)+", "", _s(text))
            t = re.sub(r"^\s*\d+[.)]\s+", "", t).strip()
            if not t:
                return None
            if len(t) > limit:
                t = _cut(t, limit)
            cited = [r for r in _refs(refs) if r in valid]
            checks: list[dict] = []
            placeholders = PLACEHOLDER_RE.findall(t)
            if placeholders:
                checks.append({"kind": "placeholder", "detail": f"Fill in {', '.join(placeholders)} with your real figure, or remove it."})
            bad = unsupported_numbers(PLACEHOLDER_RE.sub("", t), corpus)
            if bad:
                checks.append({"kind": "number", "detail": f"{', '.join(bad)} isn't on your resume. Is it right?"})
            claimed = [f for f in job_terms if _on(t, f)]
            if claimed:
                checks.append({"kind": "skill", "detail": f"Your resume doesn't show {', '.join(claimed)}. Have you done this?"})
            backed = bool(cited) or grounded_by_content(t, corpus)
            if not backed and not checks:
                checks.append({"kind": "new", "detail": "This isn't on your resume yet. Is it true?"})
            return {"text": t, "refs": [{"ref": r, "label": label_of(r)} for r in dict.fromkeys(cited)],
                    "verified": not checks, "checks": checks}

        result: dict[str, Any] = {"status": "proposal", "section": req.section, "index": req.index,
                                  "label": label, "before": current, "note": _s(_find(draft, ("note", "notes", "summary_of_changes")))[:200]}
        unverified_tech: list[str] = []

        if "bullets" in current:
            lines: list[dict] = []
            seen: set[str] = set()
            for b in extract_bullets(draft):
                text, refs = (_line_text(b), b.get("refs") or b.get("ref") or b.get("sources")) if isinstance(b, dict) else (b, [])
                line = review(text, refs, MAX_LINE_CHARS)
                if line and norm(line["text"]) not in seen:
                    seen.add(norm(line["text"]))
                    lines.append(line)
            cap = req.max_lines if "densify" in req.presets else 6
            lines = lines[:max(1, cap)]
            if not lines:
                return {"status": "error", "message": "AI didn't return a rewrite. Try again, or edit by hand."}
            tech = current.get("technologies")
            if req.section == "project":
                tv = _find(draft, ("technologies", "tech", "stack", "tools"))
                tv = ", ".join(map(str, tv)) if isinstance(tv, list) else _s(tv)
                proposed = [t.strip() for t in tv.split(",") if t.strip() and t.strip().lower() not in ("null", "none")]
                if proposed:
                    unverified_tech = [t for t in proposed if not _on(corpus, t)]
                    tech = ", ".join(dict.fromkeys(proposed))
            result["after"] = {"bullets": lines, **({"technologies": tech or ""} if req.section == "project" else {})}
            result["fields"] = {"description": "\n".join(f"• {b['text']}" for b in lines),
                                **({"technologies": tech or None} if req.section == "project" else {})}
            if ref == "NEW":
                name = next((_s(a.get("answer")) for a in answered if a.get("id") == "name"), "")
                if not name:
                    return {"status": "questions", "message": "What's the project called?",
                            "questions": [NEW_PROJECT_QUESTIONS[0]]}
                result["fields"]["name"] = name[:120]
                result["label"] = f"New project {name[:60]}"
            kept_text = "\n".join(b["text"] for b in lines) + ("\n" + tech if tech else "")
            to_review = sum(1 for b in lines if not b["verified"])
        else:
            limit = HEADLINE_MAX if req.section == "header" else SUMMARY_MAX
            text, refs = extract_text(draft)
            line = review(text, refs, limit)
            if not line:
                return {"status": "error", "message": "AI didn't return a rewrite. Try again, or edit by hand."}
            result["after"] = {"text": line["text"], "refs": line["refs"], "verified": line["verified"], "checks": line["checks"]}
            result["fields"] = {"headline" if req.section == "header" else "summary": line["text"]}
            kept_text = line["text"]
            to_review = 0 if line["verified"] else 1

        result["unverified_technologies"] = unverified_tech
        result["to_review"] = to_review + len(unverified_tech)
        result["jd_terms_used"] = [t for t in (req.job.backed + req.job.forbid if req.job else []) if _on(kept_text, t)]
        result["follow_up_questions"] = []
        result["warnings"] = []
        result["flags"] = _hallucination_flags(kept_text, corpus)
        result["editor_version"] = EDITOR_VERSION
        return result


_LIST_KEYS = ("bullets", "lines", "bullet_points", "points", "items", "description", "rewrite", "rewritten")
_TEXT_KEYS = ("text", "headline", "summary", "rewrite", "rewritten", "content", "value")
_WRAPPERS = ("experience", "project", "summary", "headline", "result", "output", "rewrite", "rewritten",
             "data", "section", "response")


def _find(d: Any, keys: tuple[str, ...], depth: int = 0) -> Any:
    """First value under any of `keys`, looking one or two levels into wrapper objects."""
    if not isinstance(d, dict) or depth > 2:
        return None
    for k in keys:
        if d.get(k) not in (None, "", []) and not isinstance(d.get(k), dict):
            return d[k]
    for w in _WRAPPERS:
        if isinstance(d.get(w), dict):
            v = _find(d[w], keys, depth + 1)
            if v not in (None, "", []):
                return v
    return None


def _line_text(b: dict) -> str:
    return _s(b.get("text") or b.get("bullet") or b.get("line") or b.get("content") or "")


def extract_bullets(draft: dict) -> list:
    """Bullets however the model shaped them: a list of objects or strings, or one multi-line string."""
    v = _find(draft, _LIST_KEYS)
    if isinstance(v, str):
        return split_bullets(v)
    if isinstance(v, list):
        return [x for x in v if (isinstance(x, dict) and _line_text(x)) or (isinstance(x, str) and x.strip())]
    return []


def extract_text(draft: dict) -> tuple[str, Any]:
    v = _find(draft, _TEXT_KEYS)
    if isinstance(v, dict):
        return _line_text(v), v.get("refs")
    if isinstance(v, list):
        v = " ".join(_line_text(x) if isinstance(x, dict) else str(x) for x in v)
    return _s(v), _find(draft, ("refs", "sources"))


def _cut(text: str, limit: int) -> str:
    head = text[:limit]
    i = max(head.rfind(". "), head.rfind("; "), head.rfind(", "))
    return (head[:i + 1] if i > limit * 0.6 else head).rstrip(" ,;")


def _hallucination_flags(text: str, corpus: str) -> list[dict]:
    try:
        from app.services.linkedin_profile.rewriter import _hallucination_flags as flags
        return flags(text, corpus)
    except Exception as exc:  # the checker must never break an edit
        logger.warning("resume_editor_hallucination_check_failed", error=str(exc)[:200])
        return []
