"""Claims inbox, end to end over real SMTP: only known inboxes accept mail, only registered and DKIM-signed senders
are opened, attachments land on the right claim (by identifiers, then by thread), payers' mails become payer
events, and anything unclear becomes a task, never a guess. Skips unless TEST_DATABASE_URL is set."""
import base64
import os
import smtplib
import time
from email.message import EmailMessage
from email.utils import make_msgid, formatdate

import pytest

DB = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB, reason="needs TEST_DATABASE_URL")


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    os.environ.update(SUPABASE_URL="http://x", DATABASE_URL=DB, SUPABASE_JWT_SECRET="test-secret",
                      LOCAL_STORAGE_DIR=str(tmp_path_factory.mktemp("store")), SIGNOFF_REQUIRED="false")
    import dkim
    import jwt
    import psycopg
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from fastapi.testclient import TestClient
    from psycopg.rows import dict_row

    from app import gateway as gw, inbox, jobs, mail_server
    from app.config import get_settings
    from app.main import app
    get_settings.cache_clear()
    gw.set_provider(gw.FakeProvider())
    raw = psycopg.connect(DB, row_factory=dict_row, autocommit=True)
    uid = {r["email"]: str(r["id"]) for r in raw.execute("select id, email from auth.users").fetchall()}
    H = lambda e: {"Authorization": "Bearer " + jwt.encode({"sub": uid[e], "aud": "authenticated", "exp": time.time() + 3600}, "test-secret")}
    hid = raw.execute("select hospital_id from profiles where user_id=%s", (uid["owner@demo.in"],)).fetchone()["hospital_id"]
    slug = raw.execute("select slug from hospitals where id=%s", (hid,)).fetchone()["slug"]
    # an open claim the mail will name
    tag = str(time.time_ns())[-6:]
    pat = raw.execute("insert into patients (hospital_id, full_name, uhid) values (%s,'Sunil Rao',%s) returning id", (hid, "UHM" + tag)).fetchone()["id"]
    case = raw.execute("""insert into cases (hospital_id, case_number, patient_id, stage, admitted_at, claim_no)
                          values (%s,%s,%s,'claim', now() - interval '3 days', %s) returning id""",
                       (hid, "MAIL-" + tag, pat, "CLM-" + tag)).fetchone()["id"]
    # DKIM keys for the hospital's domain
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    priv = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption())
    pub = base64.b64encode(key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)).decode()
    inbox.DNS_FUNC = lambda name, timeout=5: f"v=DKIM1; k=rsa; p={pub}".encode() if name.startswith(b"s1._domainkey.") else None
    c = TestClient(app)
    owner = H("owner@demo.in")
    for s in ({"address": "desk@cityhosp.in", "kind": "staff", "name": "Desk"},
              {"address": "scanner@cityhosp.in", "kind": "scanner", "require_dkim": False},
              {"address": "@tpaone.in", "kind": "payer", "name": "TPA One"}):
        assert c.post("/senders", headers=owner, json=s).status_code == 200
    ctl = mail_server.controller("127.0.0.1", 8025)
    ctl.start()

    def send(msg: EmailMessage, sign_domain: str | None = None, rcpt: str | None = None):
        data = msg.as_bytes()
        if sign_domain:
            sig = dkim.sign(data, b"s1", sign_domain.encode(), priv, include_headers=[b"from", b"to", b"subject", b"date", b"message-id"])
            data = sig + data
        with smtplib.SMTP("127.0.0.1", 8025) as s:
            s.sendmail(msg["From"], [rcpt or msg["To"]], data)
        jobs.run_pending(ignore_delay=True)

    yield {"c": c, "raw": raw, "H": H, "hid": hid, "slug": slug, "case": str(case), "claim_no": "CLM-" + tag, "send": send, "inbox": inbox}
    ctl.stop()
    gw.set_provider(None)
    inbox.DNS_FUNC = None


def _pdf(lines):
    from tests.bundle import _pdf as p
    return p(lines + [f"ref {time.time_ns()}"])


def _mail(env, frm, subject, body, pdf_lines=None, mid=None, reply_to=None):
    m = EmailMessage(policy=__import__("email").policy.SMTP)
    m["From"], m["To"], m["Subject"], m["Date"] = frm, f"claims+{env['slug']}@in.aeternix.in", subject, formatdate()
    m["Message-ID"] = mid or make_msgid(domain=frm.split("@")[1])
    if reply_to:
        m["In-Reply-To"] = reply_to
        m["References"] = reply_to
    m.set_content(body)
    if pdf_lines:
        m.add_attachment(_pdf(pdf_lines), maintype="application", subtype="pdf", filename="report.pdf")
    return m


def _msg(env, mid):
    return env["raw"].execute("select * from inbound_messages where external_id=%s", (mid,)).fetchone()


def test_unknown_inbox_is_refused_at_smtp(env):
    m = _mail(env, "desk@cityhosp.in", "x", "y")
    with pytest.raises(smtplib.SMTPRecipientsRefused):
        with smtplib.SMTP("127.0.0.1", 8025) as s:
            s.sendmail(m["From"], ["claims+nobody@in.aeternix.in"], m.as_bytes())


def test_signed_staff_mail_lands_on_the_named_claim(env):
    m = _mail(env, "Desk <desk@cityhosp.in>", f"Docs for {env['claim_no']}", "Discharge summary attached.",
              ["DISCHARGE SUMMARY", f"Claim No: {env['claim_no']}", "Patient Name: Sunil Rao", "Final Diagnosis: Cholelithiasis"])
    env["send"](m, sign_domain="cityhosp.in")
    r = _msg(env, m["Message-ID"])
    assert r["status"] == "processed" and r["dkim"] == "pass" and str(r["case_id"]) == env["case"] and r["link_method"] == "claim_no"
    d = env["raw"].execute("select case_id, channel, effective_source, doc_type from documents where message_id=%s", (r["id"],)).fetchone()
    assert str(d["case_id"]) == env["case"] and d["channel"] == "email" and d["doc_type"] == "discharge_summary"
    env["send"](m, sign_domain="cityhosp.in")                    # the same message again: kept once
    assert env["raw"].execute("select count(*) n from inbound_messages where external_id=%s", (m["Message-ID"],)).fetchone()["n"] == 1


def test_unsigned_or_forged_mail_is_kept_but_not_opened(env):
    m = _mail(env, "desk@cityhosp.in", f"Docs for {env['claim_no']}", "x", ["DISCHARGE SUMMARY", f"Claim No: {env['claim_no']}"])
    env["send"](m)                                               # no signature
    r = _msg(env, m["Message-ID"])
    assert r["status"] == "rejected" and r["dkim"] == "none" and r["documents"] == 0
    m2 = _mail(env, "desk@cityhosp.in", "x", "y", ["DISCHARGE SUMMARY"])
    env["send"](m2, sign_domain="evil.example")                  # signed by someone else's domain
    assert _msg(env, m2["Message-ID"])["dkim"] == "fail"
    assert not env["raw"].execute("select 1 from documents where message_id=%s", (r["id"],)).fetchone()


def test_unknown_sender_is_kept_unopened_and_the_operator_told(env):
    m = _mail(env, "someone@random.org", "hi", "please see", ["DISCHARGE SUMMARY", f"Claim No: {env['claim_no']}"])
    env["send"](m)
    r = _msg(env, m["Message-ID"])
    assert r["status"] == "unknown_sender" and r["documents"] == 0
    assert env["raw"].execute("select 1 from tasks where role='operator' and title like %s", ("%someone@random.org%",)).fetchone()


def test_scanner_mail_without_identifiers_becomes_a_desk_task_then_linked_by_hand(env):
    c, owner = env["c"], env["H"]("owner@demo.in")
    m = _mail(env, "scanner@cityhosp.in", "Scan 0042", "", ["LAB REPORT", "Haemoglobin 12.1"])
    env["send"](m)
    r = _msg(env, m["Message-ID"])
    assert r["status"] == "processed" and r["case_id"] is None and r["documents"] == 1
    assert env["raw"].execute("select 1 from tasks where role='desk' and title like %s", ("%Scan 0042%",)).fetchone()
    assert c.post(f"/inbox/{r['id']}/link", headers=owner, json={"case_id": env["case"]}).status_code == 200
    assert str(env["raw"].execute("select case_id from documents where message_id=%s", (r["id"],)).fetchone()["case_id"]) == env["case"]


def test_payer_reply_in_thread_becomes_a_payer_event(env):
    first = _mail(env, "desk@cityhosp.in", f"Claim {env['claim_no']}", "Filing attached", ["FINAL BILL", f"Claim No: {env['claim_no']}"])
    env["send"](first, sign_domain="cityhosp.in")
    reply = _mail(env, "claims@tpaone.in", "Re: your claim", "QUERY LETTER\nPlease submit the indoor case papers and the ECG report.",
                  reply_to=first["Message-ID"])
    env["send"](reply, sign_domain="tpaone.in")
    r = _msg(env, reply["Message-ID"])
    assert r["status"] == "processed" and r["link_method"] == "thread" and str(r["case_id"]) == env["case"]
    ev = env["raw"].execute("select kind, source from payer_events where case_id=%s order by created_at desc limit 1", (env["case"],)).fetchone()
    assert ev["kind"] == "query"


def test_sender_rules(env):
    c, owner = env["c"], env["H"]("owner@demo.in")
    assert c.post("/senders", headers=owner, json={"address": "@gmail.com", "kind": "staff"}).status_code == 422
    assert c.post("/senders", headers=owner, json={"address": "not an address", "kind": "staff"}).status_code == 422
    assert c.post("/senders", headers=env["H"]("desk@demo.in"), json={"address": "x@y.in", "kind": "staff"}).status_code == 403
    assert c.get("/channels", headers=owner).json()["email"] == f"claims+{env['slug']}@in.aeternix.in"
