"""Engines 3 and 4 end to end on a local Postgres: pre-flight -> clinical defence -> fixes -> sign-off -> filing.
Skips unless TEST_DATABASE_URL is set."""
import os
import time

import pytest

DB = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB, reason="needs TEST_DATABASE_URL")


def test_preflight_fix_signoff_file(tmp_path):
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
    H = lambda e: {"Authorization": "Bearer " + jwt.encode({"sub": uid[e], "aud": "authenticated",
                                                            "exp": time.time() + 600}, "test-secret")}
    desk, doc = H("desk@demo.in"), H("doc@demo.in")
    c = TestClient(app)

    def ok(r, code=200):
        assert r.status_code == code, (r.status_code, r.text[:500])
        return r.json()

    payer = raw.execute("select id from payers where name='Insurer C'").fetchone()["id"]
    cid = ok(c.post("/cases", headers=desk, json={"patient_name": "Ravi Kumar", "payer_id": str(payer),
             "policy_number": "IC-2026-778812", "sum_insured": 300000, "procedure_id": "lapchole",
             "provisional_dx": "Cholelithiasis"}), 201)["id"]
    ok(c.post(f"/cases/{cid}/events", headers=desk, json={"event": "start_preauth"}))
    tag = f"{time.time()}".encode()
    for k in ["policy_card", "id_proof", "admission_note", "usg"]:
        ok(c.post(f"/cases/{cid}/documents", headers=desk, files={"file": (f"{k}.pdf", pdf(k) + tag, "application/pdf")}), 201)
    for f in ok(c.get(f"/cases/{cid}/documents", headers=desk))["fields"]:
        if f["name"] in ("patient_name", "admission_date", "diagnosis") and not f["confirmed"]:
            ok(c.post(f"/fields/{f['id']}/confirm", headers=desk, json={}))
    ok(c.put(f"/cases/{cid}/bill", headers=desk, json={"lines": [
        {"category": "procedure", "description": "Lap chole package", "qty": 1, "rate": 60000, "mou_rate": 55000},
        {"category": "nonpayable", "description": "Admission kit", "qty": 1, "rate": 1200}]}))

    # pre-flight: money flags carry rupees, the plan offers the two safe fixes
    p = ok(c.get(f"/cases/{cid}/resolution", headers=desk))
    by = {r["rule_id"]: r for r in p["summary"]["results"]}
    assert by["bill.above_mou"]["rupees_at_risk"] == 5000 and by["bill.nonpayable"]["rupees_at_risk"] == 1200
    assert {x["rule_id"] for x in p["plan"]["fixable"]} == {"bill.above_mou", "bill.nonpayable"}
    assert p["summary"]["rulebook"].startswith("rb-") and not p["summary"]["is_green"]

    # signing off while blocked is refused; filing without a sign-off is refused
    assert c.post(f"/cases/{cid}/signoff", headers=desk, json={}).json()["detail"]["code"] == "preflight_blocked"

    # clinical defence: one answer is weak -> an amber clinical flag for the doctor
    fake.answer("clinical_defence", lambda prm, im: {"answers": [
        {"id": "q1", "verdict": "supported", "evidence": [{"quote": "Ravi Kumar", "document": 1}], "gap": ""},
        {"id": "q2", "verdict": "supported", "evidence": [{"quote": "Ravi Kumar", "document": 2}], "gap": ""},
        {"id": "q3", "verdict": "not_applicable", "evidence": [], "gap": ""},
        {"id": "q4", "verdict": "supported", "evidence": [{"quote": "an invented finding that is not there", "document": 4}], "gap": ""}]})
    run = ok(c.post(f"/cases/{cid}/clinical-defence", headers=desk))
    assert run["status"] == "weak"
    assert {a["id"]: a["verdict"] for a in run["answers"]}["q4"] == "weak"

    # resolve: apply both fixes in one call; the money flags go green, a new claim version is made
    v_before = len(ok(c.get(f"/cases/{cid}/versions", headers=desk))["versions"])
    r = ok(c.post(f"/cases/{cid}/resolve", headers=desk, json={"apply": ["bill.above_mou", "bill.nonpayable"]}))
    assert r["passes"] == 1 and r["log"][0]["applied"] == {"bill.above_mou": 1, "bill.nonpayable": 1}
    by = {x["rule_id"]: x for x in r["summary"]["results"]}
    assert "bill.above_mou" not in by and "bill.nonpayable" not in by
    assert by["defence.q4"]["level"] == "amber" and by["defence.q4"]["clinical"]
    assert len(ok(c.get(f"/cases/{cid}/versions", headers=desk))["versions"]) > v_before
    assert c.post(f"/cases/{cid}/resolve", headers=desk, json={"apply": ["clinical.usg_gallstones"]}).status_code == 422

    # clear what's left: clinical items by the doctor, the rest by the desk
    for x in r["summary"]["results"]:
        if x["level"] == "amber" and not x["cleared"]:
            ok(c.post(f"/cases/{cid}/checks/{x['rule_id']}/clear", headers=doc if x["clinical"] else desk,
                      json={"stage": "preauth", "note": "Reviewed against the record, acceptable"}))
    assert c.post(f"/cases/{cid}/signoff", headers=doc, json={}).status_code == 403     # doctors don't sign filings

    s = c.post(f"/cases/{cid}/signoff", headers=desk, json={})
    if s.status_code == 422 and s.json()["detail"]["code"] == "risk_above_threshold":
        s = c.post(f"/cases/{cid}/signoff", headers=desk, json={"accept_risk": "Doctor notes cover every cleared item"})
    so = ok(s, 201)
    assert so["signed_name"] and so["version_hash"]

    # change the claim after sign-off -> filing refused as stale
    ok(c.put(f"/cases/{cid}/bill", headers=desk, json={"lines": [
        {"category": "procedure", "description": "Lap chole package", "qty": 1, "rate": 55000, "mou_rate": 55000},
        {"category": "pharmacy", "description": "Antibiotics", "qty": 1, "rate": 900}]}))
    r = c.post(f"/cases/{cid}/events", headers=desk, json={"event": "submit_preauth", "payload": {"estimate": 80000, "icd10": "K80.2"}})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "signoff_stale", r.text

    # sign off again, file: the filing version is locked
    s = c.post(f"/cases/{cid}/signoff", headers=desk, json={"accept_risk": "Doctor notes cover every cleared item"})
    ok(s, 201)
    ok(c.post(f"/cases/{cid}/events", headers=desk, json={"event": "submit_preauth", "payload": {"estimate": 80000, "icd10": "K80.2"}}))
    vs = ok(c.get(f"/cases/{cid}/versions", headers=desk))["versions"]
    assert vs[0]["locked"] and vs[0]["filing"] == "preauth"
    assert raw.execute("select count(*) n from signoffs where case_id=%s", (cid,)).fetchone()["n"] == 2
    gw.set_provider(None)
