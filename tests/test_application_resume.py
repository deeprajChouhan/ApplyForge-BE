"""
Per-application resume edits: one job's copy, exporter + tailoring source + score
read it, Reset goes back, other applications and the library are untouched.
"""
import json

import app.services.ai.factory as factory_mod
from app.models.models import ApplicationResume, JobApplication, ParsedResumeData, User
from app.services.export.resume_exporter import _ResumeData
from app.services.resume_editor.app_resume import bake_customization, bake_overlay, score_inputs
from app.services.resume_tailoring.source import load_source_resume
from tests.conftest import TestingSessionLocal, auth_headers

RD = {
    "full_name": "Dee Chouhan", "headline": "Full-Stack Engineer", "summary": "Engineer building AI products.",
    "skills": ["Python", "FastAPI", "Kubernetes", "SAP CRM"],
    "work_experience": [
        {"company": "T1 Tech", "role": "AI Engineer", "start_date": "2024-11", "end_date": None,
         "description": "• Built a RAG assistant in Python for flight manuals"},
        {"company": "Fireblaze", "role": "Full-Stack Engineer", "start_date": "2018-06", "end_date": "2021-01",
         "description": "Built e-learning platforms"},
    ],
    "projects": [{"name": "Surfyn", "technologies": "Next.js, Redis", "description": "AI chatbot platform"}],
    "education": [{"institution": "University of South Wales", "degree": "MSc", "end_date": "2024"}],
}
JDA = {"required_skills": ["Python", "Kubernetes", "RAG"], "preferred_skills": ["Redis"],
       "suggested_keywords": ["rag", "python"], "strengths": ["Python"], "unsupported_gaps": ["Kubernetes"],
       "keywords": ["RAG"]}


def _seed(client):
    headers = auth_headers(client, email="app@example.com")
    db = TestingSessionLocal()
    try:
        uid = db.query(User).filter_by(email="app@example.com").first().id
        p = ParsedResumeData(user_id=uid, raw_text="Dee Chouhan. RAG, Python.", confidence_score=0.9,
                             structured_json=json.dumps(RD))
        db.add(p)
        apps = [JobApplication(user_id=uid, company_name=c, role_title="Senior AI Engineer",
                               job_description="Senior AI Engineer. 5+ years experience with Python, RAG and Kubernetes. " * 2,
                               jd_analysis_json=json.dumps(JDA)) for c in ("Srotas", "Other")]
        db.add_all(apps)
        db.commit()
        return headers, uid, p.id, apps[0].id, apps[1].id
    finally:
        db.close()


def test_pure_helpers():
    snap = bake_overlay(RD, {"headline": "AI Engineer · RAG", "skills": ["Python", "RAG"],
                             "experiences": [{"role": "AI Engineer", "company": "T1 Tech", "description": "• New"}],
                             "projects": [{"name": "surfyn", "description": "Better"}]})
    assert snap["headline"] == "AI Engineer · RAG" and snap["skills"] == ["Python", "RAG"]
    assert snap["work_experience"][0]["description"] == "• New" and snap["projects"][0]["description"] == "Better"
    assert RD["headline"] == "Full-Stack Engineer"  # not mutated
    s2 = bake_customization(RD, "skills", "add", {"name": "Docker"})
    assert s2["skills"][-1] == "Docker"
    s3 = bake_customization(RD, "projects", "add", {"name": "ApplyForge", "technologies": "FastAPI"})
    assert s3["projects"][-1]["name"] == "ApplyForge"
    skills, exps, edus = score_inputs(RD)
    assert "Next.js" in skills and exps[0].start_date.year == 2024 and exps[0].end_date is None
    assert edus[0].degree == "MSc"


def test_edit_one_application_only_rescore_and_reset(client):
    headers, uid, pid, a1, a2 = _seed(client)
    base = client.get(f"/api/v1/applications/{a1}/resume", headers=headers).json()
    assert base["edited"] is False and set(base["resume"]["skills"]) == {"Python", "FastAPI", "Kubernetes", "SAP CRM"}
    score0 = client.post(f"/api/v1/applications/{a1}/score", headers=headers).json()["fit_score"]

    r = client.post(f"/api/v1/applications/{a1}/resume/edits", headers=headers,
                    json={"section": "skills", "skills": ["Python", "FastAPI", "SAP CRM"]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["created"] and body["edited"] and "Kubernetes" not in body["resume"]["skills"]
    assert body["score"] is not None and body["score"]["fit_score"] < score0  # removed a required skill

    # Only this application changed.
    assert client.get(f"/api/v1/applications/{a2}/resume", headers=headers).json()["edited"] is False
    db = TestingSessionLocal()
    try:
        assert "Kubernetes" in json.loads(db.get(ParsedResumeData, pid).structured_json)["skills"]
        app1 = db.get(JobApplication, a1)
        assert app1.fit_score == body["score"]["fit_score"]
        # Exporter and tailoring source read the edited copy.
        data = _ResumeData(db, uid, "app@example.com", a1)
        assert [s["name"] for s in data.skills] == ["Python", "FastAPI", "SAP CRM"]
        assert "Kubernetes" not in load_source_resume(db, uid, app1).skills
        other = _ResumeData(db, uid, "app@example.com", a2)
        assert "Kubernetes" in [s["name"] for s in other.skills]
    finally:
        db.close()

    # Edit an experience by index, then history + advice are per application.
    r = client.post(f"/api/v1/applications/{a1}/resume/edits", headers=headers,
                    json={"section": "experience", "index": 1, "fields": {"description": "• Built e-learning platforms in Python"},
                          "answers": [{"question": "Scale?", "answer": "12,000 students"}]})
    assert r.status_code == 200 and not r.json()["created"]
    assert r.json()["resume"]["work_experience"][1]["description"].startswith("• Built e-learning")
    hist = client.get(f"/api/v1/applications/{a1}/resume/edits", headers=headers).json()
    assert {h["action"] for h in hist} == {"update", "skill_removed"}
    adv = client.get(f"/api/v1/applications/{a1}/resume/skill-advice", headers=headers).json()
    assert [x["name"] for x in adv["removed"]] == ["Kubernetes"] and adv["removed"][0]["verdict"] == "restore"
    assert {s["name"]: s["verdict"] for s in adv["skills"]}["SAP CRM"] == "consider_removing"

    reset = client.delete(f"/api/v1/applications/{a1}/resume/edits", headers=headers).json()
    assert reset["edited"] is False and "Kubernetes" in reset["resume"]["skills"]
    assert reset["score"]["fit_score"] == score0
    db = TestingSessionLocal()
    try:
        assert db.query(ApplicationResume).count() == 0
    finally:
        db.close()


def test_ai_edit_uses_this_job_and_is_scoped(client, monkeypatch):
    headers, uid, pid, a1, a2 = _seed(client)

    class LLM:
        prompts = []

        def generate(self, system, user):
            self.prompts.append(user)
            return json.dumps({"bullets": [{"text": "Built a RAG assistant in Python for flight manuals", "refs": ["E1.1"]}]})

    llm = LLM()
    monkeypatch.setattr(factory_mod, "get_llm_provider", lambda: llm)
    res = client.post(f"/api/v1/applications/{a1}/resume/ai-edit", headers=headers,
                      json={"section": "experience", "index": 0, "presets": ["jd", "ats"], "application_id": a2})
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "proposal"
    assert "Senior AI Engineer at Srotas" in llm.prompts[0] and "Job terms the resume doesn't show yet" in llm.prompts[0]

    other = auth_headers(client, email="x@example.com")
    assert client.get(f"/api/v1/applications/{a1}/resume", headers=other).status_code == 404
    assert client.post(f"/api/v1/applications/{a1}/resume/edits", headers=other,
                       json={"section": "summary", "fields": {"summary": "x"}}).status_code == 404


def test_profile_links_are_clickable_in_exports(client):
    import io
    import zipfile
    from app.services.export.resume_exporter import _ResumeData
    from app.services.resume_editor.sections import EditError, normalize_url

    assert normalize_url("linkedin.com/in/dee") == "https://linkedin.com/in/dee"
    assert normalize_url("LinkedIn") == "LinkedIn"           # plain text stays text
    try:
        normalize_url("javascript:alert(1)")
        raise AssertionError("expected EditError")
    except EditError:
        pass

    headers, uid, pid, a1, _ = _seed(client)
    r = client.post(f"/api/v1/applications/{a1}/resume/edits", headers=headers, json={
        "section": "header",
        "fields": {"linkedin": "linkedin.com/in/dee", "linkedin_label": "LinkedIn",
                   "github": "https://github.com/dee", "github_label": "GitHub"}})
    assert r.status_code == 200, r.text
    assert r.json()["resume"]["linkedin"] == "https://linkedin.com/in/dee"
    bad = client.post(f"/api/v1/applications/{a1}/resume/edits", headers=headers,
                      json={"section": "header", "fields": {"github": "javascript:alert(1)"}})
    assert bad.status_code == 422

    db = TestingSessionLocal()
    try:
        data = _ResumeData(db, uid, "app@example.com", a1)
        items = data.contact_items()
        assert ("LinkedIn", "https://linkedin.com/in/dee") in items and ("GitHub", "https://github.com/dee") in items
    finally:
        db.close()

    pdf = client.get(f"/api/v1/applications/{a1}/export/pdf", headers=headers)
    assert pdf.status_code == 200, pdf.text[:200]
    assert b"https://linkedin.com/in/dee" in pdf.content and b"/URI" in pdf.content   # a real PDF link annotation
    docx = client.get(f"/api/v1/applications/{a1}/export/docx", headers=headers)
    assert docx.status_code == 200
    z = zipfile.ZipFile(io.BytesIO(docx.content))
    assert "https://github.com/dee" in z.read("word/_rels/document.xml.rels").decode()
    assert "<w:hyperlink" in z.read("word/document.xml").decode()
