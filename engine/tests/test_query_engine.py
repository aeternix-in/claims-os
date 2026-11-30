"""Engine 6 without a database: citation verification, unsupported sentences removed, the uncited-sentence gate."""
import os

import pytest

os.environ.setdefault("SUPABASE_URL", "http://x")
os.environ.setdefault("DATABASE_URL", "postgresql://nobody@127.0.0.1:1/none")

from app import gateway as gw, query_engine as qe  # noqa: E402

EV = [{"ref": "D0", "kind": "computed", "label": "Facts", "pages": [{"page": 1, "text": "Length of stay: 4 days. Gross bill: Rs 1,16,250."}]},
      {"ref": "D1", "kind": "document", "document_id": "doc-1", "label": "investigation (usg.pdf)",
       "pages": [{"page": 1, "text": "USG ABDOMEN"}, {"page": 2, "text": "Impression: multiple calculi in gall bladder, wall thickness 4 mm."}]}]


@pytest.fixture(autouse=True)
def fake(monkeypatch):
    f = gw.FakeProvider()
    gw.set_provider(f)
    monkeypatch.setattr(gw, "_log", lambda row: None)
    monkeypatch.setattr(gw, "_cache_get", lambda k: None)
    monkeypatch.setattr(gw, "_cache_put", lambda *a: None)
    yield f
    gw.set_provider(None)
    gw.get_settings.cache_clear()


def S(s, cites=(), courtesy=False):
    return {"s": s, "courtesy": courtesy, "cites": [{"ref": r, "page": p, "quote": q} for r, p, q in cites]}


def test_cited_and_supported_sentences_survive_and_invented_ones_do_not(fake):
    fake.answer("check_draft", lambda p, im: {"results": [{"i": 0, "supported": True}, {"i": 1, "supported": False}]})
    draft = {"answers": [{"ask_no": 1, "attachments": ["D1"], "needs_input": False, "sentences": [
        S("The ultrasound shows multiple gall bladder calculi.", [("D1", 1, "multiple calculi in gall bladder")]),   # wrong page: found on p2
        S("The stay was four days.", [("D0", 1, "Length of stay: 4 days")]),                                        # model says unsupported
        S("Histopathology confirmed chronic cholecystitis.", [("D1", 2, "histopathology confirmed chronic cholecystitis")]),  # invented
        S("Platelets were 42,000 on day 2."),                                                                         # no citation
        S("Please find the report attached.", courtesy=True),
    ]}]}
    answers, removed = qe.verify(draft, EV, {1: ["D0", "D1"]}, hospital_id=None, case_id=None, actor_id=None)
    kept = [x["s"] for x in answers[0]["sentences"]]
    assert kept == ["The ultrasound shows multiple gall bladder calculi.", "Please find the report attached."]
    assert answers[0]["sentences"][0]["cites"][0]["page"] == 2                   # corrected to the page the quote is on
    whys = {r["s"]: r["why"] for r in removed}
    assert whys["Histopathology confirmed chronic cholecystitis."] == "no citation found in the record"
    assert whys["Platelets were 42,000 on day 2."] == "no citation"
    assert whys["The stay was four days."] == "the quote does not support it"
    assert answers[0]["attachments"] == ["D1"] and not answers[0]["needs_input"]


def test_an_ask_left_with_no_supported_fact_needs_input(fake):
    fake.answer("check_draft", lambda p, im: {"results": []})
    draft = {"answers": [{"ask_no": 1, "attachments": [], "needs_input": False,
                          "sentences": [S("The biopsy was benign.", [("D1", 2, "benign biopsy")])]}]}
    answers, removed = qe.verify(draft, EV, {1: ["D0", "D1"]}, hospital_id=None, case_id=None, actor_id=None)
    assert answers[0]["needs_input"] and answers[0]["sentences"] == [] and len(removed) == 1


def test_a_failed_support_check_lets_nothing_through(fake):
    def boom(p, im):
        raise gw.GatewayError("provider_error", "down")
    fake.answer("check_draft", boom)
    draft = {"answers": [{"ask_no": 1, "attachments": [], "needs_input": False,
                          "sentences": [S("Stay was 4 days.", [("D0", 1, "Length of stay: 4 days")])]}]}
    answers, removed = qe.verify(draft, EV, {1: ["D0"]}, hospital_id=None, case_id=None, actor_id=None)
    assert answers[0]["needs_input"] and removed[0]["why"] == "support check unavailable"


def test_courtesy_sentences_may_carry_no_facts():
    assert qe.is_courtesy({"s": "Please find the documents attached.", "courtesy": True})
    assert not qe.is_courtesy({"s": "Please note the bill was Rs 5,000.", "courtesy": True})


def test_compose_and_the_uncited_gate():
    answers = [{"ask_no": 1, "attachments": ["D1"], "needs_input": False, "sentences": [
        {"s": "The ultrasound shows multiple gall bladder calculi.", "courtesy": False, "cites": [{"ref": "D1", "page": 2, "quote": "x"}]},
        {"s": "Please find the report attached.", "courtesy": True, "cites": []}]},
        {"ask_no": 2, "attachments": [], "needs_input": True, "sentences": []}]
    asks = [{"text": "Send USG", "label": "missing_document"}, {"text": "Send histopathology", "label": "missing_document",
                                                                    "evidence_needed": "the histopathology report"}]
    body = qe.compose("Reply to query", answers, asks, EV, {"case_number": "L-1", "policy_number": "P-9", "hospital": "H", "signatory": "S"})
    assert "[D1 p2]" in body and "2. We will send the histopathology report separately." in body and "- [D1] investigation (usg.pdf)" in body
    assert qe.uncited_sentences(body) == []
    edited = body.replace("[D1 p2]", "") + "\n3. The patient also had dengue in 2024."
    assert len(qe.uncited_sentences(edited)) == 2


def test_doc_types_for_an_ask():
    assert "discharge_summary" in qe.doc_types_for({"text": "Please send the discharge summary", "label": "missing_document"})
    assert "investigation" in qe.doc_types_for({"text": "Justify admission", "label": "clinical_clarification"})
