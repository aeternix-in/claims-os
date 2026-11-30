"""Model gateway. The ONLY place in the engine that talks to a model provider.

Rules (from the 7-engine architecture):
- Every call names a purpose from PURPOSES; anything else is refused.
- Each purpose is tied to a model tier; the tier maps to a model in settings, so models can be swapped
  per tier without code changes (e.g. AI Studio now, Vertex AI in India later).
- Identifiers the task doesn't need are masked before sending.
- Every call is written to `model_calls` (purpose, model, tokens, latency) - never the prompt itself.

Providers: "fake" (default; deterministic, no network - for tests and demos) and "gemini" (Google AI
Studio REST API). NOTE: AI Studio's free tier is for synthetic/demo data only; switch the provider to
Vertex AI in an Indian region before real patient data.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable

import httpx
from fastapi import APIRouter, Depends, HTTPException

from .auth import User, current_user
from .config import get_settings
from .db import tx


# ---------------------------------------------------------------- purposes
@dataclass(frozen=True)
class Purpose:
    name: str
    engine: str
    tier: str            # small | mid | large | embed
    description: str
    mask: bool = True    # mask identifiers before sending


PURPOSES: dict[str, Purpose] = {p.name: p for p in [
    Purpose("sort_pages", "1 Ingestion", "small", "Sort pages by document type"),
    Purpose("extract_fields", "1 Ingestion", "mid", "Extract fields from a page, each with its page and confidence",
            mask=False),   # reading the policy number / name off the page IS the task
    Purpose("clinical_defence", "3 Scrubber", "large", "Answer the fixed clinical-defence questions from the record"),
    Purpose("classify_payer_message", "5 Submission & Tracking", "small", "Classify a message from a payer"),
    Purpose("read_settlement_letter", "5 Submission & Tracking", "mid", "Read a settlement letter"),
    Purpose("split_query", "6 Query", "small", "Split a query into asks and classify each"),
    Purpose("draft_reply", "6 Query", "mid", "Draft a reply from retrieved evidence, every sentence cited"),
    Purpose("check_draft", "6 Query", "small", "Check a draft against its sources"),
    Purpose("index_reply", "7 Knowledge", "embed", "Index a sent reply for retrieval"),
]}


class GatewayError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------- masking
# Verhoeff tables: every Aadhaar number ends in a Verhoeff check digit, so a random 12-digit number
# (a UTR, an RRN, a claim reference) passes only 1 time in 10.
_VD = [[0,1,2,3,4,5,6,7,8,9],[1,2,3,4,0,6,7,8,9,5],[2,3,4,0,1,7,8,9,5,6],[3,4,0,1,2,8,9,5,6,7],[4,0,1,2,3,9,5,6,7,8],
       [5,9,8,7,6,0,4,3,2,1],[6,5,9,8,7,1,0,4,3,2],[7,6,5,9,8,2,1,0,4,3],[8,7,6,5,9,3,2,1,0,4],[9,8,7,6,5,4,3,2,1,0]]
_VP = [[0,1,2,3,4,5,6,7,8,9],[1,5,7,6,2,8,3,0,9,4],[5,8,0,3,7,9,6,1,4,2],[8,9,1,6,0,4,3,5,2,7],[9,4,5,3,1,2,6,8,7,0],
       [4,2,8,6,5,7,3,9,0,1],[2,7,9,3,8,0,6,4,1,5],[7,0,4,6,9,1,3,2,5,8]]


def verhoeff_ok(num: str) -> bool:
    c = 0
    for i, d in enumerate(reversed(num)):
        c = _VD[c][_VP[i % 8][int(d)]]
    return c == 0


_AADHAAR = re.compile(r"(?<![\w-])([2-9]\d{3})\s?(\d{4})\s?(\d{4})(?![\w-])")
# words that mark a 12-digit number as a payment or claim reference, never an Aadhaar
_REF_WORDS = re.compile(r"(utr|rrn|ref(erence)?|txn|transaction|neft|imps|rtgs|cheque|chq|claim|ccn|al|bill)\W{0,4}(no|num(ber)?|id)?\.?\W{0,6}$", re.I)


def _mask_aadhaar(text: str) -> tuple[str, int]:
    n = 0

    def sub(m):
        nonlocal n
        digits = "".join(m.groups())
        if _REF_WORDS.search(text[max(0, m.start() - 24):m.start()]) or not verhoeff_ok(digits):
            return m.group(0)
        n += 1
        return "[AADHAAR]"
    return _AADHAAR.sub(sub, text), n


_MASKS = [
    ("PHONE", re.compile(r"(?<!\d)(?:\+91[\s-]?)?[6-9]\d{9}(?!\d)")),
    ("EMAIL", re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")),
    ("PAN", re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")),
]


def mask(text: str) -> tuple[str, int]:
    """Replace identifiers a model task doesn't need with placeholders. Returns (text, count)."""
    text, n = _mask_aadhaar(text)
    for label, rx in _MASKS:
        text, k = rx.subn(f"[{label}]", text)
        n += k
    return text, n


# ---------------------------------------------------------------- result
@dataclass
class ModelResult:
    purpose: str
    model: str
    provider: str
    text: str = ""
    data: Any = None                 # parsed JSON when a schema was asked for
    embedding: list[float] | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    latency_ms: int = 0
    masked_items: int = 0


@dataclass
class Image:
    mime: str
    data: bytes


# ---------------------------------------------------------------- providers
class FakeProvider:
    """Deterministic, offline. Register canned answers per purpose with `fake.answer(purpose, fn)`;
    otherwise returns an empty JSON object (schema calls) or a short echo."""
    name = "fake"

    def __init__(self):
        self.handlers: dict[str, Callable[[str, list[Image]], Any]] = {}

    def answer(self, purpose: str, fn: Callable[[str, list[Image]], Any]):
        self.handlers[purpose] = fn

    def generate(self, model, purpose, prompt, images, schema, system):
        if purpose in self.handlers:
            out = self.handlers[purpose](prompt, images)
        else:
            out = {} if schema else f"[fake:{purpose}] {prompt[:80]}"
        text = out if isinstance(out, str) else json.dumps(out)
        return text, len(prompt) // 4, len(text) // 4

    def embed(self, model, text):
        h = hashlib.sha256(text.encode()).digest()
        return [b / 255 for b in h[:32]], len(text) // 4


class GeminiProvider:
    """Google AI Studio (Generative Language API, v1beta)."""
    name = "gemini"
    BASE = "https://generativelanguage.googleapis.com/v1beta"

    def __init__(self, api_key: str, timeout: float = 90):
        if not api_key:
            raise GatewayError("no_key", "GEMINI_API_KEY is not set")
        self.key = api_key
        self.client = httpx.Client(timeout=timeout)

    def _post(self, path: str, body: dict) -> dict:
        for attempt in range(3):
            r = self.client.post(f"{self.BASE}/{path}", params={"key": self.key}, json=body)
            if r.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(1.5 * (attempt + 1))
                continue
            if r.status_code >= 400:
                raise GatewayError("provider_error", f"{r.status_code}: {r.text[:300]}")
            return r.json()
        raise GatewayError("provider_error", "retries exhausted")

    def generate(self, model, purpose, prompt, images, schema, system):
        parts: list[dict] = [{"text": prompt}]
        parts += [{"inline_data": {"mime_type": im.mime, "data": base64.b64encode(im.data).decode()}} for im in images]
        body: dict = {"contents": [{"role": "user", "parts": parts}],
                      "generationConfig": {"temperature": 0.1}}
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        if schema:
            body["generationConfig"]["responseMimeType"] = "application/json"
            body["generationConfig"]["responseSchema"] = schema
        j = self._post(f"models/{model}:generateContent", body)
        cands = j.get("candidates") or []
        if not cands:
            raise GatewayError("blocked", f"no candidates: {json.dumps(j.get('promptFeedback', {}))[:200]}")
        text = "".join(p.get("text", "") for p in cands[0].get("content", {}).get("parts", []))
        u = j.get("usageMetadata", {})
        return text, u.get("promptTokenCount"), u.get("candidatesTokenCount")

    def embed(self, model, text):
        j = self._post(f"models/{model}:embedContent", {"content": {"parts": [{"text": text}]}})
        return j["embedding"]["values"], None


_provider = None


def provider():
    global _provider
    if _provider is None:
        s = get_settings()
        _provider = GeminiProvider(s.gemini_api_key or "") if s.model_provider == "gemini" else FakeProvider()
    return _provider


def set_provider(p) -> None:
    """Tests and demos swap the provider here."""
    global _provider
    _provider = p


def model_for(tier: str) -> str:
    s = get_settings()
    return {"small": s.model_small, "mid": s.model_mid, "large": s.model_large, "embed": s.model_embed}[tier]


# ---------------------------------------------------------------- the call
def _log(row: dict) -> None:
    try:
        with tx() as c:
            c.execute("""insert into model_calls (hospital_id, case_id, purpose, engine, provider, model, status, error,
                         prompt_sha256, masked_items, input_tokens, output_tokens, latency_ms, actor_id)
                         values (%(hospital_id)s, %(case_id)s, %(purpose)s, %(engine)s, %(provider)s, %(model)s,
                         %(status)s, %(error)s, %(prompt_sha256)s, %(masked_items)s, %(input_tokens)s,
                         %(output_tokens)s, %(latency_ms)s, %(actor_id)s)""", row)
    except Exception:   # logging must never break the engine (e.g. unit tests with no database)
        if get_settings().gateway_log_strict:
            raise


def call(purpose: str, prompt: str, *, hospital_id: str | None = None, case_id: str | None = None,
         actor_id: str | None = None, images: list[Image] | None = None, schema: dict | None = None,
         system: str | None = None) -> ModelResult:
    """Run one model call for a registered purpose. Raises GatewayError on refusal or provider failure."""
    p = PURPOSES.get(purpose)
    prov = provider()
    row = dict(hospital_id=hospital_id, case_id=case_id, purpose=purpose, engine=p.engine if p else "?",
               provider=prov.name, model="-", status="refused", error=None, prompt_sha256=None, masked_items=0,
               input_tokens=None, output_tokens=None, latency_ms=0, actor_id=actor_id)
    if not p:
        row["error"] = "unknown purpose"
        _log(row)
        raise GatewayError("unknown_purpose", f"'{purpose}' is not a registered purpose")

    model = model_for(p.tier)
    sent, n_masked = mask(prompt) if p.mask else (prompt, 0)
    row.update(model=model, masked_items=n_masked, prompt_sha256=hashlib.sha256(sent.encode()).hexdigest())
    t0 = time.monotonic()
    res = ModelResult(purpose=purpose, model=model, provider=prov.name, masked_items=n_masked)
    try:
        if p.tier == "embed":
            res.embedding, res.input_tokens = prov.embed(model, sent)
        else:
            res.text, res.input_tokens, res.output_tokens = prov.generate(model, purpose, sent, images or [],
                                                                           schema, system)
            if schema:
                res.data = _parse_json(res.text)
        row["status"] = "ok"
    except GatewayError as e:
        row.update(status="error", error=f"{e.code}: {e}"[:500])
        raise
    except Exception as e:
        row.update(status="error", error=f"{type(e).__name__}: {e}"[:500])
        raise GatewayError("provider_error", str(e)) from e
    finally:
        res.latency_ms = row["latency_ms"] = int((time.monotonic() - t0) * 1000)
        row.update(input_tokens=res.input_tokens, output_tokens=res.output_tokens)
        _log(row)
    return res


def _parse_json(text: str) -> Any:
    t = text.strip()
    if t.startswith("```"):
        t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t)
    try:
        return json.loads(t)
    except json.JSONDecodeError as e:
        raise GatewayError("bad_json", f"model did not return JSON: {t[:120]}") from e


# ---------------------------------------------------------------- routes
router = APIRouter(prefix="/gateway", tags=["model gateway"])


@router.get("/purposes")
def purposes(user: User = Depends(current_user)):
    s = get_settings()
    return {"provider": s.model_provider,
            "purposes": [{"name": p.name, "engine": p.engine, "tier": p.tier, "model": model_for(p.tier),
                          "description": p.description, "masks_identifiers": p.mask} for p in PURPOSES.values()]}


@router.get("/calls")
def calls(limit: int = 50, user: User = Depends(current_user)):
    if user.role not in ("owner", "admin"):
        raise HTTPException(403, {"code": "role", "message": "Owner or admin only"})
    with tx() as c:
        by_purpose = c.execute("""select purpose, engine, count(*) as calls,
                                  count(*) filter (where status <> 'ok') as failed,
                                  coalesce(sum(input_tokens),0) as input_tokens,
                                  coalesce(sum(output_tokens),0) as output_tokens,
                                  coalesce(avg(latency_ms),0)::int as avg_ms
                                  from model_calls where hospital_id=%s group by purpose, engine order by engine""",
                               (user.hospital_id,)).fetchall()
        latest = c.execute("""select id, case_id, purpose, engine, provider, model, status, error, masked_items,
                              input_tokens, output_tokens, latency_ms, created_at from model_calls
                              where hospital_id=%s order by id desc limit %s""",
                           (user.hospital_id, min(limit, 500))).fetchall()
    return {"by_purpose": by_purpose, "latest": latest}
