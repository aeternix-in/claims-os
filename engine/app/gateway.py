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
from .privacy import scrub_error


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
    Purpose("extract_reread", "1 Ingestion", "large", "Re-read fields that failed a check, at high resolution", mask=False),
    Purpose("clinical_defence", "3 Scrubber", "large", "Answer the fixed clinical-defence questions from the record"),
    Purpose("classify_payer_message", "5 Submission & Tracking", "small", "Classify a message from a payer"),
    Purpose("read_settlement_letter", "5 Submission & Tracking", "mid", "Read a settlement letter"),
    Purpose("map_deduction_reason", "5 Submission & Tracking", "small", "Map a deduction's reason text to the fixed reason list"),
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
from .privacy import AADHAAR_RX as _AADHAAR, REF_WORDS as _REF_WORDS, verhoeff_ok  # noqa: E402  (one implementation)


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
    cost_inr: float | None = None


@dataclass
class Image:
    mime: str
    data: bytes


# ---------------------------------------------------------------- providers
class FakeProvider:
    region = "local"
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
    """Google AI Studio (Generative Language API, v1beta). Global endpoint: synthetic data only."""
    name = "gemini"
    region = "global"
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

    @staticmethod
    def gemini_schema(node):
        """JSON Schema as Gemini accepts it: a type list with "null" (["number", "null"]) becomes the type plus
        "nullable": true. Gemini refuses the list form outright."""
        if isinstance(node, list):
            return [GeminiProvider.gemini_schema(x) for x in node]
        if not isinstance(node, dict):
            return node
        out = {k: GeminiProvider.gemini_schema(v) for k, v in node.items()}
        t = out.get("type")
        if isinstance(t, list):
            rest = [x for x in t if x != "null"]
            out["type"] = rest[0] if len(rest) == 1 else "string"
            if "null" in t:
                out["nullable"] = True
        return out

    def generate(self, model, purpose, prompt, images, schema, system):
        parts: list[dict] = [{"text": prompt}]
        parts += [{"inline_data": {"mime_type": im.mime, "data": base64.b64encode(im.data).decode()}} for im in images]
        body: dict = {"contents": [{"role": "user", "parts": parts}],
                      "generationConfig": {"temperature": 0}}
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        if schema:
            body["generationConfig"]["responseMimeType"] = "application/json"
            body["generationConfig"]["responseSchema"] = self.gemini_schema(schema)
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


class VertexProvider(GeminiProvider):
    """Gemini on Vertex AI in an Indian region (default asia-south1, Mumbai). Paid tier; per Google's terms
    customer data is not used for training. Auth: application default credentials (google-auth), or an
    access token in VERTEX_ACCESS_TOKEN for local tests."""
    name = "vertex"

    def __init__(self, project: str, location: str = "asia-south1", timeout: float = 120):
        if not project:
            raise GatewayError("no_project", "VERTEX_PROJECT is not set")
        self.project, self.region = project, location
        self.BASE = f"https://{location}-aiplatform.googleapis.com/v1/projects/{project}/locations/{location}/publishers/google"
        self.client = httpx.Client(timeout=timeout)
        self._creds = None

    def _token(self) -> str:
        import os
        if os.environ.get("VERTEX_ACCESS_TOKEN"):
            return os.environ["VERTEX_ACCESS_TOKEN"]
        try:
            import google.auth
            import google.auth.transport.requests
        except ImportError as e:
            raise GatewayError("no_auth", "pip install google-auth, or set VERTEX_ACCESS_TOKEN") from e
        if self._creds is None:
            self._creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        if not self._creds.valid:
            self._creds.refresh(google.auth.transport.requests.Request())
        return self._creds.token

    def _post(self, path: str, body: dict) -> dict:
        for attempt in range(3):
            r = self.client.post(f"{self.BASE}/{path}", json=body, headers={"Authorization": f"Bearer {self._token()}"})
            if r.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(1.5 * (attempt + 1))
                continue
            if r.status_code >= 400:
                raise GatewayError("provider_error", f"{r.status_code}: {r.text[:300]}")
            return r.json()
        raise GatewayError("provider_error", "retries exhausted")

    def embed(self, model, text):
        j = self._post(f"models/{model}:predict", {"instances": [{"content": text}]})
        return j["predictions"][0]["embeddings"]["values"], None


INDIA_REGIONS = ("asia-south1", "asia-south2", "ap-south-1", "ap-south-2")

_provider = None
_fallback = None


def _make(name: str | None):
    s = get_settings()
    if name == "gemini":
        return GeminiProvider(s.gemini_api_key or "")
    if name == "vertex":
        return VertexProvider(s.vertex_project or "", s.vertex_location)
    return FakeProvider()


def provider():
    global _provider
    if _provider is None:
        _provider = _make(get_settings().model_provider)
    return _provider


def fallback():
    global _fallback
    name = get_settings().model_fallback_provider
    if name and _fallback is None:
        _fallback = _make(name)
    return _fallback


def check_region() -> None:
    """Called at startup. In production every model endpoint must be in India (spec 18); else refuse to start."""
    s = get_settings()
    if s.app_env != "production":
        return
    for p in [provider(), fallback()]:
        if p is not None and getattr(p, "region", "") not in INDIA_REGIONS:
            raise RuntimeError(f"Model provider '{p.name}' is in region '{getattr(p, 'region', '?')}', outside India. "
                               "Set MODEL_PROVIDER=vertex (asia-south1) for production.")


def set_provider(p) -> None:
    """Tests and demos swap the provider here."""
    global _provider, _breaker
    _provider = p
    _breaker = {"fails": 0, "open_until": 0.0}


def model_for(tier: str) -> str:
    s = get_settings()
    return {"small": s.model_small, "mid": s.model_mid, "large": s.model_large, "embed": s.model_embed}[tier]


def allowed_models() -> set[str]:
    """A call may name a model only for the bake-off, and only one configured here."""
    s = get_settings()
    return {s.model_small, s.model_mid, s.model_large} | {m.strip() for m in (s.bakeoff_models or "").split(",") if m.strip()}


# ---------------------------------------------------------------- the call
def _log(row: dict) -> None:
    try:
        with tx() as c:
            c.execute("""insert into model_calls (hospital_id, case_id, purpose, engine, provider, model, status, error,
                         prompt_sha256, masked_items, input_tokens, output_tokens, latency_ms, actor_id, prompt_id,
                         prompt_version, region, cost_inr, schema_valid, checks_passed, cache_hit, repaired, run_mode)
                         values (%(hospital_id)s, %(case_id)s, %(purpose)s, %(engine)s, %(provider)s, %(model)s,
                         %(status)s, %(error)s, %(prompt_sha256)s, %(masked_items)s, %(input_tokens)s,
                         %(output_tokens)s, %(latency_ms)s, %(actor_id)s, %(prompt_id)s, %(prompt_version)s, %(region)s,
                         %(cost_inr)s, %(schema_valid)s, %(checks_passed)s, %(cache_hit)s, %(repaired)s, %(run_mode)s)""", row)
    except Exception:   # logging must never break the engine (e.g. unit tests with no database)
        if get_settings().gateway_log_strict:
            raise


# ---------------------------------------------------------------- prompts (versioned files, immutable)
PROMPTS_DIR = __import__("pathlib").Path(__file__).resolve().parent.parent / "prompts"


def load_prompt(purpose: str) -> dict:
    """prompts/<purpose>/<version>.yaml. The live version is PROMPT_VERSIONS[purpose], else the highest file."""
    import yaml
    d = PROMPTS_DIR / purpose
    if not d.exists():
        return {"id": purpose, "version": "inline", "system": None}
    want = json.loads(get_settings().prompt_versions or "{}").get(purpose)
    files = sorted(d.glob("v*.yaml"), key=lambda p: int(re.sub(r"\D", "", p.stem) or 0))
    path = d / f"{want}.yaml" if want else files[-1]
    return yaml.safe_load(path.read_text())


# ---------------------------------------------------------------- schema check (the subset our schemas use)
def validate(data: Any, schema: dict, path: str = "$") -> list[str]:
    t = schema.get("type")
    errs: list[str] = []
    if t == "object":
        if not isinstance(data, dict):
            return [f"{path}: expected an object"]
        for k in schema.get("required", []):
            if k not in data:
                errs.append(f"{path}.{k}: missing")
        for k, sub in (schema.get("properties") or {}).items():
            if k in data:
                errs += validate(data[k], sub, f"{path}.{k}")
    elif t == "array":
        if not isinstance(data, list):
            return [f"{path}: expected an array"]
        for i, x in enumerate(data[:200]):
            errs += validate(x, schema.get("items") or {}, f"{path}[{i}]")
    elif t == "string":
        if not isinstance(data, str):
            errs.append(f"{path}: expected a string")
        elif "enum" in schema and data not in schema["enum"]:
            errs.append(f"{path}: '{data[:40]}' is not one of the allowed values")
    elif t == "integer":
        if not isinstance(data, int) or isinstance(data, bool):
            errs.append(f"{path}: expected an integer")
    elif t == "number":
        if not isinstance(data, (int, float)) or isinstance(data, bool):
            errs.append(f"{path}: expected a number")
    elif t == "boolean" and not isinstance(data, bool):
        errs.append(f"{path}: expected true or false")
    return errs


# ---------------------------------------------------------------- circuit breaker
_breaker = {"fails": 0, "open_until": 0.0}
BREAKER_FAILS, BREAKER_COOLDOWN_S = 5, 60


def _price(model: str, tin: int | None, tout: int | None) -> float | None:
    prices = json.loads(get_settings().model_prices_inr or "{}").get(model)
    if not prices or tin is None:
        return None
    return round((tin or 0) * prices[0] / 1e6 + (tout or 0) * prices[1] / 1e6, 4)


def _cache_get(key: str) -> str | None:
    try:
        with tx() as c:
            r = c.execute("select response from ai_cache where request_sha256=%s", (key,)).fetchone()
        return r["response"] if r else None
    except Exception:
        return None


def _cache_put(key: str, hospital_id, purpose, model, version, text) -> None:
    try:
        with tx() as c:
            c.execute("""insert into ai_cache (request_sha256, hospital_id, purpose, model, prompt_version, response)
                         values (%s,%s,%s,%s,%s,%s) on conflict do nothing""", (key, hospital_id, purpose, model, version, text))
    except Exception:
        pass


def call(purpose: str, prompt: str, *, hospital_id: str | None = None, case_id: str | None = None,
         actor_id: str | None = None, images: list[Image] | None = None, schema: dict | None = None,
         system: str | None = None, run_mode: str | None = None, model: str | None = None) -> ModelResult:
    """Run one model call for a registered purpose (spec 14): versioned prompt, masking, cache, temperature 0,
    schema check with one repair retry, logging with cost. Raises GatewayError on refusal or failure; the
    caller then sends the item to a person, never a guess."""
    p = PURPOSES.get(purpose)
    prov = provider()
    row = dict(hospital_id=hospital_id, case_id=case_id, purpose=purpose, engine=p.engine if p else "?",
               provider=prov.name, model="-", status="refused", error=None, prompt_sha256=None, masked_items=0,
               input_tokens=None, output_tokens=None, latency_ms=0, actor_id=actor_id, prompt_id=purpose,
               prompt_version=None, region=getattr(prov, "region", None), cost_inr=None, schema_valid=None,
               checks_passed=None, cache_hit=False, repaired=False, run_mode=run_mode)
    if not p:
        row["error"] = "unknown purpose"
        _log(row)
        raise GatewayError("unknown_purpose", f"'{purpose}' is not a registered purpose")

    pr = load_prompt(purpose)
    sys_text = system if system is not None else pr.get("system")
    if model is not None and model not in allowed_models():
        row["error"] = "model not allowed"
        _log(row)
        raise GatewayError("model_not_allowed", f"'{model}' is not a configured model (MODEL_* or BAKEOFF_MODELS)")
    model = model or model_for(p.tier)
    sent, n_masked = mask(prompt) if p.mask else (prompt, 0)
    img_hashes = [hashlib.sha256(i.data).hexdigest() for i in images or []]
    key = hashlib.sha256(json.dumps([purpose, model, pr["version"], sys_text, sent, img_hashes, schema],
                                    sort_keys=True, default=str).encode()).hexdigest()
    row.update(model=model, masked_items=n_masked, prompt_sha256=key, prompt_version=pr["version"])
    res = ModelResult(purpose=purpose, model=model, provider=prov.name, masked_items=n_masked)
    use_cache = get_settings().ai_cache and prov.name != "fake"
    t0 = time.monotonic()
    try:
        if use_cache and p.tier != "embed" and (hit := _cache_get(key)) is not None:
            res.text, row["cache_hit"] = hit, True
        else:
            if _breaker["open_until"] > time.time():
                fb = fallback()
                if not fb:
                    raise GatewayError("circuit_open", f"{prov.name} failed {BREAKER_FAILS} times in a row; sent to a person")
                prov = fb
                row.update(provider=fb.name, region=getattr(fb, "region", None))
            try:
                if p.tier == "embed":
                    res.embedding, res.input_tokens = prov.embed(model, sent)
                else:
                    res.text, res.input_tokens, res.output_tokens = prov.generate(model, purpose, sent, images or [], schema, sys_text)
                _breaker["fails"] = 0
            except GatewayError as e:
                if e.code != "blocked":
                    _breaker["fails"] += 1
                    if _breaker["fails"] >= BREAKER_FAILS:
                        _breaker["open_until"] = time.time() + BREAKER_COOLDOWN_S
                raise
        if schema:
            try:
                res.data = _parse_json(res.text)
                errs = validate(res.data, schema)
            except GatewayError as e:
                errs = [str(e)]
            if errs and not row["cache_hit"]:
                # one repair retry with the validation errors (spec 14)
                fix = (f"{sent}\n\nYour previous answer was not valid JSON for the schema: {'; '.join(errs[:8])}. "
                       "Return the corrected JSON only.")
                txt, ti, to = prov.generate(model, purpose, fix, images or [], schema, sys_text)
                res.text = txt
                res.input_tokens = (res.input_tokens or 0) + (ti or 0)
                res.output_tokens = (res.output_tokens or 0) + (to or 0)
                row["repaired"] = True
                try:
                    res.data = _parse_json(txt)
                    errs = validate(res.data, schema)
                except GatewayError as e:
                    errs = [str(e)]
            row["schema_valid"] = not errs
            if errs:
                raise GatewayError("schema_invalid", "; ".join(errs[:5]))
        row["status"] = "ok"
        if use_cache and not row["cache_hit"] and p.tier != "embed" and res.text:
            _cache_put(key, hospital_id, purpose, model, pr["version"], res.text)
    except GatewayError as e:
        row.update(status="error", error=scrub_error(f"{e.code}: {e}"))
        raise
    except Exception as e:
        row.update(status="error", error=scrub_error(e))
        raise GatewayError("provider_error", str(e)) from e
    finally:
        res.latency_ms = row["latency_ms"] = int((time.monotonic() - t0) * 1000)
        row.update(input_tokens=res.input_tokens, output_tokens=res.output_tokens,
                   cost_inr=_price(model, res.input_tokens, res.output_tokens) if not row["cache_hit"] else 0)
        res.cost_inr = row["cost_inr"]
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
                                  coalesce(avg(latency_ms),0)::int as avg_ms,
                                  coalesce(sum(cost_inr),0) as cost_inr, count(*) filter (where cache_hit) as cache_hits,
                                  count(*) filter (where run_mode='replay') as replay_calls
                                  from model_calls where hospital_id=%s group by purpose, engine order by engine""",
                               (user.hospital_id,)).fetchall()
        by_day = c.execute("""select (created_at at time zone 'Asia/Kolkata')::date as day, count(*) as calls,
                              coalesce(sum(cost_inr),0) as cost_inr from model_calls where hospital_id=%s
                              and created_at > now() - interval '30 days' group by 1 order by 1""", (user.hospital_id,)).fetchall()
        latest = c.execute("""select id, case_id, purpose, engine, provider, model, status, error, masked_items,
                              input_tokens, output_tokens, latency_ms, created_at from model_calls
                              where hospital_id=%s order by id desc limit %s""",
                           (user.hospital_id, min(limit, 500))).fetchall()
    return {"by_purpose": by_purpose, "latest": latest, "by_day": by_day,
            "total_inr": sum(float(r["cost_inr"]) for r in by_purpose)}
