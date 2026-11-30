"""Engine 6 end to end on a product claim (local Postgres, fake model). Skips unless TEST_DATABASE_URL is set."""
import json
import os
import time
from pathlib import Path

import pytest

DB = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB, reason="needs TEST_DATABASE_URL")
FIX = json.loads((Path(__file__).parent / "fixtures" / "ui_demo_sample.json").read_text())


def test_query_reply_with_citations_signoff_and_learning(tmp_path):
    os.environ.update(SUPABASE_URL="http://x", DATABASE_URL=DB, SUPABASE_JWT_SECRET="test-secret",
                      LOCAL_STORAGE_DIR=str(tmp_path), SIGNOFF_REQUIRED="true")
    import jwt
    import psycopg
    from fastapi.testclient import TestClient
    from psycopg.rows import dict_row

    from app import gateway as gw
    from app.config import get_settings
    from app.main import app
    from tests.sample_docs import pdf
    get_settings.cache_clear()
    fake = gw.FakeProvider()
    gw.set_provider(fake)
    raw = psycopg.connect(DB, row_factory=dict_row, autocommit=True)
    uid = {r["email"]: str(r["id"]) for r in raw.execute("select id, email from auth.users").fetchall()}
    H = lambda e: {"Authorization": "Bearer " + jwt.encode({"sub": uid[e], "aud": "authenticated", "exp": time.time() + 600}, "test-secret")}
    desk, doctor = H("desk@demo.in"), H("doc@demo.in")
    c = TestClient(app)
    st = c.get("/ui/state", headers=H("owner@demo.in")).json()
    if not st["state"]:
        c.put("/ui/state", headers=H("owner@demo.in"), json={"doc": FIX["state"], "base_version": st["version"]})

    doc = json.loads(json.dumps(next(d for d in FIX["claims"] if d["stage"] == "in_treatment")))
    doc["id"] += "-Q"
    for d in doc["docs"]:
        d["id"] = doc["id"] + "-" + d["code"]
    doc["queries"] = [{"id": doc["id"] + "-q1", "stage": "preauth", "code": "Q2", "status": "open", "raisedAt": 0, "dueAt": 0,
                       "text": "Please justify the admission with investigation reports and send the histopathology report."}]
    assert c.put(f"/ui/claims/{doc['id']}", headers=desk, json={"doc": doc, "base_version": 0}).status_code == 200
    inv = next(d["id"] for d in doc["docs"] if d["code"] == "investigations")
    tag = f"{time.time()}".encode()
    r = c.post("/ui/files", headers=desk, data={"claim_id": doc["id"], "doc_id": inv},
               files={"file": ("usg.pdf", pdf("usg") + tag, "application/pdf")})
    assert r.status_code == 201, r.text

    fake.answer("split_query", lambda p, im: {"asks": [
        {"text": "Justify the admission with investigation reports", "label": "clinical_clarification", "evidence_needed": "investigation reports"},
        {"text": "Send the histopathology report", "label": "missing_document", "evidence_needed": "the histopathology report"}]})

    def draft_answer(prompt, im):
        assert "=== D0:" in prompt and "you may cite only" in prompt
        ref = next(line.split(":")[0].replace("=== ", "") for line in prompt.splitlines() if line.startswith("=== D") and "investigation" in line)
        return {"subject": "Reply to your query", "answers": [
            {"ask_no": 1, "attachments": [ref], "needs_input": False, "sentences": [
                {"s": "The ultrasound shows a distended gall bladder.", "courtesy": False,
                 "cites": [{"ref": ref, "page": 1, "quote": "Gall bladder distended"}]},
                {"s": "Liver function tests were normal.", "courtesy": False, "cites": [{"ref": ref, "page": 1, "quote": "LFT normal"}]}]},
            {"ask_no": 2, "attachments": [], "needs_input": True, "sentences": []}]}
    fake.answer("draft_reply", draft_answer)
    fake.answer("check_draft", lambda p, im: {"results": [{"i": 0, "supported": True}]})

    r = c.post(f"/ui/engine/{doc['id']}/queries/{doc['id']}-q1/draft", headers=desk)
    assert r.status_code == 201, r.text
    d = r.json()
    assert d["signoff_role"] == "doctor" and d["labels"] == ["clinical_clarification", "missing_document"]
    assert [x["why"] for x in d["removed"]] == ["no citation found in the record"]        # the invented LFT sentence
    assert "distended gall bladder" in d["body"] and "LFT" not in d["body"]
    assert "We will send the histopathology report separately." in d["body"]
    cid = raw.execute("select id from cases where ui_claim_id=%s", (doc["id"],)).fetchone()["id"]
    asks = raw.execute("select ask_no, status from query_asks where case_id=%s order by ask_no", (cid,)).fetchall()
    assert [a["status"] for a in asks] == ["answered", "needs_input"]
    assert raw.execute("select count(*) n from tasks where case_id=%s and kind='missing_document' and status='open'", (cid,)).fetchone()["n"] >= 1

    # the desk can't sign a clinical reply; an uncited edit can't be signed; the doctor signs the clean one
    assert c.post(f"/query-replies/{d['id']}/signoff", headers=desk).status_code == 403
    e = c.post(f"/query-replies/{d['id']}/edit", headers=desk, json={"body": d["body"] + "\n3. The patient is diabetic since 2019."}).json()
    assert e["uncited"] and e["draft_version"] == 2
    r = c.post(f"/query-replies/{e['id']}/signoff", headers=doctor)
    assert r.status_code == 422 and r.json()["detail"]["code"] == "uncited_sentence"
    clean = c.post(f"/query-replies/{d['id']}/edit", headers=desk, json={"body": d["body"].replace("Dear Sir/Madam,", "Dear Sir,")}).json()
    assert c.post(f"/query-replies/{clean['id']}/signoff", headers=doctor).status_code == 200

    # sent with a small edit: edit_ratio is recorded; the payer accepts; it becomes precedent
    sent = c.post(f"/query-replies/{clean['id']}/sent", headers=desk, json={"body": clean["body"] + "\nRegards"}).json()
    assert 0 < float(sent["edit_ratio"]) < 0.2 and sent["sent_body_sha256"]
    assert c.post(f"/query-replies/{clean['id']}/outcome", headers=desk, json={"outcome": "accepted"}).json()["outcome"] == "accepted"
    assert raw.execute("select embedding is not null as e from query_replies where id=%s", (clean["id"],)).fetchone()["e"]

    # a second query asking the same thing escalates to the desk head
    ver = raw.execute("select version from ui_claims where id=%s", (doc["id"],)).fetchone()["version"]
    doc["queries"].append({**doc["queries"][0], "id": doc["id"] + "-q2"})
    assert c.put(f"/ui/claims/{doc['id']}", headers=desk, json={"doc": doc, "base_version": ver}).status_code == 200
    assert c.post(f"/ui/engine/{doc['id']}/queries/{doc['id']}-q2/draft", headers=desk).status_code == 201
    assert raw.execute("select count(*) n from tasks where case_id=%s and kind='payer_escalation'", (cid,)).fetchone()["n"] >= 1
    gw.set_provider(None)
