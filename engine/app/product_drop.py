"""Drop a claim: the desk drops a claim's papers (discharge summary, itemised bill, policy) and the engine
fills in the claim from what they say, instead of a typed form.

Two calls:
  POST /product/drop/read   the PDFs -> what each paper says, the payer it matches, and every conflict between papers
  POST /product/drop/start  the values the desk confirmed -> a new claim, at pre-auth or (demo) at discharge

Reading here is the plain text layer of each PDF (papers printed from hospital software have one). Nothing is
stored by /read: the papers are uploaded to the claim after /start, through the normal upload, so Ingestion,
the Claim Record and the Scrubber treat them exactly as any other upload.
"""
from __future__ import annotations

import re
from datetime import datetime
from decimal import Decimal

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel

from . import intake, versions
from . import state_machine as sm
from .auth import User, current_user
from .cases import NewAdmission, apply, create_admission
from .config import get_settings
from .db import tx

router = APIRouter(prefix="/product/drop", tags=["product"])
MAX_FILES, MAX_BYTES = 12, 20 * 1024 * 1024

AMT = r"(?:rs\.?|inr|₹)?\s*([\d,]+(?:\.\d{1,2})?)"
DATE = intake.DATE
# What the drop reads beyond Ingestion's own fields: who, which policy, which insurer, how much.
EXTRA: dict[str, str] = {
    "patient_name": r"(?:patient(?:'s)?\s*name|member\s*name|insured\s*(?:person|name)|name\s+of\s+(?:the\s+)?patient)\s*[:\-]\s*(?:mr\.?|mrs\.?|ms\.?|master|baby)?\s*([A-Za-z][A-Za-z .']{1,60}?)\s*(?:$|\n|\s{2,}|age|sex|uhid)",
    "age": r"\bage\s*[:\-/]?\s*(\d{1,3})\s*(?:y|yrs|years)?\b",
    "sex": r"\b(?:sex|gender)\s*[:\-/]?\s*(male|female|m|f|other)\b",
    "dob": r"(?:date\s+of\s+birth|dob)\s*[:\-]?\s*" + DATE,
    "member_id": r"member\s*id\s*[:\-]?\s*([A-Z0-9\/-]{4,30})",
    "sum_insured": r"sum\s+insured\s*[:\-]?\s*" + AMT,
    "policy_valid_to": r"(?:valid\s+(?:till|to|upto|until)|expiry(?:\s+date)?)\s*[:\-]?\s*" + DATE,
    "room_rent_pct": r"room\s*rent\s*[:\-]?\s*(\d+(?:\.\d+)?)\s*%\s*of\s*(?:the\s*)?sum\s*insured",
    "room_category": r"\b(general\s+ward|twin\s+sharing|semi[- ]private|private\s+room|single\s+room|deluxe|icu)\b",
}
ROOMS = {"general": "general", "twin": "twin", "semi": "twin", "private": "single", "single": "single", "deluxe": "deluxe", "icu": "icu"}
# Values that must agree across papers; a disagreement is a red conflict the desk sees before anything is made.
MUST_AGREE = ("patient_name", "policy_number", "admission_date", "uhid")
LABEL = {"patient_name": "Patient name", "policy_number": "Policy number", "admission_date": "Date of admission",
         "discharge_date": "Date of discharge", "diagnosis": "Diagnosis", "icd10": "ICD-10", "treating_doctor": "Treating doctor",
         "total_amount": "Bill total", "room_rent_pct": "Room rent limit (% of sum insured)", "uhid": "UHID", "member_id": "Member id", "sum_insured": "Sum insured",
         "age": "Age", "sex": "Sex", "dob": "Date of birth", "policy_valid_to": "Policy valid to", "room_category": "Room"}


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _amount(v: str) -> float | None:
    try:
        return float(v.replace(",", ""))
    except ValueError:
        return None


def _date(v: str) -> str | None:
    for fmt in ("%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%d/%m/%y", "%d %B %Y", "%d %b %Y"):
        try:
            return datetime.strptime(v.strip(), fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _same(name: str, a: str, b: str) -> bool:
    if name == "patient_name":
        ta, tb = set(_norm_words(a)), set(_norm_words(b))
        return bool(ta) and (ta <= tb or tb <= ta)
    if name in ("admission_date", "discharge_date", "dob", "policy_valid_to"):
        return (_date(a) or a) == (_date(b) or b)
    return _norm(a) == _norm(b)


def _norm_words(s: str) -> list[str]:
    return [w for w in re.split(r"[^a-z]+", s.lower()) if len(w) > 1 and w not in ("mr", "mrs", "ms", "dr", "master", "baby")]


BILL_CATS = [("nonpayable", r"toiletr|admission kit|registration|food|diet charge|attendant|telephone|laundry|cosmetic|baby food|gloves? box|mask box"),
             ("icu", r"\bicu\b|iccu|critical care"), ("room", r"room|bed charge|ward"), ("ot", r"\bot\b|operation theat|theatre"),
             ("surgeon", r"surgeon|surgery fee"), ("anaesthesia", r"an(a)?esthe"), ("consult", r"consult|visit|doctor"),
             ("investigations", r"lab|investigat|radiolog|usg|x-?ray|ct |mri|pathology|scan"), ("pharmacy", r"pharma|medicine|drug"),
             ("consumables", r"consumable|disposable|surgical item"), ("implants", r"implant|stent|mesh|lens|prosthe"),
             ("procedure", r"procedure|package")]
SKIP_LINE = r"total|bill\s*no|patient|date|uhid|ip\s*no|amount\s*(payable|paid|due)|discount|advance|balance|gst|tax"


def bill_lines(text: str) -> list[dict]:
    """Itemised lines ('Room charges   13,000' or 'Toiletries kit 1 x 300 300') from a bill's text layer."""
    out = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or re.search(SKIP_LINE, line, re.I):
            continue
        m = re.match(r"^(?:\d+[.)]\s*)?([A-Za-z][A-Za-z0-9 .,&/()'-]{2,80}?)\s+(?:(\d+(?:\.\d+)?)\s*[x×@]\s*([\d,]+(?:\.\d+)?)\s+)?(?:rs\.?\s*|₹\s*)?([\d,]+(?:\.\d{1,2})?)$", line, re.I)
        if not m:
            continue
        desc = m.group(1).strip(" .-")
        amount = _amount(m.group(4))
        if not amount or amount < 1:
            continue
        qty = float(m.group(2)) if m.group(2) else 1.0
        rate = _amount(m.group(3)) if m.group(3) else amount
        cat = next((k for k, pat in BILL_CATS if re.search(pat, desc, re.I)), "misc")
        out.append({"category": cat, "description": desc, "qty": qty, "rate": rate, "to_payer": True})
    return out


IMAGE_TYPES = {b"\x89PNG": "image/png", b"\xff\xd8\xff": "image/jpeg", b"II*\x00": "image/tiff", b"MM\x00*": "image/tiff"}


def sniff(data: bytes) -> str | None:
    if data.startswith(b"%PDF"):
        return "application/pdf"
    return next((m for sig, m in IMAGE_TYPES.items() if data.startswith(sig)), None)


def read_paper(data: bytes, filename: str, mime: str = "application/pdf", hospital_id: str | None = None,
               use_ai: bool = False) -> dict:
    """Reads one paper. Text PDFs by their text; scans and photos by OCR; and, when an AI model is set up,
    the AI reader as well (its values win where the text reader found nothing)."""
    res = intake.read_document(data, mime, ocr=True)
    text = "\n".join(res.pages)
    dtype, _ = intake.classify(text)
    found: dict[str, dict] = {}
    for f in intake.extract_fields(res.pages):
        found[f.name] = {"value": f.value, "page": f.page, "by": "text"}
    for name, pat in EXTRA.items():
        if name in found:
            continue
        for pno, page in enumerate(res.pages, start=1):
            m = re.search(pat, page, re.IGNORECASE | re.MULTILINE)
            if m:
                found[name] = {"value": next(g for g in m.groups() if g).strip().strip(".,;:"), "page": pno, "by": "text"}
                break
    ai_status = None
    scanned = res.method != "pdf-text" or len(text.strip()) < 40
    if use_ai and (scanned or len(found) < 3):
        from . import reader
        merged, ai_status, ai_type = reader.read_fields(res, data, mime, hospital_id=hospital_id)
        for m in merged:
            if m.value and (scanned or m.name not in found):
                found[m.name] = {"value": str(m.value), "page": m.page or 1, "by": "ai"}
        if dtype == "other" and ai_type:
            dtype = ai_type
    return {"filename": filename, "doc_type": dtype, "doc_label": intake.DOC_TYPES.get(dtype, dtype),
            "pages": len(res.pages), "has_text": bool(text.strip()), "fields": found, "text": text,
            "read_by": ("AI" if ai_status and ai_status.startswith("ok") else "OCR" if scanned else "text"),
            "ai_status": ai_status, "sha256": intake.sha256(data), "bill_lines": bill_lines(text) if dtype == "bill" else []}


def match_payer(payers: list[dict], texts: list[str]) -> dict | None:
    """The hospital's payer whose name (or its TPA's) appears in the papers; the insurer counts over the TPA."""
    blob = _norm(" ".join(texts))
    best = None
    for p in payers:
        score = 0
        if _norm(p["name"]) and _norm(p["name"]) in blob:
            score += 2
        else:   # 'Star Health' in the papers for 'Star Health & Allied' in the list
            words = _norm_words(p["name"])
            if words and sum(1 for w in words if w in blob) >= max(1, len(words) - 1):
                score += 1
        if p.get("via_tpa") and _norm(p["via_tpa"]) in blob:
            score += 1
        if score and (not best or score > best["score"]):
            best = {"id": str(p["id"]), "name": p["name"], "via_tpa": p.get("via_tpa"), "score": score}
    return best


@router.post("/read")
async def read(files: list[UploadFile] = File(...), user: User = Depends(current_user)):
    if user.role not in (sm.DESK, sm.ADMIN):
        raise HTTPException(403, "Only the insurance desk starts a claim")
    if not files or len(files) > MAX_FILES:
        raise HTTPException(422, f"Drop between 1 and {MAX_FILES} PDFs")
    papers = []
    for f in files:
        data = await f.read()
        if len(data) > MAX_BYTES:
            raise HTTPException(413, f"{f.filename} is over 20 MB")
        mime = sniff(data)
        if not mime:
            raise HTTPException(415, f"{f.filename} is not a PDF or a photo (PNG, JPEG, TIFF)")
        papers.append(read_paper(data, f.filename or "paper", mime, user.hospital_id, use_ai=_ai_on()))
    with tx() as c:
        payers = c.execute("select id, name, via_tpa from payers where hospital_id=%s",
                           (user.hospital_id,)).fetchall()
        dups = {r["sha256"]: r for r in c.execute(
            """select d.sha256, d.case_id, cs.case_number, pt.full_name from documents d join cases cs on cs.id=d.case_id
               join patients pt on pt.id=cs.patient_id where d.hospital_id=%s and d.sha256 = any(%s)""",
            (user.hospital_id, [p["sha256"] for p in papers])).fetchall()}

    # one value per field: the first paper that has it, with every other paper's reading kept for conflicts
    fields: dict[str, dict] = {}
    conflicts = []
    for p in papers:
        for name, v in p["fields"].items():
            src = {"value": v["value"], "file": p["filename"], "doc": p["doc_label"], "page": v["page"]}
            if name not in fields:
                fields[name] = {**src, "label": LABEL.get(name, name), "others": []}
            elif not _same(name, fields[name]["value"], v["value"]):
                fields[name]["others"].append(src)
    for name in MUST_AGREE + ("diagnosis", "treating_doctor", "member_id"):
        f = fields.get(name)
        if f and f["others"]:
            conflicts.append({"field": name, "label": f["label"], "severity": "red" if name in MUST_AGREE else "amber",
                              "readings": [{k: f[k] for k in ("value", "file", "doc", "page")}] + f["others"]})
    duplicates = [{"file": p["filename"], "case_id": str(dups[p["sha256"]]["case_id"]), "case_number": dups[p["sha256"]]["case_number"],
                   "patient": dups[p["sha256"]]["full_name"]} for p in papers if p["sha256"] in dups]
    for p in papers:
        if not p["fields"]:
            why = ("the AI reader failed: " + p["ai_status"]) if p["ai_status"] and p["ai_status"].startswith("error") else \
                  "nothing readable found (a blurred or unclear scan?)" if p["read_by"] != "text" else "no claim details found in it"
            conflicts.append({"field": "file", "label": p["filename"], "severity": "amber",
                              "readings": [{"value": why, "file": p["filename"], "doc": p["doc_label"], "page": 1}]})

    def val(n):
        return fields[n]["value"] if n in fields else None
    room = val("room_category")
    room = next((v for k, v in ROOMS.items() if room and k in room.lower()), None)
    sex = (val("sex") or "")[:1].upper() or None
    dob = _date(val("dob")) if val("dob") else None
    if not dob and val("age") and val("age").isdigit():
        dob = f"{datetime.now().year - int(val('age'))}-01-01"   # age only: 1 January of the birth year, shown as such
    payer = match_payer(payers, [p["text"] for p in papers])
    missing = [LABEL.get(n, n) for n in ("patient_name", "policy_number") if not val(n)] + ([] if payer else ["Payer"])
    prefill = {
        "patient_name": (val("patient_name") or "").title() or None, "sex": sex if sex in ("M", "F", "O") else None, "dob": dob,
        "dob_from_age": bool(dob and not val("dob")), "uhid": val("uhid"), "payer_id": payer["id"] if payer else None,
        "policy_number": val("policy_number"), "member_id": val("member_id"),
        "sum_insured": _amount(val("sum_insured")) if val("sum_insured") else None,
        "room_category": room, "treating_doctor": val("treating_doctor"), "provisional_dx": val("diagnosis"),
        "icd10": (val("icd10") or "").upper() or None, "admitted_on": _date(val("admission_date")) if val("admission_date") else None,
        "discharged_on": _date(val("discharge_date")) if val("discharge_date") else None,
        "bill_total": _amount(val("total_amount")) if val("total_amount") else None,
        "room_rule": {"kind": "pctSI", "roomPct": float(val("room_rent_pct")), "icuPct": 2 * float(val("room_rent_pct"))}
                     if val("room_rent_pct") else None,
    }
    has = {p["doc_type"] for p in papers}
    stage = "discharge" if ("discharge_summary" in has or "bill" in has) else "preauth"
    prefill["bill_lines"] = [ln for p in papers for ln in p["bill_lines"]]
    return {"papers": [{k: p[k] for k in ("filename", "doc_type", "doc_label", "pages", "has_text", "read_by", "ai_status")} | {"fields": len(p["fields"])} for p in papers],
            "fields": fields, "prefill": prefill, "payer": payer, "conflicts": conflicts, "missing": missing, "duplicates": duplicates,
            "suggested_stage": stage, "demo": bool(get_settings_demo())}


def _ai_on() -> bool:
    return (get_settings().model_provider or "fake") != "fake"


def get_settings_demo() -> bool:
    import os
    return os.environ.get("AETERNIX_DEMO_MODE", "").lower() in ("1", "true", "yes") or get_settings().app_env != "production"


class StartIn(BaseModel):
    patient_name: str
    payer_id: str
    policy_number: str
    sex: str | None = None
    dob: str | None = None
    uhid: str | None = None
    member_id: str | None = None
    sum_insured: Decimal | None = None
    room_category: str | None = None
    treating_doctor: str | None = None
    provisional_dx: str | None = None
    icd10: str | None = None
    bill_total: Decimal | None = None
    approved_preauth: Decimal | None = None
    bill_lines: list[dict] = []
    room_rule: dict | None = None
    admitted_on: str | None = None
    discharged_on: str | None = None
    stage: str = "preauth"            # preauth | discharge (demo: a claim whose patient is already going home)
    conflicts_seen: list[str] = []    # the conflicts the desk saw and chose to go on with (kept on the claim)


@router.post("/start", status_code=201)
def start(body: StartIn, user: User = Depends(current_user)):
    if body.stage not in ("preauth", "discharge"):
        raise HTTPException(422, "stage is preauth or discharge")
    if body.stage == "discharge" and not get_settings_demo():
        raise HTTPException(403, "Starting a claim at discharge is for demos only")
    case = create_admission(NewAdmission(
        patient_name=body.patient_name, sex=body.sex, dob=body.dob, uhid=body.uhid, payer_id=body.payer_id,
        policy_number=body.policy_number, sum_insured=body.sum_insured, room_category=body.room_category,
        member_id=body.member_id, treating_doctor=body.treating_doctor, provisional_dx=body.provisional_dx,
        icd10=body.icd10, room_rule=body.room_rule or {"kind": "none"}), user)
    cid = str(case["id"])
    with tx() as c:
        if body.admitted_on or body.discharged_on:   # the dates on the papers, not the moment the claim was typed in
            c.execute("""update cases set admitted_at=coalesce(%s::date + time '09:00', admitted_at),
                         discharged_at=coalesce(%s::date + time '12:00', discharged_at) where id=%s""",
                      (body.admitted_on, body.discharged_on, cid))
        note = "Started from dropped papers" + (f"; went on despite: {', '.join(body.conflicts_seen)}" if body.conflicts_seen else "")
        c.execute("""insert into case_events (hospital_id, case_id, event, from_stage, to_stage, actor_id, actor_role, note)
                     values (%s,%s,'dropped_papers','admitted','admitted',%s,%s,%s)""", (user.hospital_id, cid, user.id, user.role, note))
    apply(cid, "start_preauth", {}, user)
    if body.stage == "discharge":
        # Demo only: the patient is already going home, so the claim skips the pre-auth round trip with the payer.
        # Recorded as its own event and version; nothing is filed and no clock is started for the skipped steps.
        with tx() as c:
            c.execute("""update cases set stage='discharge', approved_amount=coalesce(%s, approved_amount),
                         billed_amount=coalesce(%s, billed_amount), estimate=coalesce(estimate, %s), updated_at=now()
                         where id=%s and hospital_id=%s""",
                      (body.approved_preauth, body.bill_total, body.bill_total, cid, user.hospital_id))
            c.execute("""insert into case_events (hospital_id, case_id, event, from_stage, to_stage, actor_id, actor_role, note)
                         values (%s,%s,'demo_to_discharge','preauth','discharge',%s,%s,%s)""",
                      (user.hospital_id, cid, user.id, user.role, "Demo: started at discharge from the dropped papers"))
            versions.record(c, hospital_id=user.hospital_id, case_id=cid, reason="demo_to_discharge", actor_id=user.id, actor_role=user.role)
    elif body.bill_total:
        with tx() as c:
            c.execute("update cases set estimate=coalesce(estimate, %s) where id=%s and hospital_id=%s", (body.bill_total, cid, user.hospital_id))
    if body.bill_lines:
        from .billing import BillIn, put_bill
        put_bill(cid, BillIn(lines=body.bill_lines, note="Read from the dropped bill"), user)
    return {"id": cid, "case_number": case["case_number"], "stage": body.stage}


AGREE_FIELDS = ("patient_name", "admission_date", "discharge_date", "diagnosis", "policy_number", "icd10", "treating_doctor")


@router.post("/{case_id}/confirm-agreed")
def confirm_agreed(case_id: str, user: User = Depends(current_user)):
    """After a drop: the desk has seen these values on the drop screen. Values that every paper of the claim
    agrees on (and that match the claim) count as confirmed by that person. Any disagreement stays unconfirmed,
    so the Scrubber keeps it red."""
    if user.role not in (sm.DESK, sm.ADMIN):
        raise HTTPException(403, "Only the insurance desk confirms values")
    with tx() as c:
        case = c.execute("""select cs.*, pt.full_name, po.policy_number from cases cs join patients pt on pt.id=cs.patient_id
                            left join policies po on po.id=cs.policy_id where cs.id=%s and cs.hospital_id=%s""", (case_id, user.hospital_id)).fetchone()
        if not case:
            raise HTTPException(404, "Case not found")
        claim = {"patient_name": case["full_name"], "policy_number": case["policy_number"], "icd10": case["icd10"]}
        rows = c.execute("""select id, name, value from extracted_fields where case_id=%s and hospital_id=%s and not confirmed
                            and name = any(%s)""", (case_id, user.hospital_id, list(AGREE_FIELDS))).fetchall()
        all_vals = c.execute("select name, value from extracted_fields where case_id=%s and name = any(%s)", (case_id, list(AGREE_FIELDS))).fetchall()
        done, held = 0, []
        for f in rows:
            others = [v["value"] for v in all_vals if v["name"] == f["name"]]
            ok = all(_same(f["name"], f["value"], o) for o in others) and (
                f["name"] not in claim or not claim[f["name"]] or _same(f["name"], f["value"], claim[f["name"]]))
            if ok:
                c.execute("update extracted_fields set confirmed=true, confirmed_by=%s, confirmed_at=now() where id=%s", (user.id, f["id"]))
                done += 1
            else:
                held.append(f["name"])
        c.execute("""insert into case_events (hospital_id, case_id, event, from_stage, to_stage, actor_id, actor_role, note)
                     values (%s,%s,'fields_confirmed_on_drop',%s,%s,%s,%s,%s)""",
                  (user.hospital_id, case_id, case["stage"], case["stage"], user.id, user.role,
                   f"{done} values confirmed on the drop screen" + (f"; left for a person: {', '.join(sorted(set(held)))}" if held else "")))
    return {"confirmed": done, "left": sorted(set(held))}
