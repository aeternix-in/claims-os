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
        return self.confidence < REVIEW_THRESHOLD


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
def page_images(data: bytes, mime: str, result: ReadResult) -> list[gw.Image]:
    """Images are sent only where text is thin (scans, photos); digital PDFs go as text."""
    if mime.startswith("image/"):
        return [gw.Image(mime if mime != "image/jpg" else "image/jpeg", data)]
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
                    out.append(gw.Image("image/png", open(os.path.join(td, f), "rb").read()))
    except Exception:
        return []
    return out


def ai_prompt(result: ReadResult, with_images: bool) -> str:
    wanted = "\n".join(f"- {k}: {d}" for k, d in AI_FIELDS.items())
    parts = [f"Read these fields from the document (leave out any that are not written):\n{wanted}",
             f"Document types allowed: {', '.join(DOC_TYPES)}."]
    if with_images:
        parts.append("The page images are attached in page order. Machine OCR text, which may contain errors:")
    for i, t in enumerate(result.pages[:MAX_AI_PAGES], start=1):
        parts.append(f"--- page {i} ---\n{t[:6000]}")
    return "\n\n".join(parts)


# ---------------------------------------------------------------- merge
def regex_confidence(method: str) -> float:
    return 0.9 if method in ("pdf-text", "text") else 0.72   # OCR'd text makes the pattern match less reliable


def merge(result: ReadResult, ai_fields: list[dict]) -> list[MergedField]:
    rx = {f.name: f for f in result.fields}
    ai: dict[str, dict] = {}
    for f in ai_fields:                                  # keep the AI's most confident reading per field
        n = f.get("name")
        if n in AI_FIELDS and str(f.get("value", "")).strip() and (n not in ai or f.get("confidence", 0) > ai[n].get("confidence", 0)):
            ai[n] = f

    out: list[MergedField] = []
    for name in list(dict.fromkeys([*rx, *ai])):
        r, a = rx.get(name), ai.get(name)
        sources, flags = [], []
        if r:
            sources.append({"method": r.method, "value": r.value, "confidence": regex_confidence(result.method)})
        if a:
            ac = max(0.0, min(1.0, float(a.get("confidence") or 0)))
            sources.append({"method": READER_VERSION, "value": str(a["value"]), "confidence": ac})

        if a and r:
            if same(name, a["value"], r.value):
                conf = min(0.99, max(ac, regex_confidence(result.method)) + 0.05)
                value, method = normalise(name, str(a["value"])), f"{READER_VERSION}+{r.method}"
            else:
                flags.append("readers_disagree")
                conf = min(ac, 0.6)
                value, method = normalise(name, str(a["value"])), READER_VERSION
        elif a:
            conf, value, method = ac, normalise(name, str(a["value"])), READER_VERSION
        else:
            conf, value, method = regex_confidence(result.method), normalise(name, r.value), r.method

        bad = problems(name, value)
        if bad:
            flags += bad
            conf = min(conf, 0.5)
        page = int((a or {}).get("page") or (r.page if r else 1))
        page = max(1, min(page, max(1, len(result.pages))))
        out.append(MergedField(
            name=name, value=value, page=page, confidence=round(conf, 3),
            quote=(a or {}).get("quote") or (r.snippet if r else None),
            start=r.start if r and (not a or same(name, a["value"], r.value)) else None,
            end=r.end if r and (not a or same(name, a["value"], r.value)) else None,
            snippet=r.snippet if r else (a or {}).get("quote"),
            method=method, sources=sources, flags=flags))
    return out


def read_fields(result: ReadResult, data: bytes, mime: str, *, hospital_id: str | None = None,
                case_id: str | None = None, actor_id: str | None = None) -> tuple[list[MergedField], str, str | None]:
    """Returns (fields, ai_status, ai_doc_type). Never raises: if the AI reader fails, the regex fields
    are returned with their own confidence and ai_status says why."""
    images = page_images(data, mime, result)
    if not images and not any(p.strip() for p in result.pages):
        return merge(result, []), "skipped: nothing to read", None
    try:
        res = gw.call("extract_fields", ai_prompt(result, bool(images)), images=images, schema=SCHEMA,
                      system=SYSTEM, hospital_id=hospital_id, case_id=case_id, actor_id=actor_id)
        data_ = res.data or {}
        fields = data_.get("fields") or []
        dt = data_.get("doc_type") if data_.get("doc_type") in DOC_TYPES else None
        return merge(result, fields), "ok" if fields or dt else "ok: nothing found", dt
    except gw.GatewayError as e:
        return merge(result, []), f"error: {e.code}", None
