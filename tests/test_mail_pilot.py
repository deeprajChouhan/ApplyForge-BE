"""
Operator mailbox — outbound attachments, pilot labels / agency filter, and the
recruiter 30-day pilot endpoint. Reuses test_email's in-memory fixtures.
"""
import base64
from datetime import datetime, timedelta

from app.models.email import OpsMailboxMessage, OpsMailboxThread
from app.recruiter.ids import encode_id
from app.recruiter.models import Agency
from app.services.email.provider import ConsoleEmailProvider

from tests.test_email import API, _agency_with_seat, admin, client, db, sent_to, setup_db  # noqa: F401


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def test_compose_with_attachment_and_pilot_label(client):
    ah = admin(client)
    ConsoleEmailProvider.sent.clear()
    r = client.post(f"{API}/admin/email/mailbox/compose", headers=ah, json={
        "mailbox": "info", "to": "Sam <sam@northbridge.co.uk>", "subject": "Your 30-day pilot",
        "body": "Hi Sam", "labels": ["Pilot"],
        "attachments": [{"filename": "pilot-guide.pdf", "content_type": "application/pdf", "content": _b64(b"%PDF-1.4 hi")}],
    })
    assert r.status_code == 201, r.text
    out = sent_to("sam@northbridge.co.uk")
    assert len(out) == 1 and out[0].attachments[0]["filename"] == "pilot-guide.pdf"

    s = db()
    t = s.query(OpsMailboxThread).one()
    assert t.labels == ["pilot"]
    m = s.query(OpsMailboxMessage).one()
    assert m.attachments[0]["size"] == len(b"%PDF-1.4 hi") and m.attachments[0].get("storage_key")
    s.close()

    # The sent attachment is downloadable from the console like inbound ones.
    thread = client.get(f"{API}/admin/email/mailbox/threads/{t.id}", headers=ah).json()
    assert thread["messages"][0]["attachments"][0]["available"] is True
    dl = client.get(f"{API}/admin/email/mailbox/messages/{m.id}/attachments/0", headers=ah)
    assert dl.status_code == 200 and dl.content == b"%PDF-1.4 hi"

    # Label filter
    listed = client.get(f"{API}/admin/email/mailbox/threads", headers=ah, params={"status": "all", "label": "pilot"}).json()
    assert listed["total"] == 1
    none = client.get(f"{API}/admin/email/mailbox/threads", headers=ah, params={"status": "all", "label": "other"}).json()
    assert none["total"] == 0


def test_attachment_rejections(client):
    ah = admin(client)
    base = {"mailbox": "info", "to": "x@example.com", "subject": "s", "body": "b"}
    bad_type = client.post(f"{API}/admin/email/mailbox/compose", headers=ah, json={
        **base, "attachments": [{"filename": "run.exe", "content": _b64(b"MZ")}]})
    assert bad_type.status_code == 422 and "can't be sent" in bad_type.text
    bad_b64 = client.post(f"{API}/admin/email/mailbox/compose", headers=ah, json={
        **base, "attachments": [{"filename": "a.txt", "content": "not base64!!"}]})
    assert bad_b64.status_code == 422
    s = db()
    assert s.query(OpsMailboxThread).count() == 0  # nothing half-created
    s.close()


def test_reply_with_attachment(client):
    ah = admin(client)
    t = client.post(f"{API}/admin/email/mailbox/compose", headers=ah, json={
        "mailbox": "info", "to": "x@example.com", "subject": "Hello", "body": "first"}).json()
    ConsoleEmailProvider.sent.clear()
    r = client.post(f"{API}/admin/email/mailbox/threads/{t['id']}/reply", headers=ah, json={
        "body": "see attached", "attachments": [{"filename": "notes.txt", "content": _b64(b"hello")}]})
    assert r.status_code == 200, r.text
    assert r.json()["attachments"][0]["filename"] == "notes.txt"
    assert sent_to("x@example.com")[0].attachments[0]["filename"] == "notes.txt"


def test_start_and_extend_pilot_and_agency_filter(client):
    ah = admin(client)
    s = db()
    agency, _ = _agency_with_seat(s)
    aid = agency.id
    s.close()
    pid = encode_id(aid)

    r = client.post(f"{API}/recruiter/admin/agencies/{pid}/pilot", headers=ah, json={"days": 30})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["plan"] == "pro" and body["subscription_status"] == "trialing" and body["locked"] is False
    s = db()
    a = s.get(Agency, aid)
    assert timedelta(days=29, hours=23) < a.trial_ends_at - datetime.utcnow() <= timedelta(days=30)
    first_end = a.trial_ends_at
    s.close()

    r = client.post(f"{API}/recruiter/admin/agencies/{pid}/pilot", headers=ah, json={"days": 7, "mode": "extend"})
    assert r.status_code == 200
    s = db()
    assert s.get(Agency, aid).trial_ends_at - first_end == timedelta(days=7)
    s.close()

    # Sender lookup surfaces the pilot clock + a public id the UI can act on.
    look = client.get(f"{API}/admin/email/mailbox/lookup", headers=ah, params={"email": "sam@northbridge.co.uk"}).json()
    assert look["recruiter"]["agency_public_id"] == pid and look["recruiter"]["trial_days_left"] == 37

    # Agency filter on threads: only mail with that agency's seats.
    client.post(f"{API}/admin/email/mailbox/compose", headers=ah, json={
        "mailbox": "info", "to": "sam@northbridge.co.uk", "subject": "Kickoff", "body": "hi"})
    client.post(f"{API}/admin/email/mailbox/compose", headers=ah, json={
        "mailbox": "info", "to": "someone@else.com", "subject": "Other", "body": "hi"})
    got = client.get(f"{API}/admin/email/mailbox/threads", headers=ah, params={"status": "all", "agency": pid}).json()
    assert [t["subject"] for t in got["items"]] == ["Kickoff"]
    bogus = client.get(f"{API}/admin/email/mailbox/threads", headers=ah, params={"status": "all", "agency": "nope"}).json()
    assert bogus["total"] == 0
