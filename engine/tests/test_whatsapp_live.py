"""WhatsApp (Meta Cloud API) against a fake Graph API: signed webhooks only, registered numbers only, documents to the
right claim (reply context, caption, or the follow-up answer), receipts inside the 24 h window, templates through the
run-mode guard, delivery statuses. Skips unless TEST_DATABASE_URL is set."""
import hashlib
import hmac
import json
import os
import time

import httpx
import pytest

DB = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB, reason="needs TEST_DATABASE_URL")
SECRET = "app-secret"


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    os.environ.update(SUPABASE_URL="http://x", DATABASE_URL=DB, SUPABASE_JWT_SECRET="test-secret",
                      LOCAL_STORAGE_DIR=str(tmp_path_factory.mktemp("store")), SIGNOFF_REQUIRED="false",
                      WHATSAPP_TOKEN="tok", WHATSAPP_APP_SECRET=SECRET, WHATSAPP_PHONE_NUMBER_ID="PNID", WHATSAPP_VERIFY_TOKEN="vt",
                      WHATSAPP_API_BASE="https://graph.test/v0")
    import jwt
    import psycopg
    from fastapi.testclient import TestClient
    from psycopg.rows import dict_row

    from app import gateway as gw, jobs, whatsapp
    from app.config import get_settings
    from app.main import app
    get_settings.cache_clear()
    gw.set_provider(gw.FakeProvider())
    raw = psycopg.connect(DB, row_factory=dict_row, autocommit=True)
    uid = {r["email"]: str(r["id"]) for r in raw.execute("select id, email from auth.users").fetchall()}
    H = lambda e, extra=None: {"Authorization": "Bearer " + jwt.encode({"sub": uid[e], "aud": "authenticated", "exp": time.time() + 3600}, "test-secret"),
                               **(extra or {})}
    hid = raw.execute("select hospital_id from profiles where user_id=%s", (uid["owner@demo.in"],)).fetchone()["hospital_id"]
    other = raw.execute("select id from hospitals where id<>%s limit 1", (hid,)).fetchone()["id"]
    tag = str(time.time_ns())[-6:]
    pat = raw.execute("insert into patients (hospital_id, full_name, uhid) values (%s,'Kiran Bose',%s) returning id", (hid, "UHW" + tag)).fetchone()["id"]
    case = raw.execute("""insert into cases (hospital_id, case_number, patient_id, stage, admitted_at, claim_no)
                          values (%s,%s,%s,'claim', now() - interval '2 days', %s) returning id""", (hid, "WA-" + tag, pat, "CLW-" + tag)).fetchone()["id"]
    desk, both, stranger = "+9198" + tag + "01", "+9198" + tag + "02", "+9198" + tag + "03"
    c = TestClient(app)
    owner = H("owner@demo.in")
    for n in (desk, both):
        assert c.post("/senders", headers=owner, json={"channel": "whatsapp", "address": n, "kind": "staff", "name": "Desk"}).status_code == 200
    raw.execute("insert into registered_senders (hospital_id, channel, address, kind) values (%s,'whatsapp',%s,'staff')", (other, both))
    sent, media = [], {}

    def fake_http(method, url, **kw):
        req = httpx.Request(method, url)
        if method == "POST" and url.endswith("/PNID/messages"):
            mid = f"wamid.OUT{len(sent)}"
            sent.append({**kw["json"], "_id": mid})
            return httpx.Response(200, json={"messages": [{"id": mid}]}, request=req)
        if method == "GET" and url.startswith("https://graph.test/v0/"):
            return httpx.Response(200, json={"url": f"https://cdn.test/{url.rsplit('/', 1)[1]}", "mime_type": media[url.rsplit('/', 1)[1]][1]}, request=req)
        if method == "GET" and url.startswith("https://cdn.test/"):
            return httpx.Response(200, content=media[url.rsplit("/", 1)[1]][0], request=req)
        return httpx.Response(404, request=req)
    whatsapp.http = fake_http

    def post(body):
        b = json.dumps(body).encode()
        sig = "sha256=" + hmac.new(SECRET.encode(), b, hashlib.sha256).hexdigest()
        r = c.post("/whatsapp/webhook", content=b, headers={"X-Hub-Signature-256": sig, "Content-Type": "application/json"})
        jobs.run_pending(ignore_delay=True)
        return r

    def msg(frm, mid, kind="text", text=None, media_id=None, filename=None, context=None):
        m = {"from": frm.lstrip("+"), "id": mid, "timestamp": str(int(time.time())), "type": kind}
        if kind == "text":
            m["text"] = {"body": text}
        else:
            m[kind] = {"id": media_id, "mime_type": "application/pdf", **({"caption": text} if text else {}), **({"filename": filename} if filename else {})}
        if context:
            m["context"] = {"id": context}
        return {"entry": [{"changes": [{"value": {"messages": [m]}}]}]}

    yield dict(c=c, raw=raw, H=H, hid=str(hid), case=str(case), claim_no="CLW-" + tag, uhid="UHW" + tag, desk=desk, both=both, stranger=stranger,
               post=post, msg=msg, sent=sent, media=media, tag=tag, whatsapp=whatsapp)
    gw.set_provider(None)


def _pdf(lines):
    from tests.bundle import _pdf as p
    return p(lines + [f"ref {time.time_ns()}"])


def _in(env, mid):
    return env["raw"].execute("select * from inbound_messages where channel='whatsapp' and external_id=%s", (mid,)).fetchone()


def test_webhook_verification_and_signature(env):
    c = env["c"]
    assert c.get("/whatsapp/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "vt", "hub.challenge": "42"}).text == "42"
    assert c.get("/whatsapp/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "no", "hub.challenge": "42"}).status_code == 403
    body = json.dumps(env["msg"](env["desk"], "wamid.FORGED", text="hi")).encode()
    assert c.post("/whatsapp/webhook", content=body, headers={"X-Hub-Signature-256": "sha256=00"}).status_code == 401
    assert c.post("/whatsapp/webhook", content=body).status_code == 401
    assert _in(env, "wamid.FORGED") is None


def test_pdf_with_claim_number_lands_on_the_claim_with_a_receipt(env):
    env["media"]["M1"] = (_pdf(["DISCHARGE SUMMARY", "Patient Name: Kiran Bose", f"Date of Admission: 01/11/2026"]), "application/pdf")
    n = len(env["sent"])
    assert env["post"](env["msg"](env["desk"], "wamid.A1", kind="document", media_id="M1", filename="ds.pdf",
                                  text=f"for claim no: {env['claim_no']}")).status_code == 200
    m = _in(env, "wamid.A1")
    assert m["status"] == "processed" and str(m["case_id"]) == env["case"] and m["link_method"] == "claim_no" and m["documents"] == 1
    assert env["raw"].execute("select doc_type, channel from documents where message_id=%s", (m["id"],)).fetchone()["channel"] == "whatsapp"
    assert "Added 1 document" in env["sent"][n]["text"]["body"]


def test_photo_without_identifiers_asks_then_the_answer_links_it(env):
    env["media"]["M2"] = (_pdf(["LAB REPORT", "Haemoglobin 11.9"]), "application/pdf")
    n = len(env["sent"])
    env["post"](env["msg"](env["desk"], "wamid.B1", kind="document", media_id="M2"))
    m = _in(env, "wamid.B1")
    assert m["case_id"] is None and m["documents"] == 1 and "Which claim" in env["sent"][n]["text"]["body"]
    env["post"](env["msg"](env["desk"], "wamid.B2", text=f"UHID: {env['uhid']}"))
    assert str(_in(env, "wamid.B1")["case_id"]) == env["case"] and _in(env, "wamid.B1")["link_method"] == "followup"
    assert str(env["raw"].execute("select case_id from documents where message_id=%s", (m["id"],)).fetchone()["case_id"]) == env["case"]


def test_reply_to_our_claim_message_goes_to_that_claim(env):
    from app.db import tx
    with tx() as c:
        out = env["whatsapp"].send(c, hospital_id=env["hid"], to=env["desk"], template="claim_card",
                                   params=[env["claim_no"], "Kiran Bose", "2 items to fix", "https://x/c/1"], kind="verdict", case_id=env["case"])
    assert out["status"] == "sent"
    tpl = env["sent"][-1]
    assert tpl["type"] == "template" and tpl["template"]["name"] == "claim_card" and len(tpl["template"]["components"][0]["parameters"]) == 4
    env["media"]["M3"] = (_pdf(["ECG REPORT", "Sinus rhythm"]), "application/pdf")
    env["post"](env["msg"](env["desk"], "wamid.C1", kind="document", media_id="M3", context=out["external_id"]))
    m = _in(env, "wamid.C1")
    assert m["link_method"] == "reply" and str(m["case_id"]) == env["case"]


def test_unknown_number_is_kept_unread(env):
    env["media"]["M4"] = (_pdf(["DISCHARGE SUMMARY", f"Claim No: {env['claim_no']}"]), "application/pdf")
    env["post"](env["msg"](env["stranger"], "wamid.D1", kind="document", media_id="M4"))
    m = _in(env, "wamid.D1")
    assert m["status"] == "unknown_sender" and m["hospital_id"] is None and "unread" in m["reason"]
    assert not env["raw"].execute("select 1 from documents where message_id=%s", (m["id"],)).fetchone()
    ops = env["H"]("ops@aeternix.in")
    assert any(x["id"] == str(m["id"]) for x in env["c"].get("/whatsapp/unknown", headers=ops).json())
    assert env["c"].get("/whatsapp/unknown", headers=env["H"]("owner@demo.in")).status_code == 403


def test_number_in_two_hospitals_must_say_which(env):
    n = len(env["sent"])
    env["post"](env["msg"](env["both"], "wamid.E1", text="hello"))
    assert _in(env, "wamid.E1")["status"] == "unknown_sender" and "#demo-hospital" in env["sent"][n]["text"]["body"]
    env["post"](env["msg"](env["both"], "wamid.E2", text=f"#demo-hospital claim no: {env['claim_no']}"))
    m = _in(env, "wamid.E2")
    assert str(m["hospital_id"]) == env["hid"] and m["status"] == "processed"


def test_templates_respect_run_mode_and_statuses_update(env):
    from app import run_mode
    from app.db import tx
    raw = env["raw"]
    raw.execute("update cases set run_mode='shadow' where id=%s", (env["case"],))
    n = len(env["sent"])
    try:
        with tx() as c:
            with pytest.raises(run_mode.OutboundRefused):
                env["whatsapp"].send(c, hospital_id=env["hid"], to=env["desk"], template="clock_alert",
                                     params=[env["claim_no"], "final approval", "in 30 minutes"], kind="clock_alert", case_id=env["case"])
    finally:
        raw.execute("update cases set run_mode='assist' where id=%s", (env["case"],))
    assert len(env["sent"]) == n                                      # nothing left
    assert raw.execute("select status from outbound_messages where case_id=%s and kind='clock_alert' order by created_at desc limit 1",
                       (env["case"],)).fetchone()["status"] == "refused"
    with tx() as c:
        with pytest.raises(ValueError):
            env["whatsapp"].send(c, hospital_id=env["hid"], to=env["desk"], template="clock_alert", params=["x"], kind="clock_alert")
        out = env["whatsapp"].send(c, hospital_id=env["hid"], to=env["desk"], template="clock_alert",
                                   params=[env["claim_no"], "final approval", "in 30 minutes"], kind="clock_alert", case_id=env["case"])
    st = lambda s, **kw: {"entry": [{"changes": [{"value": {"statuses": [{"id": out["external_id"], "status": s, **kw}]}}]}]}
    env["post"](st("delivered"))
    env["post"](st("read"))
    env["post"](st("delivered"))                                      # out of order: never goes backwards
    assert raw.execute("select status from outbound_messages where external_id=%s", (out["external_id"],)).fetchone()["status"] == "read"
    env["post"](st("failed", errors=[{"code": 131026, "title": "Message undeliverable"}]))
    r = raw.execute("select status, error from outbound_messages where external_id=%s", (out["external_id"],)).fetchone()
    assert r["status"] == "failed" and "131026" in r["error"]
