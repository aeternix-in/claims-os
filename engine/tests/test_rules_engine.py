"""Rules as data: every fixture in every layer, the expression sandbox, layering, and live reload."""
import os
import time
from pathlib import Path

import pytest
import yaml

from app import rules_engine as re_
from app import scrubber

ROOT = Path(re_.ROOT)


def all_rule_files():
    return sorted(ROOT.rglob("*.yaml"))


@pytest.mark.parametrize("path", all_rule_files(), ids=lambda p: str(p.relative_to(ROOT)))
def test_every_rule_validates_and_its_fixtures_hold(path):
    data = yaml.safe_load(path.read_text()) or {}
    for r in data.get("rules", []):
        if not r.get("enabled", True) and "when" not in r:
            continue                                   # an override that only switches a rule off
        re_.validate_rule(r)
        fx = r.get("fixtures") or {}
        assert fx.get("fail") and fx.get("pass"), f"{r['id']} needs fail and pass fixtures"
        assert re_.check_fixtures(r) == [], re_.check_fixtures(r)


@pytest.mark.parametrize("expr", ["__import__('os')", "case.__class__", "open('x')", "[x for x in docs]", "lambda: 1",
                                  "case.doa.isoformat()"])
def test_sandbox_refuses(expr):
    with pytest.raises((ValueError, SyntaxError)):
        re_.compile_expr(expr)


def test_missing_inputs_never_fire():
    assert re_.evaluate("bill.lines_total > policy.balance", {"bill": {}, "policy": {"balance": 1}}) is None
    assert re_.evaluate("days(policy.inception, case.doa) < 30", {"case": {}, "policy": {}}) is None


def test_layers_override_and_switch_off():
    base = {r["id"] for r in re_.layers("insurer")}
    assert {"coverage.balance", "waiting.initial_30_days", "arithmetic.bill_total"} <= base
    scheme = {r["id"] for r in re_.layers("scheme")}
    assert "waiting.initial_30_days" not in scheme and "coverage.balance" not in scheme
    payer = [{"id": "coverage.balance", "level": "red"},
             {"id": "billing.pharmacy_cap", "family": "billing", "level": "amber", "when": "bill.lines_total > 500000",
              "title": "x", "source": "MoU", "fixtures": {"fail": [{"bill": {"lines_total": 600000}}], "pass": [{"bill": {"lines_total": 1}}]}}]
    rs = {r["id"]: r for r in re_.layers("insurer", None, payer, [{"id": "consistency.room_days", "enabled": False}])}
    assert rs["coverage.balance"]["level"] == "red" and rs["coverage.balance"]["_layer"] == "payer"
    assert "billing.pharmacy_cap" in rs and "consistency.room_days" not in rs


def test_bad_layer_is_refused():
    with pytest.raises(ValueError):
        re_.layers("insurer", None, [{"id": "x", "family": "billing", "level": "purple", "when": "true", "title": "t", "source": "s"}])


def test_rule_files_reload_when_edited(tmp_path, monkeypatch):
    p = tmp_path / "clinical.yaml"
    p.write_text("version: a\nprocedures: {}\n")
    assert scrubber.load_yaml(p)["version"] == "a"
    time.sleep(0.01)
    p.write_text("version: b\nprocedures: {}\n")
    os.utime(p, ns=(time.time_ns(), time.time_ns() + 1_000_000))
    assert scrubber.load_yaml(p)["version"] == "b"
    p.write_text("version: [broken\n")
    os.utime(p, ns=(time.time_ns(), time.time_ns() + 2_000_000))
    assert scrubber.load_yaml(p)["version"] == "b"            # a broken edit keeps the last good version


def test_context_and_run_on_a_bill():
    from datetime import datetime, timezone
    row = {"admitted_at": datetime(2026, 6, 10, tzinfo=timezone.utc), "discharged_at": datetime(2026, 6, 13, tzinfo=timezone.utc),
           "procedure_id": "lapchole", "icd10": "K35.8", "balance_available": 50000, "inception_date": None}
    lines = [{"category": "room", "qty": 6, "rate": 2500}, {"category": "ot", "qty": 1, "rate": 40000}]
    docs = [{"id": 1, "doc_type": "bill"}]
    fields = [{"name": "total_amount", "value": "60000", "document_id": 1}]
    got = {r["rule_id"] for r in re_.run(re_.layers("insurer"), re_.context(row, lines, fields, docs, None))}
    assert got == {"coverage.balance", "consistency.room_days", "coding.icd_matches_procedure", "arithmetic.bill_total"}
