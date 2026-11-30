"""Live check of the model gateway against Gemini (Google AI Studio). Synthetic text only.
Usage, from engine/ with GEMINI_API_KEY in .env or the environment:
    MODEL_PROVIDER=gemini python scripts/gemini_smoke.py
Prints one line per tier: model, tokens, latency, and the parsed answer. Nothing is written to the database."""
import os, sys
from pathlib import Path
ENGINE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ENGINE))
os.chdir(ENGINE)                     # so engine/.env is found from any folder
os.environ.setdefault("SUPABASE_URL", "http://x")
os.environ.setdefault("DATABASE_URL", "postgresql://nobody@127.0.0.1:1/none")
os.environ["MODEL_PROVIDER"] = "gemini"
from app import gateway as gw

gw._log = lambda row: None   # no database needed for the smoke test
gw._cache_get = lambda key: None
gw._cache_put = lambda *a: None
SCHEMA = {"type": "object", "properties": {
    "kind": {"type": "string", "enum": ["query", "approval", "denial", "settlement", "other"]},
    "asks": {"type": "array", "items": {"type": "string"}}}, "required": ["kind", "asks"]}
MSG = "Kindly provide the final bill, discharge summary and USG report for claim CL-123. Contact 9876543210."

checks = [
    ("small", lambda: gw.call("classify_payer_message", MSG, schema=SCHEMA).data),
    ("mid", lambda: gw.call("read_settlement_letter", "Settled Rs 75,514 against claim CL-123, deduction Rs 4,200 "
                            "for non-payable items. UTR 636201379845.", schema={"type": "object", "properties": {
                                "settled": {"type": "number"}, "deduction": {"type": "number"}, "utr": {"type": "string"}}}).data),
    ("large", lambda: gw.call("clinical_defence", "Record: 34M, fever 5 days, platelets 42,000, NS1 positive, admitted "
                              "for monitoring. Question: is in-patient admission justified? Answer yes/no with the quoted "
                              "evidence.", schema={"type": "object", "properties": {
                                  "answer": {"type": "string"}, "evidence": {"type": "array", "items": {"type": "string"}}}}).data),
    ("embed", lambda: f"{len(gw.call('index_reply', 'Discharge summary attached as requested.').embedding)} dimensions"),
]
ok = True
for tier, fn in checks:
    try:
        out = fn()
        print(f"{tier:6} {gw.model_for(tier):28} OK  {out}")
        if tier == "mid" and isinstance(out, dict) and out.get("utr") != "636201379845":
            ok = False
            print("       ^ UTR not read back exactly (masking or reading problem)")
    except Exception as e:
        ok = False
        print(f"{tier:6} {gw.model_for(tier):28} FAIL {e}")
sys.exit(0 if ok else 1)
