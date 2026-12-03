"""
LinkedIn Profile Optimizer — deterministic review, own-profile rule, grounded
rewrites, and the job_clipper / linkedin_optimizer feature flags.

Unit tests drive the pure modules; API tests run the route stack on SQLite
with a scripted LLM (no network).
"""
import json
from datetime import date

from app.models.enums import FeatureFlag, PlanTier
from app.models.models import JobApplication, ParsedResumeData, User, UserFeature
from app.services.linkedin_profile import service as li_service_mod
from app.services.linkedin_profile.consistency import check_consistency
from app.services.linkedin_profile.gaps import collect_target_terms, keyword_gaps
from app.services.linkedin_profile.profile import LinkedInProfile, months_apart, norm_date, slug_from_url
from app.services.linkedin_profile.rewriter import LinkedInRewriter
from app.services.linkedin_profile.scorer import score_profile, tier
from app.services.resume_tailoring.source import SourceResume, SrcExperience
from tests.conftest import TestingSessionLocal, auth_headers

API = "/api/v1/linkedin-profile"


# ── fixtures ────────────────────────────────────────────────────────────────

def make_src() -> SourceResume:
    return SourceResume(
        resume_id=3, parse_confidence=0.9, name="Priya Shah",
        contact=["priya@example.com", "https://www.linkedin.com/in/priya-shah"],
        headline="Senior Backend Engineer",
        summary="Backend engineer building payment systems in Python.",
        skills=["Python", "PostgreSQL", "AWS", "Kafka", "Docker"],
        experiences=[
            SrcExperience(ref="E1", role="Senior Backend Engineer", company="Ledgerly Ltd", start_date="2022-01",
                          end_date="", bullets=[
                              "Own the payments ledger processing £40M a month in Python",
                              "Led the migration to PostgreSQL 15, cutting reconciliation from 6 hours to 40 minutes",
                              "Built idempotent payout APIs used by 3 internal teams",
                          ]),
            SrcExperience(ref="E2", role="Backend Engineer", company="Parcelhub", start_date="2019-08",
                          end_date="2022-02", bullets=["Built Kafka event pipelines for parcel tracking"]),
        ],
        projects=[], certifications=[],
        education=["MSc, Computer Science, University College London"],
    )


def make_profile(**over) -> LinkedInProfile:
    data = {
        "linkedin_url": "https://uk.linkedin.com/in/Priya-Shah/",
        "headline": "Software Engineer at Ledgerly",
        "about": "Backend engineer. I like building reliable systems.",
        "experiences": [
            {"title": "Software Engineer", "company": "Ledgerly", "start_date": "Mar 2022", "end_date": "Present",
             "description": "Worked on the payments ledger and internal APIs."},
            {"title": "Backend Engineer", "company": "Parcelhub", "start_date": "Aug 2019", "end_date": "Feb 2022",
             "description": ""},
            {"title": "Volunteer", "company": "Code Club", "start_date": "2018", "end_date": "2019"},
        ],
        "education": [],
        "skills": ["Java", "Teamwork", "Python"],
        "has_photo": True, "has_banner": False,
    }
    data.update(over)
    return LinkedInProfile.from_payload(data)


ANALYSES = [
    {"required_skills": ["Python", "PostgreSQL", "Kubernetes"], "keywords": ["experience", "AWS"]},
    {"required_skills": ["Postgres", "Kafka", "Kubernetes"], "preferred_skills": ["Rust"]},
    {"required_skills": ["Python", "AWS", "Rust"]},
    {"required_skills": ["Python", "Kafka"], "suggested_keywords": ["Go"]},
]


class ScriptedLLM:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.prompts = []

    def generate(self, system, user):
        self.prompts.append((system, user))
        if not self.responses:
            return "{}"
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r if isinstance(r, str) else json.dumps(r)


REWRITE_OK = {
    "headlines": [
        {"text": "Senior Backend Engineer · Python, PostgreSQL, Kafka · Payments ledger at Ledgerly", "refs": ["E1", "SKILLS"]},
        {"text": "Backend engineer behind a ledger processing £40M a month · Python · AWS", "refs": ["E1.1"]},
        # invented number -> dropped
        {"text": "Backend engineer who scaled systems to 10M users", "refs": ["E1"]},
        # claims a no-evidence term -> dropped
        {"text": "Senior Backend Engineer · Python · Kubernetes", "refs": ["E1"]},
        # no valid citation -> dropped
        {"text": "Backend engineer and ledger specialist", "refs": ["X9"]},
    ],
    "about": {"text": "I build backend systems that move money correctly.\n\nAt Ledgerly I own the payments ledger "
                      "(£40M a month) and led the move to PostgreSQL 15.", "refs": ["E1.1", "E1.2"]},
    "experiences": [
        {"role_ref": "E1", "bullets": [
            {"text": "Own the double-entry payments ledger processing £40M a month (Python)", "refs": ["E1.1"]},
            {"text": "Cut reconciliation from 6 hours to 40 minutes by leading the PostgreSQL 15 migration", "refs": ["E1.2"]},
            {"text": "Improved uptime to 99.99% across services", "refs": ["E1"]},          # invented -> dropped
            {"text": "Mentored engineers at Parcelhub", "refs": ["E2.1"]},                  # other role -> uncited
        ]},
    ],
    "skills": ["Python", "Kubernetes", "PostgreSQL", "Kafka", "AWS"],
}


# ── profile helpers ─────────────────────────────────────────────────────────

def test_slug_and_dates():
    assert slug_from_url("https://uk.linkedin.com/in/Priya-Shah/?trk=x") == "priya-shah"
    assert slug_from_url("linkedin.com/in/a%C3%A9-b") == "aé-b"
    assert slug_from_url("https://example.com/in/x") is None
    assert norm_date("Mar 2022") == "2022-03"
    assert norm_date("2022-01-15") == "2022-01"
    assert norm_date("Present") == ""
    assert norm_date(date(2020, 7, 1)) == "2020-07"
    assert months_apart("2022-01", "2022-03") == 2
    assert months_apart("2022", "2022-03") == 0
    p = make_profile()
    assert p.linkedin_url == "https://www.linkedin.com/in/priya-shah"
    assert p.has_custom_url is True
    assert make_profile(linkedin_url="https://www.linkedin.com/in/priya-shah-3a9b12345").has_custom_url is False


# ── keyword gaps ────────────────────────────────────────────────────────────

def test_target_terms_merge_aliases_and_drop_generic():
    terms, jobs = collect_target_terms(ANALYSES)
    assert jobs == 4
    keys = {t.term.lower(): t for t in terms}
    assert "experience" not in keys
    # PostgreSQL / Postgres count as one term across two jobs
    pg = [t for t in terms if t.key == terms[0].key or "postgres" in t.term.lower()]
    assert any(t.jobs == 2 and "postgres" in t.term.lower() for t in pg)
    # With 4+ jobs, one-off terms (Go) are dropped
    assert "go" not in keys
    assert keys["python"].jobs == 3


def test_keyword_gaps_split_by_evidence():
    terms, jobs = collect_target_terms(ANALYSES)
    gaps = keyword_gaps(make_profile(), make_src(), terms, jobs)
    status = {r["term"].lower(): r["status"] for r in gaps["terms"]}
    assert status["python"] == "covered"
    assert status["kafka"] == "add"
    assert status["aws"] == "add"
    assert status["kubernetes"] == "unsupported_gap"
    assert status["rust"] == "unsupported_gap"
    kafka = next(r for r in gaps["add"] if r["term"] == "Kafka")
    assert kafka["evidence"]["ref"] == "E2.1" and "Kafka" in kafka["evidence"]["quote"]


# ── consistency ─────────────────────────────────────────────────────────────

def test_consistency_flags_titles_dates_and_missing():
    issues = check_consistency(make_profile(), make_src(), today=date(2026, 12, 3))
    kinds = [(i["kind"], i.get("company")) for i in issues]
    assert ("title_mismatch", "Ledgerly Ltd") in kinds          # Software Engineer vs Senior Backend Engineer
    assert ("start_date_mismatch", "Ledgerly Ltd") in kinds     # Mar 2022 vs Jan 2022
    assert ("missing_on_resume", "Code Club") in kinds
    edu = [i for i in issues if i["field"] == "education"]
    assert edu and "University College London" in edu[0]["resume"]
    # Parcelhub matches exactly: no issue for it
    assert not any(i.get("company") == "Parcelhub" for i in issues)


# ── scorer ──────────────────────────────────────────────────────────────────

def test_score_is_deterministic_and_explained():
    terms, jobs = collect_target_terms(ANALYSES)
    p, src = make_profile(), make_src()
    gaps = keyword_gaps(p, src, terms, jobs)
    cons = check_consistency(p, src, today=date(2026, 12, 3))
    s1, b1 = score_profile(p, src, gaps, cons)
    s2, b2 = score_profile(p, src, gaps, cons)
    assert s1 == s2 and b1 == b2
    assert set(b1) == {"completeness", "headline", "about", "quantified_results", "skills_match", "resume_consistency"}
    assert sum(v["max"] for v in b1.values()) == 100
    assert 0 < s1 < 60 and tier(s1) in ("Low", "Good")
    assert b1["quantified_results"]["points"] == 0
    assert "Missing" in b1["completeness"]["detail"]


def test_unbacked_skills_never_raise_the_score():
    terms, jobs = collect_target_terms(ANALYSES)
    src = make_src()
    base = make_profile()
    stuffed = make_profile(skills=["Java", "Teamwork", "Python", "Kubernetes", "Rust"],
                           headline="Software Engineer · Kubernetes · Rust")
    s_base, _ = score_profile(base, src, keyword_gaps(base, src, terms, jobs), [])
    s_stuffed, b = score_profile(stuffed, src, keyword_gaps(stuffed, src, terms, jobs), [])
    assert s_stuffed <= s_base + 2  # +2 at most from "5+ skills" completeness, never from the claims
    backed_add = make_profile(skills=["Java", "Teamwork", "Python", "Kafka", "AWS"])
    s_backed, _ = score_profile(backed_add, src, keyword_gaps(backed_add, src, terms, jobs), [])
    assert s_backed > s_stuffed


def test_neutral_fallbacks_without_jobs_or_resume():
    p = make_profile()
    s, b = score_profile(p, None, keyword_gaps(p, None, [], 0), [])
    assert b["skills_match"]["points"] == 10 and b["skills_match"]["neutral"]
    assert b["resume_consistency"]["points"] == 10 and b["resume_consistency"]["neutral"]


# ── rewriter ────────────────────────────────────────────────────────────────

def _gaps():
    terms, jobs = collect_target_terms(ANALYSES)
    return keyword_gaps(make_profile(), make_src(), terms, jobs)


def test_rewriter_keeps_only_grounded_text():
    llm = ScriptedLLM(REWRITE_OK)
    out = LinkedInRewriter(llm).run(make_profile(), make_src(), _gaps(), targets=["Senior Backend Engineer"])
    heads = [h["text"] for h in out["headline"]["options"]]
    assert len(heads) == 2
    assert all("10M" not in h and "Kubernetes" not in h for h in heads)
    assert all(len(h) <= 220 for h in heads)
    kinds = {w["kind"] for w in out["check"]["warnings"]}
    assert {"invented_number", "unsupported_skill", "uncited"} <= kinds
    assert out["about"]["options"] and "£40M" in out["about"]["options"][0]["text"]
    e1 = out["experiences"][0]
    assert e1["resume_ref"] == "E1" and len(e1["bullets"]) == 2
    assert all("99.99" not in b["text"] for b in e1["bullets"])
    assert e1["chars"] <= 2000
    assert out["experiences"][2]["note"] and out["experiences"][2]["bullets"] == []   # Code Club: not on resume
    names = [s["name"] for s in out["skills"]["suggested"]]
    assert "Kubernetes" not in names and len(names) == 5 and names[0] == "Python"
    assert "Kubernetes" in out["unsupported_gaps"]
    # the forbidden list is in the prompt
    assert "DO NOT CLAIM" in llm.prompts[0][1] and "Kubernetes" in llm.prompts[0][1]
    assert out["ai_used"] is True


def test_rewriter_falls_back_without_ai():
    out = LinkedInRewriter(ScriptedLLM(RuntimeError("down"))).run(make_profile(), make_src(), _gaps())
    assert out["ai_used"] is False
    assert out["headline"]["options"][0].get("fallback") is True
    assert out["headline"]["options"][0]["text"].startswith("Senior Backend Engineer")
    assert out["about"]["options"] == []
    assert out["skills"]["suggested"]
    assert out["check"]["warnings"][0]["kind"] == "ai_unavailable"


# ── API ─────────────────────────────────────────────────────────────────────

def _user(email):
    db = TestingSessionLocal()
    try:
        return db.query(User).filter_by(email=email).one().id
    finally:
        db.close()


def _grant(user_id, feature, enabled=True):
    db = TestingSessionLocal()
    try:
        row = db.query(UserFeature).filter_by(user_id=user_id, feature=feature).first()
        if row:
            row.enabled = enabled
        else:
            db.add(UserFeature(user_id=user_id, feature=feature, enabled=enabled))
        db.commit()
    finally:
        db.close()


def _seed(client, email="li@example.com", with_resume=True, jobs=True):
    headers = auth_headers(client, email=email)
    uid = _user(email)
    _grant(uid, FeatureFlag.linkedin_optimizer)
    db = TestingSessionLocal()
    try:
        if with_resume:
            db.add(ParsedResumeData(user_id=uid, raw_text="Priya Shah resume", confidence_score=0.88, structured_json=json.dumps({
                "full_name": "Priya Shah", "linkedin": "linkedin.com/in/priya-shah",
                "headline": "Senior Backend Engineer", "summary": "Backend engineer building payment systems in Python.",
                "skills": ["Python", "PostgreSQL", "AWS", "Kafka", "Docker"],
                "work_experience": [
                    {"company": "Ledgerly Ltd", "role": "Senior Backend Engineer", "start_date": "2022-01", "end_date": None,
                     "description": "• Own the payments ledger processing £40M a month in Python\n"
                                    "• Led the migration to PostgreSQL 15, cutting reconciliation from 6 hours to 40 minutes"},
                    {"company": "Parcelhub", "role": "Backend Engineer", "start_date": "2019-08", "end_date": "2022-02",
                     "description": "• Built Kafka event pipelines for parcel tracking"},
                ],
                "education": [{"institution": "University College London", "degree": "MSc", "field_of_study": "Computer Science"}],
            })))
        if jobs:
            for i, a in enumerate(ANALYSES):
                db.add(JobApplication(user_id=uid, company_name=f"Co{i}", role_title="Backend Engineer",
                                      job_description="x" * 60, jd_analysis_json=json.dumps(a)))
        db.commit()
    finally:
        db.close()
    return headers, uid


def _payload(**over):
    p = {
        "linkedin_url": "https://www.linkedin.com/in/priya-shah/",
        "headline": "Software Engineer at Ledgerly",
        "about": "Backend engineer. I like building reliable systems.",
        "experiences": [{"title": "Software Engineer", "company": "Ledgerly", "start_date": "Mar 2022",
                         "end_date": "Present", "description": "Worked on the payments ledger."}],
        "skills": ["Java", "Python"],
        "has_photo": True, "has_banner": True,
    }
    p.update(over)
    return p


def test_feature_flags_gate_extension_and_optimizer(client):
    headers = auth_headers(client, email="free@example.com")
    me = client.get("/api/v1/auth/me", headers=headers).json()
    assert "job_clipper" in me["features"] and "linkedin_optimizer" not in me["features"]
    assert client.post(f"{API}/audit", json=_payload(), headers=headers).status_code == 403

    preview = {"title": "Backend Engineer", "company": "Acme", "description": "Python " * 30, "source_site": "linkedin"}
    assert client.post("/api/v1/extension/jobs/score-preview", json=preview, headers=headers).status_code == 200
    _grant(_user("free@example.com"), FeatureFlag.job_clipper, enabled=False)
    res = client.post("/api/v1/extension/jobs/score-preview", json=preview, headers=headers)
    assert res.status_code == 403 and res.json()["detail"]["feature"] == "job_clipper"
    # status/settings stay open so the extension can show a locked state
    assert client.get("/api/v1/extension/status", headers=headers).status_code == 200


def test_pro_plan_defaults_include_optimizer():
    from app.models.models import PLAN_DEFAULT_FEATURES
    assert FeatureFlag.linkedin_optimizer in PLAN_DEFAULT_FEATURES[PlanTier.pro]
    assert FeatureFlag.linkedin_optimizer not in PLAN_DEFAULT_FEATURES[PlanTier.free]
    assert all(FeatureFlag.job_clipper in v for v in PLAN_DEFAULT_FEATURES.values())


def test_audit_flow_and_history(client, monkeypatch):
    headers, uid = _seed(client)
    res = client.post(f"{API}/audit", json=_payload(), headers=headers)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["source"] == "extension" and body["linkedin_url"] == "https://www.linkedin.com/in/priya-shah"
    assert [b["key"] for b in body["breakdown"]][0] == "completeness"
    assert body["jobs_considered"] == 4
    assert any(i["kind"] == "start_date_mismatch" for i in body["consistency"])
    assert {t["term"] for t in body["gaps"]["unsupported_gaps"]} >= {"Kubernetes", "Rust"}
    assert body["rewrites_status"] == "none" and body["previous_score"] is None
    assert body["resume"]["parse_confidence"] == 0.88

    # Better profile -> higher score, previous_score shown
    better = _payload(
        headline="Senior Backend Engineer · Python, PostgreSQL, Kafka · Payments at Ledgerly",
        experiences=[{"title": "Senior Backend Engineer", "company": "Ledgerly", "start_date": "Jan 2022",
                      "end_date": "Present", "description": "Own the ledger processing £40M a month."},
                     {"title": "Backend Engineer", "company": "Parcelhub", "start_date": "Aug 2019",
                      "end_date": "Feb 2022", "description": "Built Kafka event pipelines."}],
        skills=["Python", "PostgreSQL", "Kafka", "AWS", "Docker"],
        education=[{"school": "University College London", "degree": "MSc"}],
    )
    second = client.post(f"{API}/audit", json=better, headers=headers).json()
    assert second["score"] > body["score"] and second["previous_score"] == body["score"]

    hist = client.get(f"{API}/audits", headers=headers).json()
    assert [h["id"] for h in hist] == [second["id"], body["id"]]
    assert client.get(f"{API}/audits/latest", headers=headers).json()["id"] == second["id"]

    # Rewrites: scripted LLM, cached unless forced
    llm = ScriptedLLM(REWRITE_OK, REWRITE_OK)
    monkeypatch.setattr(li_service_mod, "get_llm_provider", lambda: llm)
    rw = client.post(f"{API}/audits/{body['id']}/rewrites", headers=headers)
    assert rw.status_code == 200, rw.text
    r = rw.json()
    assert r["rewrites_status"] == "ready"
    assert all("Kubernetes" not in h["text"] for h in r["rewrites"]["headline"]["options"])
    again = client.post(f"{API}/audits/{body['id']}/rewrites", headers=headers).json()
    assert again["rewrites"]["generated_at"] == r["rewrites"]["generated_at"] and len(llm.prompts) == 1
    forced = client.post(f"{API}/audits/{body['id']}/rewrites", json={"force": True}, headers=headers).json()
    assert len(llm.prompts) == 2 and forced["rewrites_status"] == "ready"


def test_refuses_someone_elses_profile(client):
    headers, _ = _seed(client)
    res = client.post(f"{API}/audit", json=_payload(linkedin_url="https://www.linkedin.com/in/someone-else"),
                      headers=headers)
    assert res.status_code == 409 and res.json()["detail"]["error"] == "not_own_profile"
    assert client.get(f"{API}/audits", headers=headers).json() == []


def test_first_review_needs_owner_view_then_remembers(client):
    headers, _ = _seed(client, email="noresume@example.com", with_resume=False, jobs=False)
    url = "https://www.linkedin.com/in/new-person"
    res = client.post(f"{API}/audit", json=_payload(linkedin_url=url), headers=headers)
    assert res.status_code == 409          # can't confirm ownership yet
    ok = client.post(f"{API}/audit", json=_payload(linkedin_url=url, is_owner_view=True), headers=headers)
    assert ok.status_code == 200, ok.text
    assert "Upload a resume" in " ".join(ok.json()["warnings"])
    assert client.get(f"{API}/owner", headers=headers).json()["linkedin_url"] == url
    # now another profile is refused even with owner controls claimed
    other = client.post(f"{API}/audit", json=_payload(linkedin_url="linkedin.com/in/x-y", is_owner_view=True),
                        headers=headers)
    assert other.status_code == 409
    # rewrites need a resume
    aid = ok.json()["id"]
    assert client.post(f"{API}/audits/{aid}/rewrites", headers=headers).status_code == 422
    # the user can change their URL
    put = client.put(f"{API}/owner", json={"linkedin_url": "https://uk.linkedin.com/in/X-Y/"}, headers=headers)
    assert put.json()["linkedin_url"] == "https://www.linkedin.com/in/x-y"
    assert client.put(f"{API}/owner", json={"linkedin_url": "not a url"}, headers=headers).status_code == 422


def test_reviews_are_user_scoped(client):
    headers, _ = _seed(client)
    aid = client.post(f"{API}/audit", json=_payload(), headers=headers).json()["id"]
    other = auth_headers(client, email="other@example.com")
    _grant(_user("other@example.com"), FeatureFlag.linkedin_optimizer)
    assert client.get(f"{API}/audits/{aid}", headers=other).status_code == 404
    assert client.post(f"{API}/audits/{aid}/rewrites", headers=other).status_code == 404
    assert client.get(f"{API}/audits", headers=other).json() == []


def test_pdf_import_uses_parser_without_storing_a_resume(client, monkeypatch):
    from app.services.parsing.service import ResumeParsingService
    headers, uid = _seed(client)
    monkeypatch.setattr(ResumeParsingService, "_extract_text_from_bytes",
                        lambda self, c, s: "Priya Shah\nwww.linkedin.com/in/priya-shah\n" + "Experience text " * 20)
    monkeypatch.setattr(ResumeParsingService, "_extract_structured_data", lambda self, raw: {
        "headline": "Senior Backend Engineer", "summary": "I build payment systems.", "skills": ["Python", "Kafka"],
        "work_experience": [{"company": "Ledgerly", "role": "Senior Backend Engineer", "start_date": "2022-01"}],
        "education": [{"institution": "University College London", "degree": "MSc"}],
    })
    res = client.post(f"{API}/audit/pdf", files={"file": ("Profile.pdf", b"%PDF-1.4 fake", "application/pdf")},
                      headers=headers)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["source"] == "pdf" and body["linkedin_url"] == "https://www.linkedin.com/in/priya-shah"
    assert body["profile"]["parse_confidence"] == 0.85
    db = TestingSessionLocal()
    try:
        assert db.query(ParsedResumeData).filter_by(user_id=uid).count() == 1   # no new resume row
    finally:
        db.close()
    bad = client.post(f"{API}/audit/pdf", files={"file": ("x.docx", b"abc", "application/msword")}, headers=headers)
    assert bad.status_code == 400
