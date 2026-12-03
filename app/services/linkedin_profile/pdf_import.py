"""
Fallback for users without the extension: LinkedIn's "More → Save to PDF"
export, run through the existing resume parser, mapped onto the same profile
shape the extension sends.

The PDF is parsed in memory and NOT stored as a resume — it must never show up
in the user's resume list or the RAG index. Presence signals (photo, banner,
Open to Work) aren't in the export, so they stay unknown and score neutrally.
"""
from __future__ import annotations

import re

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.services.linkedin_profile.profile import slug_from_url

MAX_PDF_BYTES = 5 * 1024 * 1024
_URL_RE = re.compile(r"(?:www\.)?linkedin\.com/in/[A-Za-z0-9\-_%]+", re.IGNORECASE)


def _url_in_text(raw: str) -> str | None:
    """The export prints the profile URL near the top; long slugs wrap after a '-'."""
    lines = raw.splitlines()
    for i, line in enumerate(lines):
        m = _URL_RE.search(line)
        if not m:
            continue
        url = m.group(0)
        if line.rstrip().endswith("-") and i + 1 < len(lines):
            nxt = re.match(r"[A-Za-z0-9\-_%]+", lines[i + 1].strip())
            if nxt:
                url += nxt.group(0)
        return url
    return None


def parse_linkedin_pdf(db: Session, user_id: int, content: bytes, filename: str) -> tuple[dict, float]:
    """Returns (profile payload, parse confidence 0–1)."""
    from app.services.parsing.service import ResumeParsingService

    if not filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Upload the PDF from LinkedIn's More → Save to PDF")
    if len(content) > MAX_PDF_BYTES:
        raise HTTPException(status_code=413, detail="That PDF is larger than 5 MB")

    parser = ResumeParsingService(db, user_id)
    try:
        raw = parser._extract_text_from_bytes(content, ".pdf")
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=422, detail="Couldn't read that PDF. Is it the LinkedIn Save to PDF export?")
    if len(raw.strip()) < 80:
        raise HTTPException(status_code=422, detail="That PDF has no readable text.")

    data = parser._extract_structured_data(raw)
    # The parser's no-LLM fallback dumps raw text into the summary with no roles.
    fallback = not data.get("work_experience") and (data.get("summary") or "") == raw[:2000]
    confidence = 0.35 if fallback else 0.85

    url = data.get("linkedin_url") or data.get("linkedin") or _url_in_text(raw)
    slug = slug_from_url(url)

    payload = {
        "linkedin_url": f"https://www.linkedin.com/in/{slug}" if slug else None,
        "full_name": data.get("full_name"),
        "headline": data.get("headline"),
        "location": data.get("location"),
        "about": None if fallback else data.get("summary"),
        "skills": data.get("skills") or [],
        "experiences": [
            {"title": e.get("role"), "company": e.get("company"), "start_date": e.get("start_date"),
             "end_date": e.get("end_date"), "description": e.get("description")}
            for e in (data.get("work_experience") or []) if isinstance(e, dict)
        ],
        "education": [
            {"school": e.get("institution"), "degree": e.get("degree"), "field": e.get("field_of_study"),
             "start_date": e.get("start_date"), "end_date": e.get("end_date")}
            for e in (data.get("education") or []) if isinstance(e, dict)
        ],
        "certifications": [
            {"name": c.get("name"), "issuer": c.get("issuer")}
            for c in (data.get("certifications") or []) if isinstance(c, dict)
        ],
        "has_photo": None, "has_banner": None, "open_to_work": None,
    }
    return payload, confidence
