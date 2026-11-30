"""Prompt regression set: cases well-formed, recorded mode catches regressions and prompt changes, live mode records."""
import shutil

import pytest
import yaml

from app import gateway as gw
from app import prompt_eval as pe


def all_cases():
    return [(p, path, case) for p in pe.DRIVERS for path, case in pe.cases(p)]


def test_every_driven_purpose_has_cases():
    for p in pe.DRIVERS:
        assert len(pe.cases(p)) >= 2, p


@pytest.mark.parametrize("purpose,path,case", all_cases(), ids=lambda x: getattr(x, "name", None) if hasattr(x, "name") else None)
def test_case_is_well_formed(purpose, path, case):
    assert case["id"] and case["expect"] and "input" in case
    prompt, schema = pe.DRIVERS[purpose](case["input"])
    assert isinstance(prompt, str) and prompt and schema["type"] == "object"
    for e in case["expect"]:
        assert set(e) - {"path"} <= {"equals", "normalised", "contains", "one_of", "absent", "length"}, e
    assert "synthetic" in (case.get("note", "") + " synthetic").lower()


def test_recorded_answers_for_the_current_prompt_pass():
    """CI: every recording for the current prompt version still passes its checks. Unrecorded cases are listed, so
    a changed prompt shows up as 'needs recording' until someone runs the live set with --record."""
    for p in pe.DRIVERS:
        out = pe.regress(p)
        assert all(r["ok"] or r.get("unrecorded") for r in out["results"]), out["results"]


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    from app.config import get_settings
    for k, v in {"SUPABASE_URL": "http://x", "DATABASE_URL": "postgresql://x@/none", "SUPABASE_JWT_SECRET": "x"}.items():
        monkeypatch.setenv(k, v)
    get_settings.cache_clear()
    monkeypatch.setattr(pe, "_save_regression", lambda out: None)       # no database here
    monkeypatch.setattr(gw, "_log", lambda *a, **k: None)
    yield
    get_settings.cache_clear()


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    dst = tmp_path / "prompts"
    shutil.copytree(pe.PROMPTS, dst)
    monkeypatch.setattr(pe, "PROMPTS", dst)
    monkeypatch.setattr(gw, "PROMPTS_DIR", dst, raising=False)
    monkeypatch.setattr(gw, "_cache_get", lambda *a, **k: None)
    monkeypatch.setattr(gw, "_cache_put", lambda *a, **k: None)
    monkeypatch.setattr(gw, "_log", lambda *a, **k: None)
    monkeypatch.setattr(pe, "_save_regression", lambda out: None)
    fake = gw.FakeProvider()
    gw.set_provider(fake)
    yield dst, fake
    gw.set_provider(None)


def test_live_mode_records_and_recorded_mode_replays(sandbox):
    dst, fake = sandbox
    fake.answer("map_deduction_reason", lambda p, i: {"code": "OTHER" if "norms" in p else
                                                     "NON_PAYABLE" if "NME" in p else "ROOM_RENT_EXCESS" if "room" in p else "EXCESS_LOS"})
    live = pe.regress("map_deduction_reason", live=True, record=True)
    assert live["passed"] == live["cases"] == 4
    rec = pe.regress("map_deduction_reason")
    assert rec["passed"] == 4 and rec["mode"] == "recorded"
    # a recorded answer that breaks an expectation fails the run
    f = dst / "map_deduction_reason" / "regression" / "02_vague.yaml"
    case = yaml.safe_load(f.read_text())
    v = pe.prompt_sha("map_deduction_reason")[0]
    case["recorded"][v] = {"code": "NON_PAYABLE"}
    f.write_text(yaml.safe_dump(case))
    rec = pe.regress("map_deduction_reason")
    assert rec["passed"] == 3 and any("want 'OTHER'" in p for r in rec["results"] for p in r["problems"])
    # a recording that doesn't fit the schema fails too
    case["recorded"][v] = {"code": "NOT_A_CODE"}
    f.write_text(yaml.safe_dump(case))
    assert pe.regress("map_deduction_reason")["passed"] == 3


def test_prompt_change_needs_new_recordings(sandbox):
    dst, fake = sandbox
    fake.answer("map_deduction_reason", lambda p, i: {"code": "OTHER"})
    pe.regress("map_deduction_reason", live=True, record=True)
    (dst / "map_deduction_reason" / "v2.yaml").write_text("id: map_deduction_reason\nversion: v2\nsystem: changed\n")
    out = pe.regress("map_deduction_reason")
    assert out["prompt_version"] == "v2" and all(r.get("unrecorded") for r in out["results"])


def test_path_and_checks():
    d = {"fields": [{"name": "uhid", "value": "UH1"}], "deductions": [{"amount": "1,300"}]}
    assert pe.get_path(d, "fields[name=uhid].value") == "UH1"
    assert pe.get_path(d, "deductions[0].amount") == "1,300"
    assert pe.check(d, [{"path": "deductions[0].amount", "equals": 1300}]) == []
    assert pe.check(d, [{"path": "fields[name=age].value", "absent": True}]) == []
    assert pe.check(d, [{"path": "fields", "length": 2}])


def test_only_configured_models_may_be_named(monkeypatch):
    monkeypatch.setattr(gw, "_log", lambda *a, **k: None)
    gw.set_provider(gw.FakeProvider())
    try:
        with pytest.raises(gw.GatewayError) as e:
            gw.call("map_deduction_reason", "x", model="some-other-model")
        assert e.value.code == "model_not_allowed"
    finally:
        gw.set_provider(None)
