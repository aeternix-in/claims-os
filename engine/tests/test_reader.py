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


def test_agreement_raises_confidence():
    m = by(rd.merge(rr([F("patient_name", "Ravi Kumar")]), [ai("patient_name", "Mr. Ravi Kumar", 0.9)]))
    f = m["patient_name"]
    assert f.confidence > 0.9 and not f.needs_review and not f.flags
    assert "+" in f.method and len(f.sources) == 2


def test_disagreement_goes_to_review():
    f = by(rd.merge(rr([F("policy_number", "IC-2026-778812")]), [ai("policy_number", "IC-2026-778872", 0.97)]))["policy_number"]
    assert f.needs_review and "readers_disagree" in f.flags and f.confidence <= 0.6
    assert {s["value"] for s in f.sources} == {"IC-2026-778812", "IC-2026-778872"}


def test_ai_only_keeps_its_confidence_and_page():
    f = by(rd.merge(rr([]), [ai("age", "34", 0.88, page=2, quote="Age: 34 yrs")]))["age"]
    assert f.confidence == 0.88 and f.page == 2 and f.quote == "Age: 34 yrs" and not f.needs_review


def test_low_ai_confidence_goes_to_review():
    f = by(rd.merge(rr([]), [ai("diagnosis", "Dengue fever", 0.55)]))["diagnosis"]
    assert f.needs_review


def test_regex_only_on_ocr_needs_review_but_on_pdf_text_does_not():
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
    f = by(rd.merge(rr([]), [ai(name, value, 0.99)]))[name]
    assert flag in f.flags and f.confidence <= 0.5 and f.needs_review


def test_normalisation():
    assert rd.normalise("admission_date", "3 Nov 2026") == "03/11/2026"
    assert rd.normalise("total_amount", "₹1,16,250.00") == "116250.00"
    assert rd.normalise("icd10", "k80.2") == "K80.2"
    assert rd.normalise("sex", "Female") == "F"
    assert rd.same("total_amount", "116250", "1,16,250.00")
    assert rd.same("treating_doctor", "Dr. A. Menon", "A Menon")


def test_ai_fields_outside_the_list_are_dropped_and_best_reading_kept():
    m = by(rd.merge(rr([]), [ai("favourite_colour", "blue"), ai("age", "34", 0.6), ai("age", "34", 0.9)]))
    assert "favourite_colour" not in m and m["age"].confidence == 0.9


def test_page_is_clamped_to_the_document():
    assert by(rd.merge(rr([]), [ai("age", "34", page=9)]))["age"].page == 2


def test_read_fields_uses_the_gateway(fake):
    seen = {}

    def answer(prompt, images):
        seen["prompt"], seen["images"] = prompt, images
        return {"doc_type": "discharge_summary", "fields": [ai("patient_name", "Ravi Kumar", 0.93)]}

    fake.answer("extract_fields", answer)
    fields, status, dt = rd.read_fields(rr([F("patient_name", "Ravi Kumar")]), b"%PDF-", "application/pdf")
    assert status == "ok" and dt == "discharge_summary" and by(fields)["patient_name"].confidence > 0.93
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
