"""Engine 1 end to end on a local Postgres, with the fake model provider. Skips unless TEST_DATABASE_URL is set."""
import os
import time

import pytest

DB = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB, reason="needs TEST_DATABASE_URL")


def test_upload_reads_with_confidence_and_fills_the_verify_queue(tmp_path):
    os.environ.update(SUPABASE_URL="http://x", DATABASE_URL=DB, SUPABASE_JWT_SECRET="test-secret",
                      LOCAL_STORAGE_DIR=str(tmp_path))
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
    fake.answer("extract_fields", lambda p, im: {"doc_type": "discharge_summary", "fields": [
        {"name": "patient_name", "value": "Ravi Kumar", "page": 1, "quote": "Patient Name: Ravi Kumar", "confidence": 0.95},
        {"name": "age", "value": "41", "page": 1, "quote": "Age 41", "confidence": 0.62},           # low: to verify
        {"name": "admission_date", "value": "31/02/2026", "page": 1, "quote": "DOA 31/02/2026", "confidence": 0.99},  # invalid
    ]})
    raw = psycopg.connect(DB, row_factory=dict_row, autocommit=True)
    uid = {r["email"]: str(r["id"]) for r in raw.execute("select id, email from auth.users").fetchall()}
    H = lambda e: {"Authorization": "Bearer " + jwt.encode({"sub": uid[e], "aud": "authenticated",
                                                            "exp": time.time() + 600}, "test-secret")}
    c = TestClient(app)
    payer = raw.execute("select id from payers where name='Insurer A'").fetchone()["id"]
    cid = c.post("/cases", headers=H("desk@demo.in"), json={
        "patient_name": "Ravi Kumar", "payer_id": str(payer), "policy_number": "IA-9",
        "sum_insured": 300000, "provisional_dx": "Dengue"}).json()["id"]

    blob = pdf("admission_note") + f"{time.time()}".encode()   # unique bytes: not a duplicate of earlier runs
    r = c.post(f"/cases/{cid}/documents", headers=H("desk@demo.in"), files={"file": ("adm.pdf", blob, "application/pdf")})
    assert r.status_code == 201, r.text
    j = r.json()
    assert j["ai_status"] == "ok"
    f = {x["name"]: x for x in j["fields"]}
    assert not f["patient_name"]["needs_review"]
    # the model read an impossible date; the text layer read the real one: the text layer's value stands,
    # and the disagreement sends it to a person
    assert f["age"]["needs_review"] and f["admission_date"]["needs_review"] and "readers_disagree" in f["admission_date"]["flags"]

    q = c.get("/verify-queue", headers=H("desk@demo.in")).json()
    mine = {i["name"] for i in q["items"] if i["case_id"] == cid}
    assert {"age", "admission_date"} <= mine and "patient_name" not in mine
    assert c.get("/verify-queue", headers=H("other@x.in")).json()["items"] == [] or \
        all(i["case_id"] != cid for i in c.get("/verify-queue", headers=H("other@x.in")).json()["items"])

    # a person corrects the date: it leaves the queue, the correction is counted, the claim gets a new version
    fid = next(i["id"] for i in q["items"] if i["case_id"] == cid and i["name"] == "admission_date")
    before = len(c.get(f"/cases/{cid}/versions", headers=H("desk@demo.in")).json()["versions"])
    assert c.post(f"/fields/{fid}/confirm", headers=H("desk@demo.in"), json={"value": "28/11/2026"}).status_code == 200
    q2 = c.get("/verify-queue", headers=H("desk@demo.in")).json()
    assert fid not in {i["id"] for i in q2["items"]}
    s = c.get("/engines/ingestion", headers=H("desk@demo.in")).json()
    assert s["corrected"] >= 1 and s["sent_to_verify"] >= 2 and s["ai_read"] >= 1
    assert len(c.get(f"/cases/{cid}/versions", headers=H("desk@demo.in")).json()["versions"]) > before

    # the model call was logged with its purpose, without the prompt
    row = raw.execute("select purpose, engine, status, prompt_sha256 from model_calls where case_id=%s", (cid,)).fetchone()
    assert row["purpose"] == "extract_fields" and row["engine"] == "1 Ingestion" and row["status"] == "ok"
    gw.set_provider(None)
