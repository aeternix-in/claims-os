"""Engines 3 and 4 without a database: pre-flight enrichment, clinical-defence quote checks, the fix catalogue's guard."""
import os

os.environ.setdefault("SUPABASE_URL", "http://x")
os.environ.setdefault("DATABASE_URL", "postgresql://nobody@127.0.0.1:1/none")

from app import clinical_defence as cd, preflight as pf, resolution as rs  # noqa: E402
from app.scrubber import summarise  # noqa: E402


def R(rule_id, level, clinical=False):
    return {"rule_id": rule_id, "level": level, "title": rule_id, "clinical": clinical, "fix": "do it"}


def test_enrich_adds_money_likelihood_route_and_risk():
    s = summarise([R("doc.policy_card", "green"), R("bill.nonpayable", "amber"), R("clinical.usg", "amber", True)], {})
    pf.enrich(s, {"nonpayable_to_payer": 1840.0, "expected_payable": 76000}, {})
    by = {r["rule_id"]: r for r in s["results"]}
    assert by["bill.nonpayable"]["rupees_at_risk"] == 1840 and by["bill.nonpayable"]["effect"] == "cut"
    assert by["clinical.usg"]["route"] == "doctor" and by["bill.nonpayable"]["route"] == "desk"
    assert by["clinical.usg"]["rupees_at_risk"] is None          # no invented numbers
    assert "query_likelihood" not in by["doc.policy_card"]
    assert s["query_risk"] == round(1 - (1 - 0.95) * (1 - 0.5), 3) and s["rupees_at_risk"] == 1840
    assert s["is_green"] is False and s["rulebook"].startswith("rb-") and s["expected_payable"] == 76000


def test_green_needs_no_blocks_and_low_risk():
    s = summarise([R("doc.x", "green"), R("coding.icd10", "amber")], {"coding.icd10": {"note": "ok"}})
    pf.enrich(s, None, {})
    assert not s["blocked"] and s["query_risk"] == round(0.35 * pf.CLEARED_WEIGHT, 3) and s["is_green"]
    s2 = summarise([R("doc.x", "green"), R("coding.icd10", "amber")], {"coding.icd10": {"note": "ok"}})
    pf.enrich(s2, None, {"query_risk_threshold": 0.05})        # a stricter payer
    assert not s2["is_green"]


def test_rulebook_fingerprint_follows_the_payer_rulebook():
    a = pf.rulebook_fingerprint({"claim_file_window_days": 30})
    assert a == pf.rulebook_fingerprint({"claim_file_window_days": 30})
    assert a != pf.rulebook_fingerprint({"claim_file_window_days": 15})


def test_families_are_counted():
    s = summarise([R("bill.nonpayable", "amber"), R("bill.above_mou", "green"), R("doc.x", "red")], {})
    pf.enrich(s, {}, {})
    fam = {f["family"]: f for f in s["families"]}
    assert fam["Documents"]["red"] == 1 and fam["Billing"] == {"family": "Billing", "red": 0, "amber": 1, "green": 1}
    assert s["families"][0]["family"] == "Documents"           # red first


DOCS = [{"id": "d1", "doc_type": "investigation", "text": "USG abdomen: multiple calculi in gall bladder, wall 4mm."},
        {"id": "d2", "doc_type": "admission_note", "text": "Recurrent RUQ pain for 3 months. Planned laparoscopic cholecystectomy."}]


def test_quotes_are_checked_against_the_record():
    out = cd.verify([
        {"id": "q2", "verdict": "supported", "evidence": [{"quote": "multiple calculi in gall bladder", "document": 1}], "gap": ""},
        {"id": "q4", "verdict": "supported", "evidence": [{"quote": "CT shows perforation", "document": 1}], "gap": ""},
        {"id": "q1", "verdict": "supported", "evidence": [{"quote": "Planned laparoscopic cholecystectomy", "document": 1}], "gap": ""},
    ], DOCS)
    by = {a["id"]: a for a in out}
    assert by["q2"]["verdict"] == "supported" and by["q2"]["evidence"][0]["document_id"] == "d1"
    assert by["q4"]["verdict"] == "weak" and by["q4"]["dropped_quotes"] == 1      # invented quote dropped
    assert by["q1"]["evidence"][0]["document_id"] == "d2"                         # wrong doc number, found elsewhere
    assert by["q3"]["verdict"] == "weak"                                          # unanswered
    assert cd.overall(out) == "weak"


def test_defence_flags_are_amber_clinical_and_mark_stale_runs():
    run = {"status": "weak", "model": "m", "version": 3, "version_hash": "h3", "answers": cd.verify(
        [{"id": "q1", "verdict": "supported", "evidence": [{"quote": "Recurrent RUQ pain", "document": 2}], "gap": ""},
         {"id": "q2", "verdict": "not_supported", "evidence": [], "gap": "No histopathology"},
         {"id": "q3", "verdict": "not_applicable", "evidence": [], "gap": ""}], DOCS)}
    flags = {f["rule_id"]: f for f in cd.as_flags(run, "h3")}
    assert flags["defence.q1"]["level"] == "green" and flags["defence.q2"]["level"] == "amber"
    assert flags["defence.q2"]["clinical"] and "defence.q3" not in flags
    stale = cd.as_flags(run, "h9")
    assert all("Run it again" in f["detail"] for f in stale)
    assert cd.as_flags(None, "h") == [] and cd.as_flags({"status": "error"}, "h") == []


def test_no_fix_touches_a_clinical_fact():
    for fx in rs.CATALOGUE.values():
        assert not any(t.split(".")[-1] in rs.NO_CLINICAL for t in fx.touches), fx.rule_id


def test_plan_routes_items():
    s = summarise([R("bill.nonpayable", "amber"), R("clinical.usg", "amber", True), R("doc.x", "red"), R("coding.icd10", "green")], {})
    pf.enrich(s, {"nonpayable_to_payer": 500}, {})
    p = rs.plan(s)
    assert [x["rule_id"] for x in p["fixable"]] == ["bill.nonpayable"]
    assert [x["rule_id"] for x in p["doctor"]] == ["clinical.usg"] and [x["rule_id"] for x in p["desk"]] == ["doc.x"]


import pytest  # noqa: E402
from fastapi import HTTPException  # noqa: E402

PROTECTED = ["cases.provisional_dx", "cases.icd10", "cases.procedure_id", "cases.admitted_at", "cases.discharged_at",
             "clinical.diagnoses", "diagnoses.text", "procedures.code", "encounter.doa", "encounter.dod", "notes.text",
             "extracted_fields.diagnosis", "cases.treating_doctor"]


@pytest.mark.parametrize("path", PROTECTED)
def test_a_forced_change_to_a_clinical_path_fails(path):
    """Spec acceptance test (gate 1): a forced edit of any protected clinical path by Resolution fails."""
    with pytest.raises(HTTPException) as e:
        rs.guard_paths((path,))
    assert e.value.detail["code"] == "clinical_fact"


def test_allowed_paths_pass():
    for fx in rs.CATALOGUE.values():
        rs.guard_paths(fx.touches)


def test_severity_and_noise_budget():
    assert pf.severity("red", 0.1) == "block" and pf.severity("amber", 0.8) == "high"
    assert pf.severity("amber", 0.5) == "medium" and pf.severity("amber", 0.2) == "low"
    res = [{"rule_id": f"x.{i}", "level": "amber", "severity": "low", "query_likelihood": i / 10} for i in range(5)]
    assert pf.noise_budget(res) == 2
    assert {r["rule_id"] for r in res if r.get("hidden")} == {"x.1", "x.0"}       # the least likely are hidden
