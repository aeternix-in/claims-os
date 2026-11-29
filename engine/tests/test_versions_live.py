"""Claim Record versions against a local Postgres. Skips unless TEST_DATABASE_URL is set."""
import os
import time

import pytest

from app import versions as v

DB = os.environ.get("TEST_DATABASE_URL")


def test_diff_is_flat_and_nested():
    a = {"case": {"stage": "admitted", "estimate": None}, "bill": []}
    b = {"case": {"stage": "preauth", "estimate": "80000"}, "bill": [{"x": 1}]}
    paths = {c["path"] for c in v.diff(a, b)}
    assert paths == {"case.stage", "case.estimate", "bill"}
    assert v.diff(None, b)[0]["to"] == "created"
    assert v.diff(b, b) == []


@pytest.mark.skipif(not DB, reason="needs TEST_DATABASE_URL")
def test_versions_lock_on_filing_and_chain_verifies():
    os.environ.update(SUPABASE_URL="http://x", DATABASE_URL=DB, SUPABASE_JWT_SECRET="test-secret")
    import jwt
    import psycopg
    from fastapi.testclient import TestClient
    from psycopg.rows import dict_row

    from app.main import app
    raw = psycopg.connect(DB, row_factory=dict_row, autocommit=True)
    uid = {r["email"]: str(r["id"]) for r in raw.execute("select id, email from auth.users").fetchall()}
    H = lambda e: {"Authorization": "Bearer " + jwt.encode({"sub": uid[e], "aud": "authenticated",
                                                            "exp": time.time() + 600}, "test-secret")}
    c = TestClient(app)
    payer = raw.execute("select id from payers where name='Insurer B'").fetchone()["id"]
    cid = c.post("/cases", headers=H("desk@demo.in"), json={
        "patient_name": "Version Test", "payer_id": str(payer), "policy_number": "VB-1",
        "sum_insured": 200000, "provisional_dx": "Dengue"}).json()["id"]

    r = c.get(f"/cases/{cid}/versions", headers=H("desk@demo.in")).json()
    assert len(r["versions"]) == 1 and r["versions"][0]["reason"] == "admit" and r["chain"]["ok"]

    c.post(f"/cases/{cid}/events", headers=H("desk@demo.in"), json={"event": "start_preauth"})
    vs = c.get(f"/cases/{cid}/versions", headers=H("desk@demo.in")).json()["versions"]
    assert vs[0]["version"] == 2 and any(ch["path"] == "case.stage" for ch in vs[0]["changed"])

    # another hospital can't see them
    assert c.get(f"/cases/{cid}/versions", headers=H("other@x.in")).status_code == 404

    # a version can never be edited, locked or not
    with pytest.raises(psycopg.errors.RaiseException):
        raw.execute("update claim_versions set reason='x' where case_id=%s", (cid,))

    # filing locks the version that went out (direct record, as the gate needs documents in this flow)
    from app.db import tx
    with tx() as conn:
        row = v.record(conn, hospital_id=raw.execute("select hospital_id from cases where id=%s", (cid,)).fetchone()["hospital_id"],
                       case_id=cid, reason="submit_preauth")
    assert row["locked"] and row["filing"] == "preauth"

    d = c.get(f"/cases/{cid}/versions/1/diff/2", headers=H("desk@demo.in")).json()
    assert any(ch["path"] == "case.stage" for ch in d["changes"])
    assert c.get(f"/cases/{cid}/versions", headers=H("desk@demo.in")).json()["chain"] == {"ok": True, "versions": 3, "broken_at": None}
