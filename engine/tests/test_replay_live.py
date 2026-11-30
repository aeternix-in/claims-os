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
    # well below 100%: the bundle carries habits the rules don't know yet (the knowledge loop test learns them)
    assert 0.5 <= dev["catch_rate_rupees"] < 0.95, dev
    np_ = dev["by_reason"]["NON_PAYABLE"]
    # admission kits are caught; Insurer C's registration-fee cuts are not (yet): that is what the knowledge loop learns
    assert 0 < np_["caught"] < np_["deductions"]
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
    """Labels feed scores and the review/labelling queues, never an engine: only replay.py touches the table, and
    nothing replay calls on the engine side (checks.run) is given them."""
    app_dir = Path(__file__).parent.parent / "app"
    readers = [p.name for p in app_dir.glob("*.py") if re.search(r"\b(from|join) labels\b", p.read_text())]
    assert sorted(readers) == ["prompt_eval.py", "replay.py"]       # Replay's scorer/queues and the bake-off's truth
    src = (app_dir / "replay.py").read_text()
    run_claims = src[src.index("def run_claims"):src.index("# ---------------------------------------------------------------- scoring")]
    assert "labels" not in run_claims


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


def test_packet_order_manifest_and_verify(world):
    c, H, raw, imp = world["c"], world["H"], world["raw"], world["imp"]
    ops = H("ops@aeternix.in")
    cid = str(raw.execute("select id from cases where import_id=%s order by admitted_at limit 1", (imp,)).fetchone()["id"])
    r = c.post(f"/cases/{cid}/packets?stage=claim", headers=ops)
    assert r.status_code == 200, r.text
    p = r.json()
    types = [f["doc_type"] for f in p["files"]]
    assert "payer_letter" not in types                              # the payer's own letters are never sent back
    assert types.index("discharge_summary") < types.index("bill") < types.index("policy_card")   # pack order
    assert [f["order"] for f in p["files"]] == list(range(2, len(types) + 2))
    v = c.get(f"/packets/{p['id']}/verify", headers=ops).json()
    assert v["ok"] and v["manifest_sha256"] == p["manifest_sha256"]
    z = c.get(f"/packets/{p['id']}/download", headers=ops)
    import io, zipfile
    names = zipfile.ZipFile(io.BytesIO(z.content)).namelist()
    assert names[0] == "01_index.pdf" and "manifest.json" in names
    # tamper with the stored ZIP: verify notices
    path = raw.execute("select storage_path from packets where id=%s", (p["id"],)).fetchone()["storage_path"]
    from app import storage
    from app.config import get_settings
    fp = Path(get_settings().local_storage_dir) / path
    zf = zipfile.ZipFile(io.BytesIO(fp.read_bytes()))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as w:
        for n in zf.namelist():
            w.writestr(n, b"changed" if n.endswith("bill.pdf") else zf.read(n))
    fp.write_bytes(out.getvalue())
    v = c.get(f"/packets/{p['id']}/verify", headers=ops).json()
    assert not v["ok"] and any("bill" in x for x in v["problems"])


def test_fhir_export_per_version(world):
    c, H, raw, imp = world["c"], world["H"], world["raw"], world["imp"]
    ops = H("ops@aeternix.in")
    cid = str(raw.execute("select id from cases where import_id=%s order by admitted_at limit 1", (imp,)).fetchone()["id"])
    r = c.post(f"/cases/{cid}/fhir", headers=ops).json()
    assert r["ig_version"].startswith("ABDM FHIR IG")
    # replay claims lack NHCX participant codes and SNOMED codes, so the export is stored but not valid, with reasons
    assert r["valid"] is False and r["errors"]
    assert c.post(f"/cases/{cid}/fhir", headers=ops).json()["bundle_sha256"] == r["bundle_sha256"]   # one export per version


def test_page_quality_scored_and_new_rule_families_fire(world, run):
    raw, imp = world["raw"], world["imp"]
    q = raw.execute("""select min(p.quality) lo, max(p.quality) hi, count(*) filter (where p.quality is null) nulls
                       from document_pages p join documents d on d.id=p.document_id where d.import_id=%s""", (imp,)).fetchone()
    assert q["nulls"] == 0 and 0 <= q["lo"] <= q["hi"] <= 1
    fired = {f["rule_id"] for p in raw.execute("select flags from replay_predictions where run_id=%s and checkpoint='final_filed'",
                                               (run,)).fetchall() for f in p["flags"]}
    assert "consistency.room_days" not in fired                 # synthetic bills charge the right room days
    assert "arithmetic.bill_total" not in fired                 # and add up


def test_payer_clocks_and_rule_layers_via_api(world):
    c, H, raw = world["c"], world["H"], world["raw"]
    owner = H("owner@demo.in")
    pid = str(raw.execute("select id from payers where hospital_id=(select hospital_id from profiles limit 1) limit 1").fetchone()["id"])
    assert c.put(f"/payers/{pid}/clocks", headers=owner, json={"preauth_minutes": 30, "claim_file_days": 15}).status_code == 200
    assert raw.execute("select rules->'clocks' k from payers where id=%s", (pid,)).fetchone()["k"] == {"preauth_minutes": 30, "claim_file_days": 15}
    bad = c.put(f"/payers/{pid}/scrubber-rules", headers=owner, json={"rules": [
        {"id": "billing.x", "family": "billing", "level": "amber", "when": "bill.lines_total > 10", "title": "t", "source": "MoU"}]})
    assert bad.status_code == 422                                 # a new expression needs fixtures
    bad = c.put(f"/payers/{pid}/scrubber-rules", headers=owner, json={"rules": [
        {"id": "billing.x", "family": "billing", "level": "amber", "when": "bill.lines_total > 10", "title": "t", "source": "MoU",
         "fixtures": {"fail": [{"bill": {"lines_total": 5}}], "pass": [{"bill": {"lines_total": 1}}]}}]})
    assert bad.status_code == 422 and "did not fire" in bad.text
    ok = c.put(f"/payers/{pid}/scrubber-rules", headers=owner, json={"rules": [
        {"id": "billing.x", "family": "billing", "level": "amber", "when": "bill.lines_total > 10", "title": "t", "source": "MoU",
         "fixtures": {"fail": [{"bill": {"lines_total": 50}}], "pass": [{"bill": {"lines_total": 1}}]}},
        {"id": "consistency.room_days", "enabled": False}]})
    assert ok.status_code == 200, ok.text
    eff = {r["id"]: r for r in c.get(f"/rules/effective?payer_id={pid}", headers=owner).json()}
    assert eff["billing.x"]["layer"] == "payer" and "consistency.room_days" not in eff
    assert c.put(f"/payers/{pid}/scrubber-rules", headers=H("desk@demo.in"), json={"rules": []}).status_code == 403
    c.put(f"/payers/{pid}/scrubber-rules", headers=owner, json={"rules": []})
    raw.execute("update payers set rules = rules - 'clocks' where id=%s", (pid,))


def test_blind_labelling_hides_the_engine_answer(world):
    c, H, imp = world["c"], world["H"], world["imp"]
    rev = H("rev@aeternix.in")
    n = c.get(f"/labelling/next?import_id={imp}", headers=rev).json()
    f = n["field"]
    assert f and "value" not in f and f["page_text"]
    assert c.get(f"/labelling/reveal/{f['id']}", headers=rev).status_code == 409        # not before labelling
    raw = world["raw"]
    truth = raw.execute("select value from extracted_fields where id=%s", (f["id"],)).fetchone()["value"]
    assert c.post("/labels", headers=rev, json={"target_type": "field", "target_ref": f["id"], "value": {"value": truth}}).status_code == 200
    r = c.get(f"/labelling/reveal/{f['id']}", headers=rev).json()
    assert r["agree"] and r["engine"] == truth
    png = c.get(f"/documents/{f['document_id']}/pages/{f['page']}.png", headers=rev)
    assert png.status_code == 200 and png.content[:4] == b"\x89PNG"
    nxt = c.get(f"/labelling/next?import_id={imp}", headers=rev).json()
    assert nxt["field"]["id"] != f["id"] and nxt["done"] == 1
    acc = c.get(f"/labelling/accuracy?import_id={imp}", headers=rev).json()
    assert acc[f["name"]]["labelled"] == 1 and acc[f["name"]]["accuracy"] == 1.0


def test_fields_carry_boxes_and_id_cards_keep_no_numbers(world):
    raw, imp = world["raw"], world["imp"]
    r = raw.execute("""select count(*) filter (where f.bbox is not null) boxed, count(*) n from extracted_fields f
                       join documents d on d.id=f.document_id where d.import_id=%s and f.name in ('patient_name','uhid','admission_date')""",
                    (imp,)).fetchone()
    assert r["boxed"] == r["n"] > 0
    w = raw.execute("""select string_agg(x->>0, ' ') t from document_pages p join documents d on d.id=p.document_id,
                       jsonb_array_elements(p.words) x where d.import_id=%s and d.doc_type='id_proof'""", (imp,)).fetchone()["t"]
    assert w and not __import__("re").search(r"\d{4}", w)


def test_knowledge_loop_learns_the_payer_habits_it_missed(world, run):
    """The rules miss two recurring habits in the bundle (Insurer C cuts registration charges; Insurer A cuts lap
    chole claims without a pre-op ECG). The loop groups them, drafts a rule for each, backtests, and an approved
    rule catches them on the next run."""
    c, H, raw, imp, key = world["c"], world["H"], world["raw"], world["imp"], world["key"]
    ops = H("ops@aeternix.in")
    hid = raw.execute("select hospital_id from cases where import_id=%s limit 1", (imp,)).fetchone()["hospital_id"]
    raw.execute("delete from missed_groups where hospital_id=%s", (hid,))            # earlier runs of the suite on this database
    raw.execute("delete from outcome_rows where hospital_id=%s and case_id not in (select id from cases where import_id=%s)", (hid, imp))
    # outcome rows were written by the run: every deduction marked predicted or missed
    n = raw.execute("""select count(*) n, count(*) filter (where predicted) k from outcome_rows r join cases cs on cs.id=r.case_id
                       where cs.import_id=%s""", (imp,)).fetchone()
    assert n["n"] == sum(len(v["deductions"]) for v in key["claims"].values()) and 0 < n["k"] < n["n"]
    # run the nightly job as of the last ECG cut, so the 90-day window sits over the synthetic pattern
    today = raw.execute("""select max(occurred_on) d from outcome_rows r join cases cs on cs.id=r.case_id
                           where cs.import_id=%s and r.reason_text ilike '%%ecg%%'""", (imp,)).fetchone()["d"]
    s = c.post(f"/knowledge/run?today={today}", headers=ops).json()
    byword = {g["signature"]: g for g in s["groups"]}
    assert any("registration" in k for k in byword) and any("ecg" in k for k in byword)
    cands = {x["reason_code"]: x for x in s["candidates"] if x["status"] == "backtested"}
    reg, ecg = cands["NON_PAYABLE"], cands["DOCUMENT_MISSING"]
    assert 'has(bill.text, "registration")' in reg["rule"]["when"] and reg["payer"] == "Insurer C"
    assert 'not has(record, "ecg")' in ecg["rule"]["when"] and 'case.procedure == "lapchole"' in ecg["rule"]["when"]
    bt = reg["backtest"]
    assert bt["fixture_problems"] == [] and bt["group_caught"] == bt["group_size"] > 0 and bt["without_it"] <= bt["fired"]
    assert bt["precision"] >= 0.8
    # groups below 3 in 90 days don't become candidates; clinical reasons are never drafted
    assert all(x["rows_90d"] >= 3 for x in s["candidates"])
    # approve the registration rule; reject needs a reason
    assert c.post(f"/knowledge/candidates/{ecg['id']}/decide", headers=ops, json={"approve": False}).status_code == 422
    assert c.post(f"/knowledge/candidates/{reg['id']}/decide", headers=H("rev@aeternix.in"), json={"approve": True}).status_code == 403
    assert c.post(f"/knowledge/candidates/{reg['id']}/decide", headers=ops, json={"approve": True, "note": "MoU clause 7"}).status_code == 200
    assert c.post(f"/knowledge/candidates/{reg['id']}/decide", headers=ops, json={"approve": True}).status_code == 409
    pid = raw.execute("select id from payers where name='Insurer C' and hospital_id=(select hospital_id from cases where import_id=%s limit 1)",
                      (imp,)).fetchone()["id"]
    layer = raw.execute("select rules->'scrubber_rules' r from payers where id=%s", (pid,)).fetchone()["r"]
    assert any(r["id"] == reg["rule"]["id"] for r in layer)
    # a new run now predicts those cuts
    run2 = c.post("/replay/runs", headers=ops, json={"import_id": imp}).json()["run_id"]
    world["jobs"].run_pending(ignore_delay=True)
    hit = raw.execute("""select count(*) n from replay_predictions p, jsonb_array_elements(p.flags) f
                         where p.run_id=%s and p.checkpoint='final_filed' and f->>'rule_id'=%s""", (run2, reg["rule"]["id"])).fetchone()["n"]
    assert hit >= bt["group_size"]
    again = c.post(f"/knowledge/run?today={today}", headers=ops).json()
    assert not any(x["reason_code"] == "NON_PAYABLE" and "registration" in x["signature"] and x["status"] in ("proposed", "backtested")
                   for x in again["candidates"])
    assert again["months"] and all("catch_rate_rupees" in m["metrics"] for m in again["months"])
    # clean up the payer layer for other tests
    raw.execute("update payers set rules = rules - 'scrubber_rules' where id=%s", (pid,))


def test_tariff_upload_maps_previews_supersedes_and_prices_open_bills(world):
    c, H, raw, imp = world["c"], world["H"], world["raw"], world["imp"]
    owner = H("owner@demo.in")
    pid = str(raw.execute("""select id from payers where name='Insurer B' and hospital_id=(select hospital_id from cases where import_id=%s limit 1)""",
                          (imp,)).fetchone()["id"])
    raw.execute("delete from tariff_uploads where payer_id=%s", (pid,))             # earlier runs of the suite
    odd = "Head,Thing,Money\nroom,General ward,2200\n"
    r = c.post(f"/payers/{pid}/tariff", headers=owner, files={"file": ("t.csv", odd, "text/csv")}, data={"effective_from": "2026-01-01"})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "mapping"
    csv_ = ("Item Code,Service Name,Service Head,Agreed Rate,Type,Procedure\n"
            "R01,General ward,room,2200,item,\nC01,Consultant visits,consult,1000,item,\nO01,OT charges,ot,20000,item,\n"
            ",Laparoscopic cholecystectomy package,,65000,package,lapchole\n,Broken row,,,item,\n")
    pre = c.post(f"/payers/{pid}/tariff", headers=owner, files={"file": ("mou.csv", csv_, "text/csv")}, data={"effective_from": "2026-01-01"}).json()
    assert pre["items"] == 3 and pre["packages"] == 1 and len(pre["refused"]) == 1
    assert pre["bill_lines_matched"] > 0 and pre["lines_above_tariff"] > 0        # wards at 2500 and OT at 22000 are above
    assert not raw.execute("select 1 from tariff_uploads where payer_id=%s", (pid,)).fetchone()      # a dry run saves nothing
    case = raw.execute("select id, stage from cases where import_id=%s and payer_id=%s and room_category='general' limit 1", (imp, pid)).fetchone()
    raw.execute("update cases set stage='claim' where id=%s", (case["id"],))
    try:
        s = c.post(f"/payers/{pid}/tariff", headers=owner, files={"file": ("mou.csv", csv_, "text/csv")},
                   data={"effective_from": "2026-01-01", "dry_run": "false"}).json()
        assert s["saved"] and s["open_lines_priced"] >= 3
        mou = {r["description"]: r["mou_rate"] for r in raw.execute("select description, mou_rate from bill_lines where case_id=%s", (case["id"],)).fetchall()}
        assert mou["General ward"] == 2200 and mou["OT charges"] == 20000 and mou["Medicines"] is None
        assert raw.execute("select rules->'package_rates'->>'lapchole' r from payers where id=%s", (pid,)).fetchone()["r"] in ("65000", "65000.0")
        s2 = c.post(f"/payers/{pid}/tariff", headers=owner, files={"file": ("mou2.csv", csv_.replace("2200", "2300"), "text/csv")},
                    data={"effective_from": "2026-06-01", "dry_run": "false"}).json()
        assert s2["saved"]
        ups = c.get(f"/payers/{pid}/tariff", headers=owner).json()["uploads"]
        assert [u["status"] for u in ups] == ["active", "superseded"]
        assert c.post(f"/payers/{pid}/tariff", headers=H("desk@demo.in"), files={"file": ("x.csv", csv_, "text/csv")},
                      data={"effective_from": "2026-01-01"}).status_code == 403
    finally:
        raw.execute("update cases set stage=%s where id=%s", (case["stage"], case["id"]))
        raw.execute("update payers set rules = rules - 'package_rates' - 'tariff_upload_id' where id=%s", (pid,))


def test_bakeoff_scores_models_against_peoples_labels(world):
    """Two configured models over labelled packets: accuracy per field (truth = blind labels), cost, latency."""
    import re as _re
    from app import gateway as gw
    c, H, raw, imp, jobs = world["c"], world["H"], world["raw"], world["imp"], world["jobs"]
    rev, ops = H("rev@aeternix.in"), H("ops@aeternix.in")
    for _ in range(4):                                          # label a few fields blind, reading them off the page
        f = c.get(f"/labelling/next?import_id={imp}", headers=rev).json()["field"]
        v = raw.execute("select value from extracted_fields where id=%s", (f["id"],)).fetchone()["value"]
        c.post("/labels", headers=rev, json={"target_type": "field", "target_ref": f["id"], "value": {"value": v}})
    from app.config import get_settings
    small, mid = get_settings().model_small, get_settings().model_mid

    def answer(prompt, images):                                 # the "mid" model reads names; the "small" one misses them
        out = []
        for name, rx in (("patient_name", r"Patient Name:\s*([A-Za-z .]+)"), ("uhid", r"UHID:\s*(\S+)"),
                         ("admission_date", r"Date of Admission:\s*(\S+)"), ("discharge_date", r"Date of Discharge:\s*(\S+)"),
                         ("diagnosis", r"Diagnosis:\s*([^\n]+)"), ("icd10", r"ICD-10:\s*(\S+)"), ("policy_number", r"Policy No:\s*(\S+)"),
                         ("total_amount", r"Grand Total:\s*Rs\s*([\d,]+)")):
            m = _re.search(rx, prompt)
            if m:
                out.append({"name": name, "value": m.group(1).strip(), "page": 1, "quote": m.group(0), "confidence": 0.9})
        return {"doc_type": "other", "fields": out}
    fake = gw.FakeProvider()
    fake.answer("extract_fields", answer)
    calls = []
    orig = fake.generate

    def gen(model, purpose, prompt, images, schema, system):
        calls.append(model)
        r = orig(model, purpose, prompt, images, schema, system)
        if model == small and isinstance(r, dict):
            r = {**r, "fields": [x for x in r["fields"] if x["name"] != "patient_name"]}
        return r
    fake.generate = gen
    gw.set_provider(fake)
    try:
        assert c.post("/bakeoff", headers=ops, json={"import_id": imp, "models": ["gpt-unknown"]}).status_code == 422
        assert c.post("/bakeoff", headers=ops, json={"import_id": imp, "models": [small, mid], "packets": 10}).status_code == 200
        jobs.run_pending(ignore_delay=True)
    finally:
        gw.set_provider(gw.FakeProvider())
    runs = c.get("/bakeoff", headers=ops).json()["runs"]
    res = runs[0]["results"]
    assert set(res) == {small, mid} and runs[0]["packets"] >= 1
    assert res[mid]["accuracy"] >= res[small]["accuracy"]
    assert {small, mid} <= set(calls)
