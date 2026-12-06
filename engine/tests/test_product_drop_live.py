"""Drop a claim: papers fill the claim, conflicts and duplicates show, bill lines and dates land. Needs TEST_DATABASE_URL."""
import os
import random
import sys
import time
from pathlib import Path

import pytest

DB = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB, reason="needs TEST_DATABASE_URL")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))


def test_drop_a_claim(tmp_path):
    os.environ.update(SUPABASE_URL="http://x", DATABASE_URL=DB, SUPABASE_JWT_SECRET="test-secret", LOCAL_STORAGE_DIR=str(tmp_path / "s"))
    import jwt
    import psycopg
    from fastapi.testclient import TestClient

    import demo_pack
    from app.config import get_settings
    from app.main import app
    get_settings.cache_clear()
    raw = psycopg.connect(DB, autocommit=True)
    uid = {e: str(i) for i, e in raw.execute("select id, email from auth.users").fetchall()}
    H = lambda e: {"Authorization": "Bearer " + jwt.encode({"sub": uid[e], "aud": "authenticated", "exp": time.time() + 3600}, "test-secret")}
    c = TestClient(app)
    rng = random.Random(time.time_ns())
    clean = demo_pack.pack(1, rng, tmp_path / "p")
    bad = demo_pack.pack(2, rng, tmp_path / "p", wrong_patient=True)
    files = lambda d: [("files", (f.name, f.read_bytes(), "application/pdf")) for f in sorted(d.glob("*.pdf"))]

    assert c.post("/product/drop/read", headers=H("owner@demo.in"), files=files(clean)).status_code == 403
    r = c.post("/product/drop/read", headers=H("desk@demo.in"), files=files(clean))
    assert r.status_code == 200, r.text
    d = r.json()
    p = d["prefill"]
    assert p["patient_name"] and p["policy_number"] and p["payer_id"] and p["icd10"] and not d["conflicts"] and not d["duplicates"]
    assert p["room_rule"]["kind"] == "pctSI" and any(l["category"] == "nonpayable" for l in p["bill_lines"])
    assert d["suggested_stage"] == "discharge"

    body = {k: v for k, v in p.items() if v is not None and k not in ("dob_from_age", "uhid")} | {"stage": "discharge"}
    s = c.post("/product/drop/start", headers=H("desk@demo.in"), json=body)
    assert s.status_code == 201, s.text
    cid = s.json()["id"]
    for f in sorted(clean.glob("*.pdf")):
        assert c.post(f"/cases/{cid}/documents", headers=H("desk@demo.in"), files={"file": (f.name, f.read_bytes(), "application/pdf")}).status_code == 201
    a = c.post(f"/product/drop/{cid}/confirm-agreed", headers=H("desk@demo.in")).json()
    assert a["confirmed"] >= 3 and not a["left"]
    one = c.get(f"/product/claims/{cid}", headers=H("desk@demo.in")).json()
    assert one["stage"] == "discharge" and str(one["admitted_at"])[:10] == p["admitted_on"]
    assert len(c.get(f"/cases/{cid}/bill", headers=H("desk@demo.in")).json()["lines"]) == len(p["bill_lines"])

    # the same papers again: caught as duplicates before any claim is made
    again = c.post("/product/drop/read", headers=H("desk@demo.in"), files=files(clean)).json()
    assert len(again["duplicates"]) == 3 and again["duplicates"][0]["case_id"] == cid
    # another patient's paper in the pack: a red conflict
    w = c.post("/product/drop/read", headers=H("desk@demo.in"), files=files(bad)).json()
    assert any(x["field"] == "patient_name" and x["severity"] == "red" for x in w["conflicts"])
