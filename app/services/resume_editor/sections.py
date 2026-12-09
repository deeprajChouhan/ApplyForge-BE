"""
Pure helpers to read and change one section of a parsed resume
(``ParsedResumeData.structured_json``). No DB, no LLM.

Sections and the structured_json keys they map to:
  header         full_name, headline, email, phone, location, linkedin, github
  summary        summary
  skills         skills (list of strings)
  experience     work_experience[i]   (falls back to "experience" if that key is used)
  project        projects[i]
  education      education[i]
  certification  certifications[i]
"""
from __future__ import annotations

import copy
from typing import Any

SECTIONS = ("header", "summary", "skills", "experience", "project", "education", "certification")
LIST_SECTIONS = ("experience", "project", "education", "certification")
# Sections the AI may rewrite. Names, contact details, employers, titles, dates,
# degrees and certificates are facts: the user edits those by hand only.
AI_SECTIONS = ("header", "summary", "experience", "project")

FIELDS: dict[str, tuple[str, ...]] = {
    "header": ("full_name", "headline", "email", "phone", "location",
               "linkedin", "linkedin_label", "github", "github_label"),
    "summary": ("summary",),
    "experience": ("role", "company", "location", "start_date", "end_date", "description"),
    "project": ("name", "technologies", "description"),
    "education": ("institution", "degree", "field_of_study", "start_date", "end_date"),
    "certification": ("name", "issuer", "issue_date"),
}
LONG_FIELDS = {"description": 4000, "summary": 2000}
SHORT_MAX = 300
MAX_SKILLS = 80
MAX_ITEMS = 40


class EditError(ValueError):
    """The edit can't be applied (unknown section, bad index, empty required field)."""


import re as _re

URL_FIELDS = ("linkedin", "github")
_SCHEME = _re.compile(r"^[a-z][a-z0-9+.\-]*:", _re.IGNORECASE)
_HREF = _re.compile(r"^https?://[^\s<>\"'`]+\.[^\s<>\"'`]+$", _re.IGNORECASE)


def normalize_url(value: str | None) -> str | None:
    """'linkedin.com/in/x' -> 'https://linkedin.com/in/x'. Only http(s) links are allowed."""
    if not value:
        return None
    v = value.strip()
    if _SCHEME.match(v) and not v.lower().startswith(("http://", "https://")):
        raise EditError("Links must start with https:// (for example https://linkedin.com/in/your-name)")
    if not v.lower().startswith(("http://", "https://")) and "." in v and " " not in v:
        v = "https://" + v.lstrip("/")
    return v


def safe_href(value: str | None) -> str | None:
    """The value as a clickable link, or None if it isn't a safe http(s) URL."""
    v = (value or "").strip()
    return v if _HREF.match(v) else None


def list_key(rd: dict, section: str) -> str:
    if section == "experience":
        if isinstance(rd.get("work_experience"), list) or not isinstance(rd.get("experience"), list):
            return "work_experience"
        return "experience"
    return {"project": "projects", "education": "education", "certification": "certifications"}[section]


def items(rd: dict, section: str) -> list[dict]:
    v = rd.get(list_key(rd, section))
    return [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []


def skills_of(rd: dict) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for s in rd.get("skills") or []:
        name = s if isinstance(s, str) else (s.get("name") if isinstance(s, dict) else None)
        name = " ".join(str(name or "").split())
        if name and name.lower() not in seen:
            seen.add(name.lower())
            out.append(name)
    return out


def _clean(field: str, value: Any) -> str | None:
    if value is None:
        return None
    s = str(value).replace("\r", "")
    s = s.strip() if field in LONG_FIELDS else " ".join(s.split())
    if not s:
        return None
    limit = LONG_FIELDS.get(field, SHORT_MAX)
    return s[:limit]


def clean_fields(section: str, fields: dict | None) -> dict:
    allowed = FIELDS.get(section, ())
    out = {k: _clean(k, v) for k, v in (fields or {}).items() if k in allowed}
    if section == "header":
        for k in URL_FIELDS:
            if k in out:
                out[k] = normalize_url(out[k])
    return out


def get_item(rd: dict, section: str, index: int | None) -> dict:
    """Current values of one editable block (only the fields the editor knows)."""
    if section in ("header", "summary"):
        return {k: rd.get(k) for k in FIELDS[section]}
    if section == "skills":
        return {"skills": skills_of(rd)}
    if section not in LIST_SECTIONS:
        raise EditError("Unknown section")
    lst = items(rd, section)
    if index is None or not (0 <= index < len(lst)):
        raise EditError("That item no longer exists. Refresh and try again.")
    return {k: lst[index].get(k) for k in FIELDS[section]}


def apply_edit(rd: dict, section: str, op: str, index: int | None,
               fields: dict | None = None, skills: list[str] | None = None) -> tuple[dict, dict | None, dict | None, int | None]:
    """Return (new_rd, before, after, index). Never mutates ``rd``."""
    if section not in SECTIONS:
        raise EditError("Unknown section")
    out = copy.deepcopy(rd) if isinstance(rd, dict) else {}

    if section == "skills":
        before = skills_of(out)
        after: list[str] = []
        seen: set[str] = set()
        for s in skills or []:
            name = " ".join(str(s or "").split())[:80]
            if name and name.lower() not in seen:
                seen.add(name.lower())
                after.append(name)
        out["skills"] = after[:MAX_SKILLS]
        return out, {"skills": before}, {"skills": out["skills"]}, None

    clean = clean_fields(section, fields)
    if section in ("header", "summary"):
        if op != "update":
            raise EditError("This section can only be updated")
        before = {k: out.get(k) for k in FIELDS[section]}
        for k, v in clean.items():
            out[k] = v
        return out, before, {k: out.get(k) for k in FIELDS[section]}, None

    key = list_key(out, section)
    lst = out.get(key) if isinstance(out.get(key), list) else []
    out[key] = lst
    required = {"experience": ("role", "company"), "project": ("name",), "education": ("institution",),
                "certification": ("name",)}[section]

    if op == "add":
        if len(lst) >= MAX_ITEMS:
            raise EditError("Too many items in this section")
        if not any(clean.get(r) for r in required):
            raise EditError(f"Add a {' or '.join(r.replace('_', ' ') for r in required)} first")
        item = {k: clean.get(k) for k in FIELDS[section]}
        lst.append(item)
        return out, None, item, len(lst) - 1

    if index is None or not (0 <= index < len(lst)) or not isinstance(lst[index], dict):
        raise EditError("That item no longer exists. Refresh and try again.")
    before = {k: lst[index].get(k) for k in FIELDS[section]}
    if op == "remove":
        lst.pop(index)
        return out, before, None, index
    if op != "update":
        raise EditError("Unknown operation")
    merged = dict(lst[index])
    merged.update(clean)
    if not any(merged.get(r) for r in required):
        raise EditError(f"{' / '.join(r.replace('_', ' ').capitalize() for r in required)} can't be empty")
    lst[index] = merged
    return out, before, {k: merged.get(k) for k in FIELDS[section]}, index
