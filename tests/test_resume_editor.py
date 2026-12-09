"""
Resume editor — section edits, grounded AI rewrites, Edited versions, skill tracking.

Unit tests drive the pure modules with a scripted LLM; API tests run the route
stack on SQLite (no network).
"""
import json

import app.services.ai.factory as factory_mod
from app.models.models import JobApplication, ParsedResumeData, ResumeEditEvent, User
from app.services.resume_editor.editor import EditRequest, JobContext, ResumeSectionEditor, build_source
from app.services.resume_editor.sections import EditError, apply_edit
from app.services.resume_editor.skills import skill_advice
from tests.conftest import TestingSessionLocal, auth_headers

API = "/api/v1/profile/resume/parsed"

RD = {
    "full_name": "Dee Chouhan", "headline": "Full-Stack Engineer", "summary": "Engineer building AI products.",
    "skills": ["Python", "FastAPI", "Next.js", "SAP CRM", "Redis"],
    "work_experience": [
        {"company": "Fireblaze", "role": "Full-Stack Engineer", "start_date": "2018-06", "end_date": "2021-01",
         "description": "• Built e-learning platforms in Python and FastAPI serving 12,000 students"},
    ],
    "projects": [
        {"name": "Surfyn", "technologies": "Next.js, PostgreSQL, Redis",
         "description": "Platform for businesses to deploy AI chatbots with RAG pipelines."},
    ],
    "education": [{"institution": "University of South Wales", "degree": "MSc", "end_date": "2024"}],
}
RAW = "Surfyn: AI chatbot platform. Document ingestion into RAG pipelines using BullMQ workers. 40 businesses onboarded."


class ScriptedLLM:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.prompts = []

    def generate(self, system, user):
        self.prompts.append(user)
        r = self.responses.pop(0) if self.responses else "{}"
        if isinstance(r, Exception):
            raise r
        return r if isinstance(r, str) else json.dumps(r)


# ── sections ────────────────────────────────────────────────────────────────

def test_apply_edit_update_add_remove_and_never_mutates():
    rd, before, after, i = apply_edit(RD, "project", "update", 0, {"description": "New text", "bogus": "x"})
    assert rd["projects"][0]["description"] == "New text" and "bogus" not in rd["projects"][0]
    assert RD["projects"][0]["description"].startswith("Platform")  # original untouched
    assert before["description"].startswith("Platform") and i == 0

    rd, _, after, i = apply_edit(RD, "project", "add", None, {"name": "ApplyForge", "technologies": "FastAPI"})
    assert i == 1 and rd["projects"][1]["name"] == "ApplyForge"
    rd, before, after, _ = apply_edit(RD, "experience", "remove", 0)
    assert rd["work_experience"] == [] and after is None
    rd, before, after, _ = apply_edit(RD, "skills", "update", None, skills=["Python", "python", " Go "])
    assert rd["skills"] == ["Python", "Go"]
    for bad in (lambda: apply_edit(RD, "project", "update", 9, {"name": "x"}),
                lambda: apply_edit(RD, "experience", "update", 0, {"role": "", "company": ""}),
                lambda: apply_edit(RD, "nope", "update", None)):
        try:
            bad()
            raise AssertionError("expected EditError")
        except EditError:
            pass


# ── AI editor ───────────────────────────────────────────────────────────────

def test_densify_always_writes_and_flags_what_to_confirm():
    llm = ScriptedLLM({
        "bullets": [
            {"text": "Built a platform for businesses to deploy AI chatbots with RAG pipelines", "refs": ["P1.1"]},
            {"text": "Ingested customer documents into RAG pipelines with BullMQ workers", "refs": ["RAW"]},
            {"text": "Cut onboarding time by [X%] with self-serve document upload", "refs": []},   # placeholder
            {"text": "Grew revenue 300% in six months", "refs": ["P1"]},                          # number not on resume
        ],
        "technologies": "Next.js, PostgreSQL, Redis, BullMQ, Terraform",
        "note": "Expanded to 4 lines",
    })
    req = EditRequest(section="project", index=0, presets=["densify", "jd", "ats"], min_lines=2, max_lines=4,
                      job=JobContext(role="AI Engineer", backed=["RAG"], forbid=["Kubernetes"]))
    out = ResumeSectionEditor(llm).run(RD, RAW, req)
    assert out["status"] == "proposal", out
    lines = out["after"]["bullets"]
    assert len(lines) == 4                                     # nothing dropped
    assert [b["verified"] for b in lines] == [True, True, False, False]
    assert lines[2]["checks"][0]["kind"] == "placeholder" and lines[3]["checks"][0]["kind"] == "number"
    assert out["unverified_technologies"] == ["Terraform"] and out["to_review"] == 3
    assert out["fields"]["description"].startswith("• Built")
    assert "RAG" in out["jd_terms_used"]
    assert "[RAW]" in llm.prompts[0] and "Kubernetes" in llm.prompts[0]


def test_add_numbers_writes_placeholders_instead_of_asking():
    llm = ScriptedLLM({"text": "Engineer building AI products used by [N businesses].", "refs": ["SUMMARY"]})
    out = ResumeSectionEditor(llm).run(RD, RAW, EditRequest(section="summary", presets=["numbers"]))
    assert out["status"] == "proposal" and len(llm.prompts) == 1
    assert out["after"]["verified"] is False and out["after"]["checks"][0]["kind"] == "placeholder"
    # A figure the user gave counts as evidence.
    llm = ScriptedLLM({"text": "Engineer building AI products used by 40 businesses.", "refs": ["SUMMARY", "A1"]})
    out = ResumeSectionEditor(llm).run(RD, RAW, EditRequest(
        section="summary", presets=["numbers"], answers=[{"question": "Any figures?", "answer": "40 businesses use Surfyn"}]))
    assert out["status"] == "proposal" and out["after"]["verified"] is True


def test_new_project_asks_then_writes_only_from_answers():
    out = ResumeSectionEditor(ScriptedLLM()).run(RD, RAW, EditRequest(section="project", index=None))
    assert out["status"] == "questions" and out["questions"][0]["id"] == "name"
    answers = [{"id": "name", "question": "Name?", "answer": "ApplyForge"},
               {"id": "built", "question": "Built?", "answer": "FastAPI backend with Qdrant vector search"}]
    llm = ScriptedLLM({"bullets": [{"text": "Built a FastAPI backend with Qdrant vector search", "refs": ["A2"]}],
                       "technologies": "FastAPI, Qdrant"})
    out = ResumeSectionEditor(llm).run(RD, RAW, EditRequest(section="project", index=None, answers=answers))
    assert out["status"] == "proposal" and out["fields"]["name"] == "ApplyForge"
    assert out["fields"]["technologies"] == "FastAPI, Qdrant"


def test_facts_are_not_ai_editable_and_model_failure_is_graceful():
    ed = ResumeSectionEditor(ScriptedLLM(RuntimeError("down")))
    assert ed.run(RD, RAW, EditRequest(section="education", index=0))["status"] == "unsupported"
    assert ed.run(RD, RAW, EditRequest(section="header", target_field="email"))["status"] == "unsupported"
    assert ed.run(RD, RAW, EditRequest(section="experience", index=0))["status"] == "error"


def test_unbacked_line_is_kept_for_the_user_to_confirm():
    llm = ScriptedLLM({"bullets": [{"text": "Led 50 engineers", "refs": ["E1"]}],
                       "questions": [{"question": "How big was the team?"}]})
    out = ResumeSectionEditor(llm).run(RD, RAW, EditRequest(section="experience", index=0, presets=["densify"]))
    assert out["status"] == "proposal" and out["after"]["bullets"][0]["checks"][0]["kind"] == "number"


# ── skill advice ────────────────────────────────────────────────────────────

ANALYSES = [
    {"required_skills": ["Python", "RAG", "Kubernetes"]},
    {"required_skills": ["Python", "FastAPI", "Kubernetes"]},
    {"required_skills": ["Redis", "RAG", "Kubernetes"]},
    {"required_skills": ["Python", "Docker"], "keywords": ["RAG"]},
]


def test_skill_advice_keep_remove_restore_add_upgrade():
    rd = dict(RD, skills=["Python", "FastAPI", "SAP CRM", "Next.js"])
    out = skill_advice(build_source(rd, RAW), ANALYSES, removed=["Redis", "Cobol"])
    by = {s["name"]: s for s in out["skills"]}
    assert by["Python"]["verdict"] == "keep" and by["Python"]["jobs"] == 3
    assert by["Next.js"]["verdict"] == "keep_backed"          # in project tech, not asked for
    assert by["SAP CRM"]["verdict"] == "consider_removing"
    removed = {r["name"]: r["verdict"] for r in out["removed"]}
    assert removed == {"Redis": "restore", "Cobol": "fine"}
    assert "RAG" in [a["term"] for a in out["add"]]           # shown in project, missing from Skills
    assert "Kubernetes" in [u["term"] for u in out["upgrade"]]
    assert out["jobs_considered"] == 4


# ── API ─────────────────────────────────────────────────────────────────────

def _seed(client):
    headers = auth_headers(client, email="ed@example.com")
    db = TestingSessionLocal()
    try:
        uid = db.query(User).filter_by(email="ed@example.com").first().id
        row = ParsedResumeData(user_id=uid, raw_text=RAW, confidence_score=0.9, structured_json=json.dumps(RD))
        db.add(row)
        for i, a in enumerate(ANALYSES):
            db.add(JobApplication(user_id=uid, company_name=f"Co{i}", role_title="AI Engineer",
                                  job_description="x" * 60, jd_analysis_json=json.dumps(a)))
        db.commit()
        return headers, uid, row.id
    finally:
        db.close()


def test_edits_create_one_edited_version_and_leave_the_upload_alone(client):
    headers, uid, pid = _seed(client)
    r = client.post(f"{API}/{pid}/edits", headers=headers,
                    json={"section": "summary", "fields": {"summary": "AI engineer shipping RAG products."}})
    assert r.status_code == 200, r.text
    body = r.json()
    copy_id = body["parse_id"]
    assert body["created_version"] and copy_id != pid
    assert body["resume"]["source_parse_id"] == pid and body["resume"]["edited_at"]

    # Editing the original again reuses the same copy; editing the copy updates it.
    r2 = client.post(f"{API}/{pid}/edits", headers=headers,
                     json={"section": "header", "fields": {"headline": "AI Application Engineer"}}).json()
    assert r2["parse_id"] == copy_id and not r2["created_version"]
    r3 = client.post(f"{API}/{copy_id}/edits", headers=headers,
                     json={"section": "skills", "skills": ["Python", "FastAPI", "Next.js", "Redis", "Go"],
                           "answers": [{"question": "Any figures?", "answer": "40 businesses"}]}).json()
    assert r3["parse_id"] == copy_id

    db = TestingSessionLocal()
    try:
        orig = db.get(ParsedResumeData, pid)
        assert json.loads(orig.structured_json)["summary"] == RD["summary"]
        copy = db.get(ParsedResumeData, copy_id)
        data = json.loads(copy.structured_json)
        assert data["summary"].startswith("AI engineer") and data["headline"] == "AI Application Engineer"
        assert "40 businesses" in copy.raw_text and "resume editor" in copy.raw_text
        evs = db.query(ResumeEditEvent).filter_by(user_id=uid).all()
        assert {(e.action, json.loads(e.after_json or "{}").get("name")) for e in evs if e.section == "skills"} == {
            ("skill_removed", "SAP CRM"), ("skill_added", "Go")}
    finally:
        db.close()

    hist = client.get("/api/v1/profile/resume/history", headers=headers).json()
    assert hist[0]["parse_id"] == copy_id and hist[0]["source_parse_id"] == pid

    advice = client.get(f"{API}/{copy_id}/skill-advice", headers=headers).json()
    assert [r["name"] for r in advice["removed"]] == ["SAP CRM"]
    edits = client.get(f"{API}/{copy_id}/edits", headers=headers).json()
    assert len(edits) == 4 and edits[-1]["section"] == "summary"


def test_ai_edit_route_is_scoped_and_saves_nothing(client, monkeypatch):
    headers, uid, pid = _seed(client)
    llm = ScriptedLLM({"bullets": [{"text": "Built e-learning platforms in Python and FastAPI for 12,000 students",
                                    "refs": ["E1.1"]}]})
    monkeypatch.setattr(factory_mod, "get_llm_provider", lambda: llm)
    res = client.post(f"{API}/{pid}/ai-edit", headers=headers,
                      json={"section": "experience", "index": 0, "presets": ["ats"], "application_id": None})
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "proposal"
    assert client.get("/api/v1/profile/resume/history", headers=headers).json()[0]["parse_id"] == pid

    other = auth_headers(client, email="other@example.com")
    assert client.post(f"{API}/{pid}/ai-edit", headers=other, json={"section": "summary"}).status_code == 404
    assert client.post(f"{API}/{pid}/edits", headers=other, json={"section": "summary", "fields": {}}).status_code == 404
    assert client.post(f"{API}/{pid}/ai-edit", headers=headers,
                       json={"section": "experience", "index": 7}).status_code == 404
    assert client.post(f"{API}/{pid}/ai-edit", headers=headers,
                       json={"section": "summary", "application_id": 99999}).status_code == 404


# ── regressions: refs in odd formats, no question loop, double bullets ─────

def test_refs_in_any_format_and_content_grounding():
    from app.services.resume_editor.editor import _refs, grounded_by_content
    assert _refs("E2.1, E2") == ["E2.1", "E2"]
    assert _refs([{"ref": "e2.1"}, "[A1]"]) == ["E2.1", "A1"]
    rd = dict(RD, work_experience=RD["work_experience"] + [
        {"company": "Seven Islands Shipping", "role": "Software Engineer", "start_date": "2023-02", "end_date": "2023-08",
         "description": "• Redesigned web and mobile workflows for freight operations, enhancing process automation through Python tooling"}])
    llm = ScriptedLLM({"bullets": [
        "Redesigned web and mobile workflows for freight operations using Python tooling",          # plain string, grounded
        {"text": "Automated freight process workflows with Python tooling", "refs": "E2.1"},         # string ref
        {"text": "Led a blockchain migration for global shipping partners", "refs": []},             # new: confirm
    ]})
    out = ResumeSectionEditor(llm).run(rd, "", EditRequest(section="experience", index=1, presets=["densify"]))
    assert out["status"] == "proposal", out
    lines = out["after"]["bullets"]
    assert [b["verified"] for b in lines] == [True, True, False]
    assert lines[2]["checks"][0]["kind"] == "new"
    assert grounded_by_content("Led a blockchain migration for partners", "freight python") is False


def test_never_blocks_on_questions_once_details_exist():
    llm = ScriptedLLM({"bullets": [{"text": "Scaled to 9 million users", "refs": ["E1"]}],
                       "questions": [{"question": "How many users?"}]})
    out = ResumeSectionEditor(llm).run(RD, RAW, EditRequest(section="experience", index=0))
    assert out["status"] == "proposal" and out["follow_up_questions"] == []


def test_double_bullets_are_stripped():
    from app.services.export.resume_exporter import _bullets
    from app.services.resume_tailoring.terms import split_bullets
    assert split_bullets("• • Redesigned workflows") == ["Redesigned workflows"]
    assert _bullets("• Redesigned web workflows. Improved reporting.") == ["Redesigned web workflows.", "Improved reporting."]


def test_tolerates_the_shapes_models_actually_return():
    shapes = [
        {"project": {"bullets": [{"text": "Built an AI job platform with FastAPI and Next.js", "refs": ["P1"]}]}},
        {"bullets": "• Built an AI job platform with FastAPI and Next.js\n• Added vector search with embeddings"},
        {"lines": ["Built an AI job platform with FastAPI and Next.js"]},
        {"rewrite": {"bullets": [{"bullet": "Built an AI job platform with FastAPI and Next.js"}]}},
        {"description": "Built an AI job platform with FastAPI and Next.js"},
    ]
    for shape in shapes:
        out = ResumeSectionEditor(ScriptedLLM(shape)).run(RD, RAW, EditRequest(section="project", index=0))
        assert out["status"] == "proposal", (shape, out)
        assert out["after"]["bullets"][0]["text"].startswith("Built an AI job platform")
    out = ResumeSectionEditor(ScriptedLLM({"summary": {"text": "AI engineer shipping RAG products."}})).run(
        RD, RAW, EditRequest(section="summary"))
    assert out["status"] == "proposal" and out["fields"]["summary"] == "AI engineer shipping RAG products."


def test_retries_once_when_the_shape_is_wrong():
    llm = ScriptedLLM({"questions": [{"question": "What did you build?"}]},
                      {"bullets": [{"text": "Built an AI job platform with FastAPI", "refs": ["P1"]}]})
    out = ResumeSectionEditor(llm).run(RD, RAW, EditRequest(section="project", index=0))
    assert out["status"] == "proposal" and len(llm.prompts) == 2
    assert "OUTPUT FORMAT" in llm.prompts[0]
