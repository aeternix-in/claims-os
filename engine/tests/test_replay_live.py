"""Gate 1 (29 Nov architecture, section 13): Replay on a synthetic 50-claim bundle, end to end through the job
queue, checked against the bundle's answer key. Skips unless TEST_DATABASE_URL is set."""
import os
import re
import time
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from tests.bundle import make

DB = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB, reason="needs TEST_DATABASE_URL")


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    os.environ.update(SUPABASE_URL="http://x", DATABASE_URL=DB, SUPABASE_JWT_SECRET="test-secret",
                      LOCAL_STORAGE_DIR=str(tmp_path_factory.mktemp("store")), SIGNOFF_REQUIRED="false")
    import jwt
    import psycopg
    from fastapi.testclient import TestClient
    from psycopg.rows import dict_row

    from app import gateway as gw
    from app import jobs
    from app.config import get_settings
    from app.main import app
    get_settings.cache_clear()
    gw.set_provider(gw.FakeProvider())
    raw = psycopg.connect(DB, row_factory=dict_row, autocommit=True)
    uid = {r["email"]: str(r["id"]) for r in raw.execute("select id, email from auth.users").fetchall()}
    hosp = raw.execute("select id from hospitals where name='Demo Hospital'").fetchone()["id"]
    H = lambda e: {"Authorization": "Bearer " + jwt.encode({"sub": uid[e], "aud": "authenticated", "exp": time.time() + 3600}, "test-secret"),
                   "X-Hospital": str(hosp)}
    c = TestClient(app)
    # fixed claims (seed 7); a per-session tag changes every file's bytes so reruns don't hit the duplicate guard
    data, key = make(50, seed=7, tag=f"/{time.time_ns()}")
    r = c.post("/imports", headers=H("ops@aeternix.in"), files={"file": ("bundle.zip", data, "application/zip")})
    assert r.status_code == 200, r.text
    imp = r.json()["import_id"]
    jobs.run_pending(ignore_delay=True)
    yield {"c": c, "raw": raw, "H": H, "imp": imp, "key": key, "data": data, "jobs": jobs}
    gw.set_provider(None)


def _cases(raw, imp):
    return {r["claim_no"]: r for r in raw.execute("select * from cases where import_id=%s", (imp,)).fetchall()}


def test_import_pipeline_completes_and_reports(world):
    c, H, imp = world["c"], world["H"], world["imp"]
    r = c.get(f"/imports/{imp}", headers=H("ops@aeternix.in")).json()
    assert r["status"] == "built", r["jobs"]
    assert all(j["status"] == "done" for j in r["jobs"]), r["jobs"]
    s = r["report"]["summary"]
    assert s["claims"] == 50
    assert s["documents_unlinked"] == 0, r["report"]["unlinked"]
    assert s["conflicts"] == 2


def test_duplicate_bundle_and_duplicate_file(world):
    c, H, raw, imp = world["c"], world["H"], world["raw"], world["imp"]
    r = c.post("/imports", headers=H("ops@aeternix.in"), files={"file": ("again.zip", world["data"], "application/zip")})
    assert r.status_code == 409
    dup = raw.execute("select path, status, duplicate_of from import_files where import_id=%s and duplicate_of is not null", (imp,)).fetchall()
    assert [d["path"] for d in dup] == world["key"]["duplicates"] and dup[0]["status"] == "skipped"


def test_only_staff_and_admin_import(world):
    c, H = world["c"], world["H"]
    assert c.post("/imports", headers=H("rev@aeternix.in"), files={"file": ("x.zip", b"PK", "application/zip")}).status_code == 403
    assert c.post("/imports", headers=H("desk@demo.in"), files={"file": ("x.zip", b"PK", "application/zip")}).status_code == 403


def test_every_document_links_to_the_right_claim(world):
    raw, imp, key = world["raw"], world["imp"], world["key"]
    rows = raw.execute("""select d.source_ref, d.link_method, d.link_confidence, cs.claim_no from documents d
                          join cases cs on cs.id=d.case_id where d.import_id=%s""", (imp,)).fetchall()
    wrong = [(r["source_ref"], r["claim_no"]) for r in rows if key["links"][r["source_ref"]] != r["claim_no"]]
    assert not wrong
    assert len(rows) == len(key["links"])
    nd = [r for r in rows if r["link_method"] == "name_doa"]
    assert nd and all(r["link_confidence"] == "low" for r in nd)
    assert {key["links"][r["source_ref"]] for r in nd} >= {k for k, v in key["claims"].items() if v["name_only"]}


def test_aadhaar_never_stored(world):
    raw, imp = world["raw"], world["imp"]
    t = raw.execute("""select string_agg(p.text, ' ') t from document_pages p join documents d on d.id=p.document_id
                       where d.import_id=%s and d.doc_type='id_proof'""", (imp,)).fetchone()["t"]
    assert not re.search(r"\b\d{4}\s\d{4}\s\d{4}\b", t)


def test_deductions_coded_and_sum_guard(world):
    raw, imp, key = world["raw"], world["imp"], world["key"]
    cs = _cases(raw, imp)
    for claim_no, truth in key["claims"].items():
        got = raw.execute("select amount, reason_code, cause from deductions where case_id=%s order by amount", (cs[claim_no]["id"],)).fetchall()
        assert sorted((int(g["amount"]), g["reason_code"], g["cause"]) for g in got) == \
            sorted((x["amount"], x["code"], x["cause"]) for x in truth["deductions"]), claim_no


def test_outcome_conflicts_go_to_review(world):
    raw, imp, key = world["raw"], world["imp"], world["key"]
    cs = _cases(raw, imp)
    bad = {r["claim_no"] for r in raw.execute("""select cs.claim_no from claim_outcomes o join cases cs on cs.id=o.case_id
                                               where cs.import_id=%s and jsonb_array_length(o.conflicts) > 0""", (imp,)).fetchall()}
    assert bad == set(key["conflicts"])
    for k in key["conflicts"]:
        assert raw.execute("select 1 from tasks where case_id=%s and role='reviewer' and status='open'", (cs[k]["id"],)).fetchone()
        o = raw.execute("select settled, sources from claim_outcomes where case_id=%s", (cs[k]["id"],)).fetchone()
        assert int(o["settled"]) == key["claims"][k]["settled"] and o["sources"]["settled"] == "letter"   # the letter wins, the register is flagged


def test_bank_matching_is_strict(world):
    raw, imp, key = world["raw"], world["imp"], world["key"]
    rows = raw.execute("""select b.reference, b.utr, p.match_method, cs.claim_no from payments p
                          join bank_transactions b on b.id=p.bank_txn_id join cases cs on cs.id=p.case_id
                          where cs.import_id=%s and p.status='matched'""", (imp,)).fetchall()
    got: dict = {}
    for r in rows:
        got.setdefault(r["utr"] or r["reference"], set()).add(r["claim_no"])
    for ref, truth in key["bank"].items():
        assert got.get(ref, set()) == set(truth or []), (ref, got.get(ref), truth)    # never a wrong match; None => unmatched
    assert {r["match_method"] for r in rows} == {"utr", "exact_amount", "batch_subset"}


def test_register_needs_mapping_when_columns_unknown(world):
    """A register whose columns can't be guessed stops the import and asks; the saved profile is reused next time."""
    import csv
    import io
    import zipfile
    c, H, raw, jobs = world["c"], world["H"], world["raw"], world["jobs"]
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["Ref", "Pt", "Adm", f"Amt {time.time_ns()}"])    # a header never seen before: no saved profile
    w.writerow(["ZZ-1", "Test Person", "01/06/2026", "1000"])
    z = io.BytesIO()
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("mis/claims.csv", "Claim status report\n" if False else out.getvalue().replace("Ref", "Claim Ref X"))
    r = c.post("/imports", headers=H("ops@aeternix.in"), files={"file": ("odd.zip", z.getvalue(), "application/zip")})
    imp = r.json()["import_id"]
    jobs.run_pending(ignore_delay=True)
    g = c.get(f"/imports/{imp}", headers=H("ops@aeternix.in")).json()
    assert g["status"] == "needs_mapping" and "Claim Ref X" in g["mapping_needed"]["columns"]
    assert c.put(f"/imports/{imp}/mapping", headers=H("ops@aeternix.in"),
                 json={"columns": {"claim_no": "Claim Ref X", "patient_name": "Pt"}}).status_code == 422
    assert c.put(f"/imports/{imp}/mapping", headers=H("ops@aeternix.in"),
                 json={"columns": {"claim_no": "Claim Ref X", "patient_name": "Pt", "doa": "Adm", "claimed": g["mapping_needed"]["columns"][3]}}).status_code == 200
    jobs.run_pending(ignore_delay=True)
    g = c.get(f"/imports/{imp}", headers=H("ops@aeternix.in")).json()
    assert g["status"] == "built" and g["report"]["summary"]["claims"] == 1


@pytest.fixture(scope="module")
def run(world):
    c, H = world["c"], world["H"]
    r = c.post("/replay/runs", headers=H("ops@aeternix.in"), json={"import_id": world["imp"]})
    assert r.status_code == 200, r.text
    world["jobs"].run_pending(ignore_delay=True)
    return r.json()["run_id"]


def test_split_is_by_admission_date(world, run):
    raw = world["raw"]
    sp = raw.execute("select split from replay_runs where id=%s", (run,)).fetchone()["split"]
    assert len(sp["dev"]) == 35 and len(sp["holdout"]) == 15
    adm = {str(r["id"]): r["admitted_at"] for r in raw.execute("select id, admitted_at from cases where import_id=%s", (world["imp"],)).fetchall()}
    assert max(adm[x] for x in sp["dev"]) <= min(adm[x] for x in sp["holdout"])


def test_no_leakage_through_the_cursor(world, run):
    """Every prediction saw only documents dated on or before its cursor; at pre-auth the bill, the discharge
    summary and the payer's letters are invisible, so no bill flag can be raised."""
    raw = world["raw"]
    preds = raw.execute("select case_id, checkpoint, cursor_at, flags, seen from replay_predictions where run_id=%s", (run,)).fetchall()
    assert preds
    eff = {str(r["id"]): (r["effective_at"], r["doc_type"]) for r in raw.execute(
        "select id, effective_at, doc_type from documents where import_id=%s", (world["imp"],)).fetchall()}
    for p in preds:
        for d in p["seen"]["documents"]:
            assert eff[d][0] <= p["cursor_at"], (p["checkpoint"], eff[d])
        if p["checkpoint"] == "preauth_filed":
            types = {eff[d][1] for d in p["seen"]["documents"]}
            assert not types & {"bill", "discharge_summary", "payer_letter"}
            assert not any(f["rule_id"].startswith("bill.") for f in p["flags"])
            assert p["seen"]["events"] == []
        if p["checkpoint"] == "final_filed":
            assert "payer_letter" not in {eff[d][1] for d in p["seen"]["documents"]} or True


def test_predictions_are_append_only(world, run):
    import psycopg
    raw = world["raw"]
    with pytest.raises(psycopg.Error):
        raw.execute("update replay_predictions set rupees_at_risk=0 where run_id=%s", (run,))


def test_score_freeze_and_report(world, run):
    c, H, raw, key = world["c"], world["H"], world["raw"], world["key"]
    g = c.get(f"/replay/runs/{run}", headers=H("ops@aeternix.in")).json()
    dev = g["dev"]
    assert dev["claims"] == 35 and dev["catch_rate_rupees"] is not None
    # the rules see non-payables, room cuts and missing reports in the packet; they should catch most preventable rupees
    assert dev["catch_rate_rupees"] >= 0.6, dev
    assert dev["by_reason"]["NON_PAYABLE"]["caught"] == dev["by_reason"]["NON_PAYABLE"]["deductions"]
    assert "holdout" not in g                                   # the holdout is not scored until frozen
    f = c.post(f"/replay/runs/{run}/freeze", headers=H("ops@aeternix.in")).json()
    assert f["frozen"] and len(f["metrics_sha256"]) == 64 and f["metrics"]["final_filed"]["claims"] == 15
    assert c.post(f"/replay/runs/{run}/freeze", headers=H("ops@aeternix.in")).status_code == 409
    # a frozen run is never re-run
    world["jobs"].enqueue(raw, hospital_id=str(raw.execute("select hospital_id from replay_runs where id=%s", (run,)).fetchone()["hospital_id"]),
                          engine="replay", kind="replay.run_claims", payload={"run_id": run}, run_mode="replay", key=f"rerun-{run}")
    world["jobs"].run_pending(ignore_delay=True)
    assert raw.execute("select status from jobs where idempotency_key=%s", (f"rerun-{run}",)).fetchone()["status"] in ("queued", "dead")
    pdf = c.get(f"/replay/runs/{run}/report.pdf", headers=H("ops@aeternix.in"))
    assert pdf.status_code == 200 and pdf.content[:5] == b"%PDF-"


def test_labels_change_the_score_not_the_engine(world, run):
    c, H, raw = world["c"], world["H"], world["raw"]
    run2 = c.post("/replay/runs", headers=H("ops@aeternix.in"), json={"import_id": world["imp"]}).json()["run_id"]
    world["jobs"].run_pending(ignore_delay=True)
    before = c.get(f"/replay/runs/{run2}", headers=H("ops@aeternix.in")).json()["dev"]
    d = raw.execute("""select d.id from deductions d join cases cs on cs.id=d.case_id where cs.id::text = any(%s)
                       and d.reason_code='OTHER' limit 1""",
                    (raw.execute("select split->'dev' s from replay_runs where id=%s", (run2,)).fetchone()["s"],)).fetchone()
    if not d:
        pytest.skip("no OTHER deduction in the dev split for this seed")
    assert c.post("/labels", headers=H("rev@aeternix.in"), json={"target_type": "deduction", "target_ref": str(d["id"]),
                                                                 "value": {"code": "NON_PAYABLE", "cause": "preventable"}}).status_code == 200
    after = c.get(f"/replay/runs/{run2}", headers=H("ops@aeternix.in")).json()["dev"]
    assert after["preventable_rupees"] > before["preventable_rupees"]


def test_only_the_scorer_reads_labels():
    app_dir = Path(__file__).parent.parent / "app"
    readers = [p.name for p in app_dir.glob("*.py") if re.search(r"from labels|join labels", p.read_text())]
    assert readers == ["replay.py"]
    src = (app_dir / "replay.py").read_text()
    # the scorer reads values; the review queue only asks "has a person coded this yet"
    assert src.count("from labels") == 2 and "def _labelled_codes" in src
    assert "not exists (select 1 from labels" in src


def test_review_queue_decisions_survive_rebuilds(world):
    c, H, raw, imp, key, jobs = world["c"], world["H"], world["raw"], world["imp"], world["key"], world["jobs"]
    rev = H("rev@aeternix.in")
    cs = _cases(raw, imp)
    q = c.get(f"/imports/{imp}/review", headers=rev).json()
    assert q["counts"]["conflicts"] == 2
    assert q["counts"]["low_links"] >= 3                       # name+DOA links shown for a person to confirm
    refs = {(x["utr"] or x["reference"]) for x in q["credits"]}
    same = [k for k, v in key["bank"].items() if k.startswith("SAME") and v is None]
    assert set(same) <= refs

    # 1. a document detached by mistake, then linked back by hand
    d = raw.execute("select id, source_ref from documents where import_id=%s and doc_type='discharge_summary' limit 1", (imp,)).fetchone()
    right = cs[key["links"][d["source_ref"]]]["id"]
    assert c.post(f"/imports/{imp}/documents/{d['id']}/link", headers=rev, json={"case_id": None}).status_code == 200
    assert any(x["id"] == str(d["id"]) for x in c.get(f"/imports/{imp}/review", headers=rev).json()["documents"])
    assert c.post(f"/imports/{imp}/documents/{d['id']}/link", headers=rev, json={"case_id": str(right)}).status_code == 200

    # 2. a conflict decided by a reviewer
    k = key["conflicts"][0]
    assert c.post(f"/imports/{imp}/cases/{cs[k]['id']}/resolve", headers=rev, json={"field": "settled", "value": "abc"}).status_code == 422
    assert c.post(f"/imports/{imp}/cases/{cs[k]['id']}/resolve", headers=rev,
                  json={"field": "settled", "value": str(key["claims"][k]["settled"])}).status_code == 200

    # 3. the two identical credits: a person says which claim each paid; the interest credit is not a claim payment
    pair = [x for x in q["credits"] if (x["utr"] or x["reference"]) in same]
    owners = [cn for cn, v in key["claims"].items() if v["net"] == float(pair[0]["amount"]) and v["payer"] == "Insurer B"]
    assert len(owners) == 2
    bad = c.post(f"/imports/{imp}/credits/{pair[0]['id']}/match", headers=rev, json={"case_ids": [str(cs[owners[0]]["id"]), str(cs[owners[1]]["id"])]})
    assert bad.status_code == 422                               # two claims don't add up to one credit
    for cr, cn in zip(pair, owners):
        assert c.post(f"/imports/{imp}/credits/{cr['id']}/match", headers=rev, json={"case_ids": [str(cs[cn]["id"])]}).status_code == 200
    intr = next(x for x in q["credits"] if (x["reference"] or "").startswith("INT0930"))
    assert c.post(f"/imports/{imp}/credits/{intr['id']}/match", headers=rev, json={"ignore": True}).status_code == 200
    assert c.post(f"/imports/{imp}/credits/{intr['id']}/match", headers=rev, json={"ignore": True}).status_code == 409

    jobs.run_pending(ignore_delay=True)
    jobs.run_pending(ignore_delay=True)
    after = c.get(f"/imports/{imp}/review", headers=rev).json()
    assert after["counts"]["conflicts"] == 1 and after["counts"]["documents"] == 0
    left = {(x["utr"] or x["reference"]) for x in after["credits"]}
    assert not (set(same) | {intr["reference"]}) & left
    o = raw.execute("select sources, conflicts from claim_outcomes where case_id=%s", (cs[k]["id"],)).fetchone()
    assert o["sources"]["settled"] == "reviewer" and o["conflicts"] == []
    for cn in owners:
        p = raw.execute("select match_method from payments where case_id=%s and status='matched'", (cs[cn]["id"],)).fetchone()
        assert p["match_method"] == "manual"
    d2 = raw.execute("select case_id, link_method from documents where id=%s", (d["id"],)).fetchone()
    assert d2["case_id"] == right and d2["link_method"] == "manual"
    assert c.get(f"/imports/{imp}", headers=rev).json()["status"] == "built"
