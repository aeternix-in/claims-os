"""Model gateway: purposes, masking, fake provider, Gemini request shape. No network, no database."""
import json
import os

import httpx
import pytest

os.environ.setdefault("SUPABASE_URL", "http://x")
os.environ.setdefault("DATABASE_URL", "postgresql://nobody@127.0.0.1:1/none")

from app import gateway as gw  # noqa: E402


@pytest.fixture(autouse=True)
def fake():
    f = gw.FakeProvider()
    gw.set_provider(f)
    yield f
    gw.set_provider(None)
    gw.get_settings.cache_clear()   # other test files set their own env


@pytest.fixture(autouse=True)
def no_db(monkeypatch):
    logged = []
    monkeypatch.setattr(gw, "_log", logged.append)
    monkeypatch.setattr(gw, "_cache_get", lambda key: None)        # no database in these tests
    monkeypatch.setattr(gw, "_cache_put", lambda *a: None)
    return logged


def test_unknown_purpose_is_refused_and_logged(no_db):
    with pytest.raises(gw.GatewayError) as e:
        gw.call("write_a_poem", "hello")
    assert e.value.code == "unknown_purpose"
    assert no_db[-1]["status"] == "refused"


def test_masking_identifiers():
    text, n = gw.mask("Call 9876543210 or +91 9123456780, Aadhaar 4991 8802 3710, a@b.in, PAN ABCDE1234F")
    assert n == 5
    assert "9876543210" not in text and "4991 8802 3710" not in text and "ABCDE1234F" not in text
    assert "[PHONE]" in text and "[AADHAAR]" in text and "[EMAIL]" in text and "[PAN]" in text


def test_payment_references_are_not_taken_for_aadhaar():
    # 636201379845 happens to pass the Aadhaar checksum; the word before it says it is a UTR
    for t in ["Settled. UTR 636201379845.", "NEFT ref no: 499188023710", "Claim No. 499188023710",
              "IMPS/RRN 499188023710"]:
        assert gw.mask(t) == (t, 0), t
    # fails the checksum, or starts with 0/1: not an Aadhaar
    assert gw.mask("number 499188023711")[1] == 0
    assert gw.mask("number 199188023710")[1] == 0
    # a real-looking Aadhaar with no reference word is masked, spaced or not
    assert gw.mask("ID 499188023710")[1] == 1


def test_masking_leaves_amounts_and_dates():
    text, n = gw.mask("Bill ₹1,16,250 on 2026-11-29, policy IC-2026-778812")
    assert n == 0 and "1,16,250" in text and "IC-2026-778812" in text


def test_call_masks_and_logs(fake, no_db):
    seen = {}
    fake.answer("classify_payer_message", lambda p, im: seen.setdefault("p", p) and {"kind": "query"})
    r = gw.call("classify_payer_message", "Please share discharge summary. Contact 9876543210",
                schema={"type": "object"}, hospital_id="h1", case_id="c1")
    assert r.data == {"kind": "query"}
    assert "9876543210" not in seen["p"] and r.masked_items == 1
    row = no_db[-1]
    assert row["status"] == "ok" and row["purpose"] == "classify_payer_message" and row["engine"] == "5 Submission & Tracking"
    assert row["model"] == gw.model_for("small") and len(row["prompt_sha256"]) == 64


def test_extraction_is_not_masked(fake):
    fake.answer("extract_fields", lambda p, im: {"seen": p})
    r = gw.call("extract_fields", "Mobile 9876543210", schema={"type": "object"})
    assert r.data["seen"] == "Mobile 9876543210" and r.masked_items == 0


def test_bad_json_is_an_error(fake, no_db):
    fake.answer("split_query", lambda p, im: "not json")
    with pytest.raises(gw.GatewayError) as e:
        gw.call("split_query", "x", schema={"type": "object"})
    assert e.value.code == "schema_invalid" and no_db[-1]["status"] == "error" and no_db[-1]["repaired"]


def test_json_in_code_fence_is_parsed():
    assert gw._parse_json('```json\n{"a": 1}\n```') == {"a": 1}


def test_embedding_purpose(fake):
    r = gw.call("index_reply", "reply text")
    assert r.embedding and len(r.embedding) == 32


def test_every_purpose_has_a_known_tier():
    for p in gw.PURPOSES.values():
        assert p.tier in ("small", "mid", "large", "embed")
        assert gw.model_for(p.tier)


def test_gemini_request_shape_and_usage():
    sent = {}

    def handler(req: httpx.Request):
        sent["url"] = str(req.url)
        sent["body"] = json.loads(req.content)
        return httpx.Response(200, json={
            "candidates": [{"content": {"parts": [{"text": '{"ok": true}'}]}}],
            "usageMetadata": {"promptTokenCount": 12, "candidatesTokenCount": 3}})

    g = gw.GeminiProvider("test-key")
    g.client = httpx.Client(transport=httpx.MockTransport(handler))
    gw.set_provider(g)
    r = gw.call("extract_fields", "read this", images=[gw.Image("image/png", b"\x89PNG")],
                schema={"type": "object"}, system="You read hospital documents.")
    assert r.data == {"ok": True} and r.input_tokens == 12 and r.output_tokens == 3
    assert f"models/{gw.model_for('mid')}:generateContent" in sent["url"] and "key=test-key" in sent["url"]
    b = sent["body"]
    assert b["generationConfig"]["responseMimeType"] == "application/json"
    assert b["contents"][0]["parts"][1]["inline_data"]["mime_type"] == "image/png"
    assert b["systemInstruction"]["parts"][0]["text"].startswith("You read")


def test_gemini_retries_then_fails():
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(503, text="busy")

    g = gw.GeminiProvider("k")
    g.client = httpx.Client(transport=httpx.MockTransport(handler))
    gw.set_provider(g)
    gw.time.sleep = lambda s: None
    with pytest.raises(gw.GatewayError):
        gw.call("split_query", "x")
    assert len(calls) == 3


def test_gemini_needs_a_key():
    with pytest.raises(gw.GatewayError):
        gw.GeminiProvider("")


# ---------------------------------------------------------------- hardening (spec 14)
def test_prompts_are_versioned_files():
    p = gw.load_prompt("extract_fields")
    assert p["version"] == "v1" and "Never guess" in p["system"]
    for name in gw.PURPOSES:
        assert gw.load_prompt(name)["version"] != "inline", name


def test_schema_failure_gets_one_repair_retry(fake, no_db):
    answers = iter(['{"kind": "maybe"}', '{"kind": "query", "asks": []}'])
    fake.answer("classify_payer_message", lambda p, im: next(answers))
    schema = {"type": "object", "properties": {"kind": {"type": "string", "enum": ["query", "approval"]},
              "asks": {"type": "array", "items": {"type": "string"}}}, "required": ["kind", "asks"]}
    r = gw.call("classify_payer_message", "x", schema=schema)
    assert r.data == {"kind": "query", "asks": []}
    assert no_db[-1]["repaired"] and no_db[-1]["schema_valid"] and no_db[-1]["prompt_version"] == "v1"


def test_schema_failure_twice_is_refused(fake, no_db):
    fake.answer("classify_payer_message", lambda p, im: '{"kind": 3}')
    with pytest.raises(gw.GatewayError) as e:
        gw.call("classify_payer_message", "x", schema={"type": "object", "properties": {"kind": {"type": "string"}}, "required": ["kind"]})
    assert e.value.code == "schema_invalid" and no_db[-1]["schema_valid"] is False


def test_circuit_breaker_opens_after_five_failures(fake, no_db):
    def boom(p, im):
        raise gw.GatewayError("provider_error", "down")
    fake.answer("split_query", boom)
    for _ in range(5):
        with pytest.raises(gw.GatewayError):
            gw.call("split_query", "x")
    with pytest.raises(gw.GatewayError) as e:
        gw.call("split_query", "x")
    assert e.value.code == "circuit_open"


def test_production_refuses_a_non_india_endpoint(monkeypatch):
    from app.config import get_settings
    get_settings.cache_clear()
    monkeypatch.setenv("APP_ENV", "production")
    gw.set_provider(gw.GeminiProvider("k"))                     # AI Studio: global endpoint
    with pytest.raises(RuntimeError):
        gw.check_region()
    gw.set_provider(gw.VertexProvider("proj", "asia-south1"))   # Mumbai: allowed
    gw.check_region()
    monkeypatch.setenv("APP_ENV", "dev")
    get_settings.cache_clear()


def test_cost_in_rupees_from_the_price_list(monkeypatch):
    from app.config import get_settings
    get_settings.cache_clear()
    monkeypatch.setenv("MODEL_PRICES_INR", '{"m": [10, 40]}')
    assert gw._price("m", 1_000_000, 500_000) == 30.0 and gw._price("other", 10, 10) is None
    get_settings.cache_clear()


def test_vertex_request_goes_to_mumbai(monkeypatch):
    monkeypatch.setenv("VERTEX_ACCESS_TOKEN", "t")
    sent = {}

    def handler(req):
        sent["url"] = str(req.url)
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "ok"}]}}], "usageMetadata": {}})
    v = gw.VertexProvider("aeternix-prod", "asia-south1")
    v.client = httpx.Client(transport=httpx.MockTransport(handler))
    gw.set_provider(v)
    gw.call("split_query", "x")
    assert sent["url"].startswith("https://asia-south1-aiplatform.googleapis.com/v1/projects/aeternix-prod/locations/asia-south1/")
