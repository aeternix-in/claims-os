"""Engine 1, Ingestion: AI reading on top of the regex reader.

`read_fields(result, data, mime, ...)` takes intake.read_document's result and returns the merged fields:
- the AI reader (gateway purpose `extract_fields`) reads the text, or page images when the document is a
  scan or photo, and returns each field with its page, the exact quote and a confidence;
- the regex reader's fields are kept as a second opinion;
- agreement raises confidence, disagreement caps it below the review threshold, and values that fail
  validation (bad date, non-numeric amount, malformed ICD-10) are capped too.
Anything below REVIEW_THRESHOLD goes to the verify queue; a person checks it against its page.
"""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
from dataclasses import dataclass, field
from datetime import datetime

from . import gateway as gw
from .intake import DOC_TYPES, ReadResult

READER_VERSION = "ai-2026.11.0"
REVIEW_THRESHOLD = 0.80
MAX_AI_PAGES = 12

# what the AI is asked to read (the regex fields plus a few the regex reader can't do well)
AI_FIELDS = {
    "patient_name": "Patient's full name as written",
    "age": "Age in years (number only)",
    "sex": "M, F or O",
    "uhid": "Hospital patient number (UHID / MRN / IP number)",
    "admission_date": "Date of admission, DD/MM/YYYY",
    "discharge_date": "Date of discharge, DD/MM/YYYY",
    "diagnosis": "Final or provisional diagnosis, as written",
    "icd10": "ICD-10 code if written on the page (do not invent one)",
    "procedure": "Procedure or surgery done or planned",
    "treating_doctor": "Treating doctor's name, with Dr",
    "policy_number": "Insurance policy number",
    "member_id": "Member / card / beneficiary ID",
    "room_category": "Room or ward category",
    "total_amount": "Bill grand total / net amount payable (number only, no commas)",
}

SCHEMA = {
    "type": "object",
    "properties": {
        "doc_type": {"type": "string", "enum": list(DOC_TYPES)},
        "fields": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "enum": list(AI_FIELDS)},
                "value": {"type": "string"},
                "page": {"type": "integer"},
                "quote": {"type": "string"},
                "confidence": {"type": "number"},
            },
            "required": ["name", "value", "page", "quote", "confidence"],
        }},
    },
    "required": ["doc_type", "fields"],
}

SYSTEM = ("You read Indian hospital insurance documents. Return only what is written on the pages. Never guess or "
          "infer a value that is not written; leave the field out instead. For every field give the page number "
          "(1-based), the exact words you read it from as `quote`, and your confidence from 0 to 1 that the value is "
          "read correctly. Lower your confidence for handwriting, blur, or cut-off text.")


@dataclass
class MergedField:
    name: str
    value: str
    page: int
    confidence: float
    quote: str | None = None
    start: int | None = None
    end: int | None = None
    snippet: str | None = None
    method: str = READER_VERSION
    sources: list[dict] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)

    @property
    def needs_review(self) -> bool:
        return bool(self.flags) or self.confidence < threshold(self.name)


# ---------------------------------------------------------------- normalise + validate
_DATE_FORMATS = ["%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%d/%m/%y", "%d-%m-%y", "%d %b %Y", "%d %B %Y", "%Y-%m-%d"]


def parse_date(v: str) -> datetime | None:
    v = v.strip()
    for f in _DATE_FORMATS:
        try:
            return datetime.strptime(v, f)
        except ValueError:
            pass
    return None


def normalise(name: str, v: str) -> str:
    v = (v or "").strip().strip(".,;:")
    if name in ("admission_date", "discharge_date"):
        d = parse_date(v)
        return d.strftime("%d/%m/%Y") if d else v
    if name == "total_amount":
        digits = re.sub(r"[^\d.]", "", v.replace(",", ""))
        return digits or v
    if name in ("icd10", "policy_number", "uhid", "member_id"):
        return re.sub(r"\s+", "", v).upper()
    if name == "sex":
        return {"male": "M", "female": "F"}.get(v.lower(), v.upper()[:1])
    if name in ("patient_name", "treating_doctor", "diagnosis", "procedure"):
        return re.sub(r"\s+", " ", v)
    return v


def problems(name: str, v: str) -> list[str]:
    if not v:
        return ["empty"]
    if name in ("admission_date", "discharge_date"):
        d = parse_date(v)
        if not d:
            return ["invalid_date"]
        if not (2000 <= d.year <= datetime.now().year + 1):
            return ["implausible_date"]
    if name == "total_amount":
        try:
            if float(v) <= 0:
                return ["invalid_amount"]
        except ValueError:
            return ["invalid_amount"]
    if name == "icd10" and not re.fullmatch(r"[A-TV-Z]\d{2}(\.\d{1,2})?", v):
        return ["invalid_icd10"]
    if name == "age":
        if not v.isdigit() or not 0 <= int(v) <= 120:
            return ["invalid_age"]
    if name == "sex" and v not in ("M", "F", "O"):
        return ["invalid_sex"]
    return []


def same(name: str, a: str, b: str) -> bool:
    a, b = normalise(name, a), normalise(name, b)
    if name in ("patient_name", "treating_doctor", "diagnosis", "procedure", "room_category"):
        strip = lambda s: re.sub(r"^(mr|mrs|ms|dr|master|baby)\.?\s+", "", s.lower()).replace(".", "").strip()
        return strip(a) == strip(b) or strip(a) in strip(b) or strip(b) in strip(a)
    if name == "total_amount":
        try:
            return abs(float(a) - float(b)) < 0.5
        except ValueError:
            return False
    return a == b


# ---------------------------------------------------------------- images for scans
def _redacted(img: gw.Image) -> gw.Image:
    """Aadhaar digits blacked out before a page image leaves the engine (spec 18)."""
    from .privacy import redact_aadhaar_image
    out, n = redact_aadhaar_image(img.data, img.mime)
    return gw.Image("image/png", out) if n > 0 else img


def page_images(data: bytes, mime: str, result: ReadResult) -> list[gw.Image]:
    """Images are sent only where text is thin (scans, photos); digital PDFs go as text."""
    if mime.startswith("image/"):
        return [_redacted(gw.Image(mime if mime != "image/jpg" else "image/jpeg", data))]
    if mime != "application/pdf" or result.method == "pdf-text":
        return []
    out: list[gw.Image] = []
    try:
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "in.pdf")
            open(src, "wb").write(data)
            subprocess.run(["pdftoppm", "-r", "150", "-l", str(MAX_AI_PAGES), "-png", src, os.path.join(td, "p")],
                           check=True, capture_output=True, timeout=120)
            for f in sorted(os.listdir(td)):
                if f.endswith(".png"):
                    out.append(_redacted(gw.Image("image/png", open(os.path.join(td, f), "rb").read())))
    except Exception:
        return []
    return out


def reread_prompt(result: ReadResult, names: list[str], with_images: bool) -> str:
    wanted = "\n".join(f"- {k}: {AI_FIELDS[k]}" for k in names)
    return (f"Read ONLY these fields again, carefully, character by character:\n{wanted}\n\n"
            + ai_prompt(result, with_images).split("\n\n", 2)[-1])


def ai_prompt(result: ReadResult, with_images: bool) -> str:
    wanted = "\n".join(f"- {k}: {d}" for k, d in AI_FIELDS.items())
    parts = [f"Read these fields from the document (leave out any that are not written):\n{wanted}",
             f"Document types allowed: {', '.join(DOC_TYPES)}."]
    if with_images:
        parts.append("The page images are attached in page order. Machine OCR text, which may contain errors:")
    for i, t in enumerate(result.pages[:MAX_AI_PAGES], start=1):
        parts.append(f"--- page {i} ---\n{t[:6000]}")
    return "\n\n".join(parts)


# ---------------------------------------------------------------- merge (spec section 7)
# Confidence is computed by code from the checks a value passed, never taken from the model:
#   1.0  read from a PDF text layer and passing its checks
#   0.95 two independent reads agree (text layer / OCR / model / tier-2 re-read) and checks pass
#   0.8  one read (model or OCR) that passes format checks and, for a model read, whose quote is on the page
#   0.5  any check failed (format, quote not on the page, readers disagree)
# Amounts and IDs must be read twice: they need 0.95 to skip review; everything else needs 0.8.
TWO_READ_FIELDS = {"total_amount", "policy_number", "member_id", "uhid", "icd10"}
QUOTE_MIN = 0.9


def threshold(name: str) -> float:
    return 0.95 if name in TWO_READ_FIELDS else REVIEW_THRESHOLD


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s./:-]", " ", (s or "").lower())).strip()


def quote_on_page(quote: str, page_text: str) -> float:
    """Fuzzy containment of the model's quote in the page text, 0..1 (spec: >= 0.9)."""
    from difflib import SequenceMatcher
    q, t = _norm(quote), _norm(page_text)
    if not q or not t:
        return 0.0
    if q in t:
        return 1.0
    n, best = len(q), 0.0
    step = max(1, n // 4)
    for start in range(0, max(1, len(t) - n + 1), step):
        r = SequenceMatcher(None, q, t[start:start + n + n // 5]).ratio()
        if r > best:
            best = r
            if best >= 0.99:
                break
    return best


def _regex_reader(method: str) -> str:
    return "text_layer" if method in ("pdf-text", "text") else "ocr"


def score(name: str, reads: list[dict], value: str, quote_ok: bool | None) -> tuple[float, list[str]]:
    """reads: [{reader, value}] for this field. Returns (confidence, flags) by the formula above."""
    flags = list(problems(name, value))
    agree = [r for r in reads if same(name, r["value"], value)]
    if len(agree) < len(reads):
        flags.append("readers_disagree")
    if quote_ok is False:
        flags.append("quote_not_on_page")
    if flags:
        return 0.5, flags
    readers = {r["reader"] for r in agree}
    if len(agree) >= 2:
        return (1.0 if "text_layer" in readers else 0.95), []
    if readers == {"text_layer"}:
        return 1.0, []
    return 0.8, []


def merge(result: ReadResult, ai_fields: list[dict], reread: dict[str, dict] | None = None) -> list[MergedField]:
    rx = {f.name: f for f in result.fields}
    ai: dict[str, dict] = {}
    for f in ai_fields:                                  # one AI reading per field (model's own score only breaks ties)
        n = f.get("name")
        if n in AI_FIELDS and str(f.get("value", "")).strip() and (n not in ai or f.get("confidence", 0) > ai[n].get("confidence", 0)):
            ai[n] = f
    reread = reread or {}
    rx_reader = _regex_reader(result.method)

    out: list[MergedField] = []
    for name in list(dict.fromkeys([*rx, *ai, *reread])):
        r, a, t2 = rx.get(name), ai.get(name), reread.get(name)
        reads, sources = [], []
        if r:
            reads.append({"reader": rx_reader, "value": r.value})
            sources.append({"reader": rx_reader, "method": r.method, "value": r.value})
        quote_ok = None
        page = r.page if r else 1
        if a:
            page = max(1, min(int(a.get("page") or page), max(1, len(result.pages))))
            qr = quote_on_page(str(a.get("quote", "")), result.pages[page - 1] if result.pages else "")
            quote_ok = qr >= QUOTE_MIN
            reads.append({"reader": "llm_t1", "value": str(a["value"])})
            sources.append({"reader": "llm_t1", "method": READER_VERSION, "value": str(a["value"]),
                            "model_confidence": a.get("confidence"), "quote_match": round(qr, 3)})
        if t2:
            reads.append({"reader": "llm_t2", "value": str(t2["value"])})
            sources.append({"reader": "llm_t2", "method": READER_VERSION + "+reread", "value": str(t2["value"]),
                            "model_confidence": t2.get("confidence")})
        # which value: a text layer wins; then the tier-2 re-read; then the tier-1 model; then OCR regex
        if r and rx_reader == "text_layer":
            value = normalise(name, r.value)
        elif t2:
            value = normalise(name, str(t2["value"]))
        elif a:
            value = normalise(name, str(a["value"]))
        else:
            value = normalise(name, r.value)
        if t2 and a and same(name, a["value"], t2["value"]):
            quote_ok = True          # a tier-2 re-read agreeing with tier 1 is the second, independent read (spec 7.5)
        conf, flags = score(name, reads, value, quote_ok)
        agreeing = sorted({x["reader"] for x in reads if same(name, x["value"], value)})
        out.append(MergedField(
            name=name, value=value, page=page, confidence=conf,
            quote=(a or {}).get("quote") or (r.snippet if r else None),
            start=r.start if r and same(name, r.value, value) else None,
            end=r.end if r and same(name, r.value, value) else None,
            snippet=r.snippet if r else (a or {}).get("quote"),
            method="+".join(agreeing) or rx_reader, sources=sources, flags=flags))
    return out


REREAD_SCHEMA = {"type": "object", "properties": {"fields": SCHEMA["properties"]["fields"]}, "required": ["fields"]}


def read_fields(result: ReadResult, data: bytes, mime: str, *, hospital_id: str | None = None,
                case_id: str | None = None, actor_id: str | None = None) -> tuple[list[MergedField], str, str | None]:
    """Returns (fields, ai_status, ai_doc_type). Never raises: if the AI reader fails, the regex fields
    are returned with their own confidence and ai_status says why."""
    images = page_images(data, mime, result)
    if not images and not any(p.strip() for p in result.pages):
        return merge(result, []), "skipped: nothing to read", None
    try:
        res = gw.call("extract_fields", ai_prompt(result, bool(images)), images=images, schema=SCHEMA,
                      hospital_id=hospital_id, case_id=case_id, actor_id=actor_id)
        data_ = res.data or {}
        fields = data_.get("fields") or []
        dt = data_.get("doc_type") if data_.get("doc_type") in DOC_TYPES else None
        merged = merge(result, fields)
        # Escalate (spec 7.6): fields below their threshold are re-read once by tier 2 at high resolution
        weak = [m.name for m in merged if m.needs_review and m.name in AI_FIELDS]
        if weak:
            try:
                rr = gw.call("extract_reread", reread_prompt(result, weak, bool(images)), images=images,
                             schema=REREAD_SCHEMA, hospital_id=hospital_id, case_id=case_id, actor_id=actor_id)
                again = {f["name"]: f for f in (rr.data or {}).get("fields") or []
                         if f.get("name") in weak and str(f.get("value", "")).strip()}
                if again:
                    merged = merge(result, fields, again)
            except gw.GatewayError:
                pass                       # the fields stay in review; a person decides
        return merged, "ok" if fields or dt else "ok: nothing found", dt
    except gw.GatewayError as e:
        return merge(result, []), f"error: {e.code}", None
