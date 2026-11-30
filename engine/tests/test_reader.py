"""Engine 1: AI reader merge rules, validation, fallbacks. No network, no database."""
import os

import pytest

os.environ.setdefault("SUPABASE_URL", "http://x")
os.environ.setdefault("DATABASE_URL", "postgresql://nobody@127.0.0.1:1/none")

from app import gateway as gw, reader as rd  # noqa: E402
from app.intake import Field, ReadResult  # noqa: E402


@pytest.fixture(autouse=True)
def fake(monkeypatch):
    f = gw.FakeProvider()
    gw.set_provider(f)
    monkeypatch.setattr(gw, "_log", lambda row: None)
    monkeypatch.setattr(gw, "_cache_get", lambda key: None)
    monkeypatch.setattr(gw, "_cache_put", lambda *a: None)
    yield f
    gw.set_provider(None)
    gw.get_settings.cache_clear()


def rr(fields, method="pdf-text", pages=None):
    return ReadResult(pages=pages or ["page one text", "page two text"], method=method, doc_type="discharge_summary",
                      fields=fields)


def F(name, value, page=1):
    return Field(name, value, page, 10, 10 + len(value), f"... {value} ...")


def ai(name, value, conf=0.95, page=1, quote=None):
    return {"name": name, "value": value, "page": page, "quote": quote or value, "confidence": conf}


def by(fields):
    return {f.name: f for f in fields}


def test_text_layer_and_model_agree_is_full_confidence():
    m = by(rd.merge(rr([F("patient_name", "Ravi Kumar")], pages=["Patient Name: Ravi Kumar", ""]),
                    [ai("patient_name", "Mr. Ravi Kumar", 0.3, quote="Patient Name: Ravi Kumar")]))
    f = m["patient_name"]
    assert f.confidence == 1.0 and not f.needs_review and not f.flags          # model's own 0.3 is ignored
    assert "text_layer" in f.method and "llm_t1" in f.method and len(f.sources) == 2


def test_disagreement_goes_to_review():
    f = by(rd.merge(rr([F("policy_number", "IC-2026-778812")], pages=["Policy No: IC-2026-778872", ""]),
                    [ai("policy_number", "IC-2026-778872", 0.99, quote="Policy No: IC-2026-778872")]))["policy_number"]
    assert f.needs_review and "readers_disagree" in f.flags and f.confidence == 0.5
    assert f.value == "IC-2026-778812"                                         # the text layer wins the value
    assert {s["value"] for s in f.sources} == {"IC-2026-778812", "IC-2026-778872"}


def test_one_model_read_with_its_quote_on_the_page_is_point_eight():
    f = by(rd.merge(rr([], pages=["", "Age: 34 yrs Sex: M"]), [ai("age", "34", 0.2, page=2, quote="Age: 34 yrs")]))["age"]
    assert f.confidence == 0.8 and f.page == 2 and not f.needs_review


def test_a_quote_not_on_the_page_fails():
    f = by(rd.merge(rr([], pages=["Provisional diagnosis: Cholelithiasis"]),
                    [ai("diagnosis", "Dengue fever", 0.99, quote="Diagnosis: Dengue fever")]))["diagnosis"]
    assert "quote_not_on_page" in f.flags and f.confidence == 0.5 and f.needs_review


def test_amounts_and_ids_need_two_reads():
    f = by(rd.merge(rr([], pages=["Grand total Rs 1,16,250"]), [ai("total_amount", "116250", 0.99, quote="Grand total Rs 1,16,250")]))["total_amount"]
    assert f.confidence == 0.8 and f.needs_review                              # one read: a person checks it
    f2 = by(rd.merge(rr([], pages=["Grand total Rs 1,16,250"]), [ai("total_amount", "116250", quote="Grand total Rs 1,16,250")],
                     {"total_amount": {"name": "total_amount", "value": "1,16,250", "confidence": 0.9}}))["total_amount"]
    assert f2.confidence == 0.95 and not f2.needs_review                       # tier-2 re-read agrees


def test_regex_on_ocr_alone_is_one_read():
    assert by(rd.merge(rr([F("uhid", "IP2602358")], method="ocr-tesseract"), []))["uhid"].needs_review
    assert not by(rd.merge(rr([F("uhid", "IP2602358")], method="pdf-text"), []))["uhid"].needs_review


@pytest.mark.parametrize("name,value,flag", [
    ("admission_date", "31/02/2026", "invalid_date"),
    ("admission_date", "12/03/1987", "implausible_date"),
    ("total_amount", "abc", "invalid_amount"),
    ("icd10", "K802X", "invalid_icd10"),
    ("age", "230", "invalid_age"),
])
def test_invalid_values_are_capped(name, value, flag):
    f = by(rd.merge(rr([], pages=[f"x {value} y"]), [ai(name, value, 0.99, quote=value)]))[name]
    assert flag in f.flags and f.confidence == 0.5 and f.needs_review


def test_normalisation():
    assert rd.normalise("admission_date", "3 Nov 2026") == "03/11/2026"
    assert rd.normalise("total_amount", "₹1,16,250.00") == "116250.00"
    assert rd.normalise("icd10", "k80.2") == "K80.2"
    assert rd.normalise("sex", "Female") == "F"
    assert rd.same("total_amount", "116250", "1,16,250.00")
    assert rd.same("treating_doctor", "Dr. A. Menon", "A Menon")


def test_ai_fields_outside_the_list_are_dropped():
    m = by(rd.merge(rr([], pages=["Age 34"]), [ai("favourite_colour", "blue"), ai("age", "34", 0.6, quote="Age 34")]))
    assert "favourite_colour" not in m and m["age"].confidence == 0.8


def test_page_is_clamped_to_the_document():
    assert by(rd.merge(rr([]), [ai("age", "34", page=9)]))["age"].page == 2


def test_read_fields_uses_the_gateway(fake):
    seen = {}

    def answer(prompt, images):
        seen["prompt"], seen["images"] = prompt, images
        return {"doc_type": "discharge_summary", "fields": [ai("patient_name", "Ravi Kumar", 0.93, quote="Ravi Kumar")]}

    fake.answer("extract_fields", answer)
    fields, status, dt = rd.read_fields(rr([F("patient_name", "Ravi Kumar")], pages=["Ravi Kumar", ""]), b"%PDF-", "application/pdf")
    assert status == "ok" and dt == "discharge_summary" and by(fields)["patient_name"].confidence == 1.0
    assert "--- page 1 ---" in seen["prompt"] and seen["images"] == []


def test_images_are_sent_for_photos(fake):
    fake.answer("extract_fields", lambda p, im: {"doc_type": "investigation", "fields": [],
                                                 "n": len(im)} if im else {"doc_type": "other", "fields": []})
    _, status, dt = rd.read_fields(rr([], method="ocr-tesseract"), b"\x89PNG....", "image/png")
    assert dt == "investigation"


def test_ai_failure_falls_back_to_regex(fake):
    def boom(p, im):
        raise gw.GatewayError("provider_error", "down")
    fake.answer("extract_fields", boom)
    fields, status, _ = rd.read_fields(rr([F("uhid", "IP2602358")]), b"%PDF-", "application/pdf")
    assert status == "error: provider_error" and by(fields)["uhid"].value == "IP2602358"


def test_nothing_to_read_is_skipped():
    fields, status, _ = rd.read_fields(rr([], pages=["", "  "]), b"%PDF-", "application/pdf")
    assert fields == [] and status.startswith("skipped")


def test_weak_amounts_are_re_read_by_tier_two(fake):
    calls = []
    fake.answer("extract_fields", lambda p, im: calls.append("t1") or {"doc_type": "bill", "fields": [
        ai("total_amount", "116250", quote="Grand total Rs 1,16,250")]})
    fake.answer("extract_reread", lambda p, im: calls.append("t2") or {"fields": [ai("total_amount", "116250", 0.7)]})
    fields, status, _ = rd.read_fields(rr([], pages=["Grand total Rs 1,16,250"]), b"%PDF-", "application/pdf")
    f = by(fields)["total_amount"]
    assert calls == ["t1", "t2"] and f.confidence == 0.95 and not f.needs_review and "llm_t2" in f.method
