"""Guardrails on a local Postgres: run modes, outbound refusal, access log, flags and tasks as rows, fix records.
Skips unless TEST_DATABASE_URL is set."""
import json
import os
import time
from pathlib import Path

import pytest

DB = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB, reason="needs TEST_DATABASE_URL")
FIX = json.loads((Path(__file__).parent / "fixtures" / "ui_demo_sample.json").read_text())


@pytest.fixture
def env(tmp_path):
    os.environ.update(SUPABASE_URL="http://x", DATABASE_URL=DB, SUPABASE_JWT_SECRET="test-secret",
                      LOCAL_STORAGE_DIR=str(tmp_path), SIGNOFF_REQUIRED="true")
    import jwt
    import psycopg
    from fastapi.testclient import TestClient
    from psycopg.rows import dict_row

    from app import gateway as gw
    from app.config import get_settings
    from app.main import app
    get_settings.cache_clear()
    gw.set_provider(gw.FakeProvider())
    raw = psycopg.connect(DB, row_factory=dict_row, autocommit=True)
    uid = {r["email"]: str(r["id"]) for r in raw.execute("select id, email from auth.users").fetchall()}
    H = lambda e: {"Authorization": "Bearer " + jwt.encode({"sub": uid[e], "aud": "authenticated", "exp": time.time() + 600}, "test-secret")}
    c = TestClient(app)
    st = c.get("/ui/state", headers=H("owner@demo.in")).json()
    if not st["state"]:
        c.put("/ui/state", headers=H("owner@demo.in"), json={"doc": FIX["state"], "base_version": st["version"]})
    yield c, raw, H
    gw.set_provider(None)


def _new_claim(c, H, suffix, stage="in_treatment"):
    doc = json.loads(json.dumps(next(d for d in FIX["claims"] if d["stage"] == stage)))
    doc["id"] = doc["id"] + suffix
    for d in doc["docs"]:
        d["id"] = doc["id"] + "-" + d["code"]
    r = c.put(f"/ui/claims/{doc['id']}", headers=H("desk@demo.in"), json={"doc": doc, "base_version": 0})
    assert r.status_code == 200, r.text
    return doc, r.json()["case_id"]


def test_shadow_claims_never_send_and_are_never_signed_off(env):
    c, raw, H = env
    owner, desk = H("owner@demo.in"), H("desk@demo.in")
    assert c.put("/hospital/run-mode", headers=desk, json={"run_mode": "shadow"}).status_code == 403
    assert c.put("/hospital/run-mode", headers=owner, json={"run_mode": "shadow"}).status_code == 200
    try:
        doc, cid = _new_claim(c, H, "-S")
        assert raw.execute("select run_mode from cases where id=%s", (cid,)).fetchone()["run_mode"] == "shadow"
        # no sign-off in shadow
        r = c.post(f"/cases/{cid}/signoff", headers=desk, json={})
        assert r.status_code == 409 and r.json()["detail"]["code"] == "no_signoff_in_mode"
        # the desk records its own filing; the engine doesn't gate it
        assert c.get(f"/ui/engine/{doc['id']}/can-file?stage=discharge", headers=desk).json()["ok"]
        r = c.put(f"/ui/claims/{doc['id']}", headers=desk, json={"doc": {**doc, "stage": "discharge_pending"}, "base_version": 1})
        assert r.status_code == 200, r.text
        # the outbound guard refuses any send for this claim, and logs it
        from app.db import tx
        from app.run_mode import OutboundRefused, guard
        with pytest.raises(OutboundRefused), tx() as conn:
            guard(conn, hospital_id=raw.execute("select hospital_id from cases where id=%s", (cid,)).fetchone()["hospital_id"],
                  case_id=cid, channel="whatsapp", kind="verdict")
        log = raw.execute("select allowed, run_mode from outbound_log where case_id=%s order by id desc limit 1", (cid,)).fetchone()
        assert log == {"allowed": False, "run_mode": "shadow"}
    finally:
        c.put("/hospital/run-mode", headers=owner, json={"run_mode": "assist"})


def test_flags_tasks_fixes_and_access_log(env):
    c, raw, H = env
    desk, doctor = H("desk@demo.in"), H("doc@demo.in")
    doc, cid = _new_claim(c, H, "-F")
    plan = c.get(f"/cases/{cid}/resolution", headers=desk).json()
    open_flags = c.get(f"/cases/{cid}/flags?status=open", headers=desk).json()["flags"]
    non_green = [r for r in plan["summary"]["results"] if r["level"] != "green" and not r.get("cleared")]
    assert {f["rule_id"] for f in open_flags} == {r["rule_id"] for r in non_green}
    assert all(f["severity"] in ("block", "high", "medium", "low") and f["rule_version"].startswith("rb-") for f in open_flags)
    tasks = c.get("/tasks", headers=desk).json()["tasks"]
    mine = [t for t in tasks if t["case_id"] == cid]
    assert len(mine) == len(open_flags) and all(t["due_at"] for t in mine)
    assert {t["role"] for t in mine if t["kind"] == "clinical_clarification"} <= {"doctor"}

    # a second check run does not duplicate flags or tasks
    c.get(f"/cases/{cid}/resolution", headers=desk)
    assert len(c.get(f"/cases/{cid}/flags?status=open", headers=desk).json()["flags"]) == len(open_flags)

    # blocking flags can't be dismissed; an amber can, with a reason, and its task closes
    block = next((f for f in open_flags if f["severity"] == "block"), None)
    if block:
        assert c.post(f"/flags/{block['id']}/actions", headers=desk, json={"action": "dismiss", "reason": "not needed"}).status_code == 422
    amber = next((f for f in open_flags if f["severity"] != "block" and f["route"] == "desk" and f["rule_id"] != "bill.nonpayable"), None)
    if amber:
        r = c.post(f"/flags/{amber['id']}/actions", headers=desk, json={"action": "dismiss", "reason": "Checked: not applicable here"})
        assert r.status_code == 200 and r.json()["status"] == "dismissed" and r.json()["desk_action"] == "dismiss"
        assert raw.execute("select status from tasks where flag_id=%s", (amber["id"],)).fetchone()["status"] == "done"

    # a one-tap fix from the product is recorded with before, after and a citation, and closes its flag as auto_fixed
    np_flag = next((f for f in open_flags if f["rule_id"] == "bill.nonpayable"), None)
    if np_flag:
        before = doc["bill"]
        after = [{**l, "toPayer": False} if l["category"] == "nonpayable" else l for l in doc["bill"]]
        ver = raw.execute("select version from ui_claims where id=%s", (doc["id"],)).fetchone()["version"]
        assert c.put(f"/ui/claims/{doc['id']}", headers=desk, json={"doc": {**doc, "bill": after}, "base_version": ver}).status_code == 200
        assert c.post(f"/cases/{cid}/fixes", headers=desk, json={"rule_id": "bill.nonpayable", "before": before, "after": after}).status_code == 201
        c.get(f"/cases/{cid}/resolution", headers=desk)
        assert raw.execute("select status from flags where id=%s", (np_flag["id"],)).fetchone()["status"] == "auto_fixed"
        fx = raw.execute("select citation, before, after from fixes where case_id=%s", (cid,)).fetchone()
        assert fx["citation"]["source"] and fx["before"] != fx["after"]
    assert c.post(f"/cases/{cid}/fixes", headers=desk, json={"rule_id": "clinical.los", "before": {}, "after": {}}).status_code == 422

    # every read of the claim is in the access log, with ids only
    time.sleep(0.5)
    rows = raw.execute("select method, path, case_id, ui_claim_id, role from access_log where case_id=%s or ui_claim_id=%s",
                       (cid, doc["id"])).fetchall()
    assert any(r["method"] == "GET" and str(r["case_id"]) == cid for r in rows)
    assert any(r["ui_claim_id"] == doc["id"] and r["method"] == "PUT" for r in rows)
    assert not any(doc["patient"]["name"].split()[0] in r["path"] for r in rows)
    with pytest.raises(Exception):
        raw.execute("delete from access_log where case_id=%s", (cid,))


def test_shadow_exceptions_are_written_and_limited(env):
    """D-001: only receipts and login codes pass in shadow; nothing passes in replay; everything else is refused."""
    from app import run_mode
    from app.db import tx
    c, raw, H = env
    assert set(run_mode.SHADOW_EXCEPTIONS) == {"receipt", "login_code"}
    hid = raw.execute("select hospital_id from profiles limit 1").fetchone()["hospital_id"]
    with tx() as cx:
        for kind in ("receipt", "login_code"):
            run_mode.guard(cx, hospital_id=str(hid), case_id=None, channel="whatsapp", kind=kind, mode="shadow")
            with pytest.raises(run_mode.OutboundRefused):
                run_mode.guard(cx, hospital_id=str(hid), case_id=None, channel="whatsapp", kind=kind, mode="replay")
        for kind in ("verdict", "clock_alert", "digest", "draft_reply", "filing"):
            with pytest.raises(run_mode.OutboundRefused):
                run_mode.guard(cx, hospital_id=str(hid), case_id=None, channel="whatsapp", kind=kind, mode="shadow")
    r = raw.execute("""select reason from outbound_log where kind='receipt' and run_mode='shadow' and allowed order by id desc limit 1""").fetchone()
    assert r["reason"] == "shadow exception D-001"
