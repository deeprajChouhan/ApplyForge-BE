"""
Normalised view of one LinkedIn profile + URL / date helpers.

Input comes from two places and is untrusted text either way:
  • the consumer extension scraping the user's own /in/<slug>/ page
  • a LinkedIn "Save to PDF" export run through the resume parser
Everything is coerced to plain strings, trimmed and capped here so the scorer,
the consistency check and the rewriter never see raw payloads.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any

# LinkedIn's own field limits (what the edit boxes accept).
HEADLINE_MAX = 220
ABOUT_MAX = 2600
EXPERIENCE_DESC_MAX = 2000

_SLUG_RE = re.compile(r"linkedin\.com/in/([^/?#\s]+)", re.IGNORECASE)


def slug_from_url(url: str | None) -> str | None:
    """'https://uk.linkedin.com/in/Priya-Shah-123/?x=1' -> 'priya-shah-123'. Bare slugs pass through."""
    if not url:
        return None
    s = str(url).strip()
    m = _SLUG_RE.search(s)
    if m:
        slug = m.group(1)
    elif re.fullmatch(r"[A-Za-z0-9\-_%]{3,100}", s):
        slug = s
    else:
        return None
    from urllib.parse import unquote
    slug = unquote(slug).strip().strip("/").lower()
    return slug or None


def canonical_url(slug: str | None) -> str | None:
    return f"https://www.linkedin.com/in/{slug}" if slug else None


def _s(v: Any, cap: int = 4000) -> str:
    if v is None:
        return ""
    return " ".join(str(v).split())[:cap] if cap <= 300 else str(v).strip()[:cap]


def _b(v: Any) -> bool | None:
    if v is None:
        return None
    return bool(v)


@dataclass
class LIExperience:
    title: str = ""
    company: str = ""
    start_date: str = ""          # "YYYY-MM" | "YYYY" | ""
    end_date: str = ""            # "" = present
    location: str = ""
    description: str = ""


@dataclass
class LIEducation:
    school: str = ""
    degree: str = ""
    field: str = ""
    start_date: str = ""
    end_date: str = ""


@dataclass
class LICertification:
    name: str = ""
    issuer: str = ""


@dataclass
class LinkedInProfile:
    linkedin_url: str | None = None
    full_name: str = ""
    headline: str = ""
    location: str = ""
    about: str = ""
    experiences: list[LIExperience] = field(default_factory=list)
    education: list[LIEducation] = field(default_factory=list)
    certifications: list[LICertification] = field(default_factory=list)
    skills: list[str] = field(default_factory=list)
    # Presence signals. None = unknown (e.g. a PDF export can't show a banner).
    has_photo: bool | None = None
    has_banner: bool | None = None
    has_custom_url: bool | None = None
    open_to_work: bool | None = None

    # ── text views ─────────────────────────────────────────────────────
    def text(self) -> str:
        """Everything a recruiter's keyword search sees on the profile."""
        parts = [self.headline, self.about, ", ".join(self.skills)]
        for e in self.experiences:
            parts += [e.title, e.company, e.description]
        for c in self.certifications:
            parts += [c.name]
        return "\n".join(p for p in parts if p)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_payload(cls, data: dict | None) -> "LinkedInProfile":
        d = data if isinstance(data, dict) else {}
        exps = []
        for e in (d.get("experiences") or [])[:40]:
            if not isinstance(e, dict):
                continue
            item = LIExperience(
                title=_s(e.get("title") or e.get("role"), 200),
                company=_s(e.get("company"), 200),
                start_date=norm_date(e.get("start_date")),
                end_date=norm_date(e.get("end_date")),
                location=_s(e.get("location"), 200),
                description=_s(e.get("description"), 4000),
            )
            if item.title or item.company:
                exps.append(item)
        edu = []
        for e in (d.get("education") or [])[:15]:
            if not isinstance(e, dict):
                continue
            item = LIEducation(
                school=_s(e.get("school") or e.get("institution"), 200),
                degree=_s(e.get("degree"), 200),
                field=_s(e.get("field") or e.get("field_of_study"), 200),
                start_date=norm_date(e.get("start_date")),
                end_date=norm_date(e.get("end_date")),
            )
            if item.school or item.degree:
                edu.append(item)
        certs = []
        for c in (d.get("certifications") or [])[:30]:
            if isinstance(c, str):
                c = {"name": c}
            if isinstance(c, dict) and c.get("name"):
                certs.append(LICertification(name=_s(c.get("name"), 200), issuer=_s(c.get("issuer"), 200)))
        skills: list[str] = []
        seen: set[str] = set()
        for s in (d.get("skills") or [])[:100]:
            name = s if isinstance(s, str) else (s.get("name") if isinstance(s, dict) else None)
            name = _s(name, 80)
            if name and name.lower() not in seen:
                seen.add(name.lower())
                skills.append(name)
        slug = slug_from_url(d.get("linkedin_url"))
        return cls(
            linkedin_url=canonical_url(slug),
            full_name=_s(d.get("full_name"), 200),
            headline=_s(d.get("headline"), 400),
            location=_s(d.get("location"), 200),
            about=_s(d.get("about") or d.get("summary"), 6000),
            experiences=exps,
            education=edu,
            certifications=certs,
            skills=skills,
            has_photo=_b(d.get("has_photo")),
            has_banner=_b(d.get("has_banner")),
            has_custom_url=_b(d.get("has_custom_url")) if d.get("has_custom_url") is not None
            else (_looks_custom(slug) if slug else None),
            open_to_work=_b(d.get("open_to_work")),
        )


def _looks_custom(slug: str) -> bool:
    """LinkedIn's generated slugs end in a hex/number suffix ('priya-shah-3a9b12345')."""
    return not re.search(r"-[0-9a-f]{6,}$|-\d{3,}$", slug)


# ── dates ──────────────────────────────────────────────────────────────────

_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def norm_date(v: Any) -> str:
    """Coerce many date spellings to 'YYYY-MM' / 'YYYY'; '' for present/unknown."""
    if v is None:
        return ""
    if hasattr(v, "year") and hasattr(v, "month"):
        return f"{v.year:04d}-{v.month:02d}"
    s = str(v).strip().lower()
    if not s or re.search(r"present|current|now|today", s):
        return ""
    m = re.match(r"^(\d{4})-(\d{1,2})", s)
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}"
    m = re.match(r"^(\d{1,2})[/.](\d{4})$", s)
    if m:
        return f"{m.group(2)}-{int(m.group(1)):02d}"
    m = re.search(r"([a-z]{3})[a-z]*\.?\s+(\d{4})", s)
    if m and m.group(1) in _MONTHS:
        return f"{m.group(2)}-{_MONTHS[m.group(1)]:02d}"
    m = re.search(r"(\d{4})", s)
    return m.group(1) if m else ""


def months_apart(a: str, b: str) -> int | None:
    """Absolute month distance between two norm_date values. None if either is unknown.
    When one side has only a year, only years are compared (x12)."""
    if not a or not b:
        return None
    ya, yb = int(a[:4]), int(b[:4])
    if len(a) == 4 or len(b) == 4:
        return abs(ya - yb) * 12
    return abs((ya * 12 + int(a[5:7])) - (yb * 12 + int(b[5:7])))


def pretty_date(v: str) -> str:
    if not v:
        return "Present"
    if len(v) == 4:
        return v
    names = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    return f"{names[int(v[5:7]) - 1]} {v[:4]}"
