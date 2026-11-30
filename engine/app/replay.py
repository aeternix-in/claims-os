"""Replay (29 Nov architecture, sections 4 and 13): a hospital's past claims, run through the engines as if live,
to measure what the Scrubber would have caught before anyone trusts it with a live claim.

Pipeline, one job per step, each emitting the event that queues the next:
  import.created        -> replay.unpack          list the bundle, hash every file, mark exact duplicates
  import.unpacked       -> replay.parse_register  map the register's columns (saved profile, or a guess; else ask)
  import.register_parsed-> replay.ingest          read every document (rules reader), bank statement into credits
  import.ingested       -> replay.link            cases from the register; each document linked by the key order
  import.linked         -> replay.outcomes        letters, register and bank into one outcome per claim
  import.outcomes_built -> replay.report          the import report
  replay_run.created    -> replay.run_claims      predictions at each checkpoint, through the time cursor only

Rules that keep the score honest:
- The engines see the past only through checks.run(as_of=cursor). Documents carry effective_at (printed date, else
  file date); nothing dated after the cursor is visible. Every prediction stores what it could see.
- Predictions are append-only. A run is frozen (commit, rulebook, prompt versions) before the holdout is scored;
  a frozen run cannot be re-run, only a new run made.
- Split by admission date, 70% earliest for development, 30% latest held out.
- labels (people's corrections) are read only by the scorer, never by an engine.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import os
import re
import subprocess
import zipfile
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import Response
from psycopg.types.json import Jsonb
from pydantic import BaseModel

from . import checks, intake, jobs, storage, tracking
from .auth import User, current_user
from .db import tx

router = APIRouter(tags=["replay"])
INGEST_BATCH = 20          # files per job: each batch commits, so progress is visible and a failure redoes one batch
RUN_BATCH = 5              # claims per job in a Replay run
IST = timezone(timedelta(hours=5, minutes=30))

# ---------------------------------------------------------------- register mapping
CANON = {  # canonical field -> header spellings seen in TPA/insurer MIS exports
    "claim_no": ["claim ref", "claim no", "claim number", "claim id", "ccn", "claim ref no"],
    "preauth_no": ["pre-auth no", "preauth no", "pre auth no", "al no", "authorization no", "pre-auth number"],
    "ip_no": ["ip number", "ip no", "ipd no", "admission no"],
    "uhid": ["uhid", "mrn", "patient id"],
    "patient_name": ["patient", "patient name", "name of patient", "member name", "insured name"],
    "policy_no": ["policy number", "policy no"],
    "insurer": ["insurer", "insurance company", "payer"],
    "tpa": ["tpa", "tpa name"],
    "doa": ["date of admission", "doa", "admission date"],
    "dod": ["date of discharge", "dod", "discharge date"],
    "claimed": ["claimed amt", "claimed amount", "bill amount", "claim amount"],
    "approved": ["approved amt", "approved amount", "sanctioned amount"],
    "settled": ["settled amt", "settled amount", "paid amount", "settlement amount"],
    "deducted": ["deduction amt", "deduction amount", "disallowed amount"],
    "tds": ["tds", "tds amount"],
    "utr": ["utr no", "utr", "utr number", "neft ref", "transaction ref"],
    "settled_on": ["settlement date", "paid date", "payment date"],
    "status": ["status", "claim status"],
    "remarks": ["remarks", "comments"],
}
REQUIRED = ["patient_name", "doa"]          # with one of claim_no / preauth_no / ip_no


def _hnorm(h: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9/ -]", " ", h.lower())).strip()


def signature(header: list[str]) -> str:
    return hashlib.sha256("|".join(_hnorm(h) for h in header).encode()).hexdigest()[:24]


def guess_mapping(header: list[str]) -> dict:
    norm = {_hnorm(h): h for h in header}
    out = {}
    for k, names in CANON.items():
        for n in names:
            if n in norm:
                out[k] = norm[n]
                break
    return out


def mapping_ok(m: dict) -> bool:
    return all(k in m for k in REQUIRED) and any(k in m for k in ("claim_no", "preauth_no", "ip_no"))


# ---------------------------------------------------------------- name matching (Jaro-Winkler, no dependency)
def jaro_winkler(a: str, b: str) -> float:
    a, b = a.lower().strip(), b.lower().strip()
    if a == b:
        return 1.0
    if not a or not b:
        return 0.0
    r = max(len(a), len(b)) // 2 - 1
    am, bm = [False] * len(a), [False] * len(b)
    m = 0
    for i, ch in enumerate(a):
        for j in range(max(0, i - r), min(len(b), i + r + 1)):
            if not bm[j] and b[j] == ch:
                am[i] = bm[j] = True
                m += 1
                break
    if not m:
        return 0.0
    t, k = 0, 0
    for i in range(len(a)):
        if am[i]:
            while not bm[k]:
                k += 1
            t += a[i] != b[k]
            k += 1
    j = (m / len(a) + m / len(b) + (m - t / 2) / m) / 3
    p = 0
    for x, y in zip(a[:4], b[:4]):
        if x != y:
            break
        p += 1
    return j + p * 0.1 * (1 - j)


def _pname(s: str | None) -> str:
    return re.sub(r"^(mr|mrs|ms|master|baby|smt|shri)\.?\s+", "", re.sub(r"\s+", " ", (s or "").strip()), flags=re.I).lower()


# ---------------------------------------------------------------- document identifiers
ID_RX = {
    "claim_no": r"claim (?:no|number)\.?\s*[:\-]\s*([A-Z0-9/\-]{4,30})",
    "preauth_no": r"pre-?auth(?:ori[sz]ation)? (?:no|number)\.?\s*[:\-]\s*([A-Z0-9/\-]{4,30})",
    "policy_no": r"policy (?:no|number)\.?\s*[:\-]\s*([A-Z0-9/\-]{4,30})",
    "uhid": r"\buhid\s*[:\-]\s*([A-Z0-9/\-]{4,20})",
    "ip_no": r"\bip (?:no|number)\.?\s*[:\-]\s*([A-Z0-9/\-]{4,20})",
    "patient_name": r"(?:patient name|member name|^name)\s*[:\-]\s*([A-Za-z][A-Za-z .']{1,60})$",
    "doa": r"date of admission\s*[:\-]\s*" + tracking.DATE_RX,
    "printed": r"^date\s*[:\-]\s*" + tracking.DATE_RX,
}


def identifiers(text: str) -> dict:
    out = {}
    for k, rx in ID_RX.items():
        m = re.search(rx, text, re.I | re.M)
        if m:
            out[k] = m.group(1).strip()
    for k in ("doa", "printed"):
        if k in out:
            out[k] = tracking.parse_date(out[k])
    return out


def _at(d: date | None, end_of_day: bool = False) -> datetime | None:
    if d is None:
        return None
    return datetime.combine(d, time(23, 59, 59) if end_of_day else time(12, 0), tzinfo=IST)


# ---------------------------------------------------------------- import: routes
def _staff(user: User, write: bool = True) -> None:
    if user.role not in (("admin", "owner") if write else ("admin", "owner", "desk")):
        raise HTTPException(403, "Imports are run by an Aeternix operator or the hospital admin")


@router.post("/imports")
async def create_import(file: UploadFile = File(...), user: User = Depends(current_user)):
    _staff(user)
    data = await file.read()
    if not zipfile.is_zipfile(io.BytesIO(data)):
        raise HTTPException(415, "Upload the bundle as one ZIP file")
    digest = hashlib.sha256(data).hexdigest()
    path = f"{user.hospital_id}/imports/{digest}.zip"
    with tx() as c:
        dup = c.execute("select id, status from imports where hospital_id=%s and sha256=%s", (user.hospital_id, digest)).fetchone()
        if dup:
            raise HTTPException(409, {"code": "duplicate", "import_id": str(dup["id"]), "message": "This bundle was already imported"})
    storage.put(path, data, "application/zip")
    with tx() as c:
        imp = c.execute("""insert into imports (hospital_id, storage_path, filename, sha256, created_by)
                           values (%s,%s,%s,%s,%s) returning id, status""",
                        (user.hospital_id, path, file.filename or "bundle.zip", digest, _uid(c, user))).fetchone()
        jobs.emit(c, hospital_id=user.hospital_id, name="import.created", payload={"import_id": str(imp["id"])}, run_mode="replay")
    return {"import_id": str(imp["id"]), "status": imp["status"]}


def _uid(c, user: User):
    return user.id if c.execute("select 1 from auth.users where id=%s", (user.id,)).fetchone() else None


@router.get("/imports")
def list_imports(user: User = Depends(current_user)):
    _staff(user, write=False)
    with tx() as c:
        return c.execute("""select id, filename, status, created_at, report->'summary' as summary from imports
                            where hospital_id=%s order by created_at desc""", (user.hospital_id,)).fetchall()


@router.get("/imports/{import_id}")
def get_import(import_id: str, user: User = Depends(current_user)):
    _staff(user, write=False)
    with tx() as c:
        imp = c.execute("select * from imports where id=%s and hospital_id=%s", (import_id, user.hospital_id)).fetchone()
        if not imp:
            raise HTTPException(404, "Import not found")
        jl = c.execute("""select kind, status, attempts, error from jobs where hospital_id=%s and payload->>'import_id'=%s
                          order by id""", (user.hospital_id, import_id)).fetchall()
        steps: dict = {}
        for j in jl:                               # one line per step (ingest runs as many batch jobs)
            prev = steps.get(j["kind"])
            if not prev or prev["status"] == "done":
                steps[j["kind"]] = j
        imp["jobs"] = list(steps.values())
        imp["progress"] = c.execute("""select count(*) filter (where kind in ('document','bank_statement')) as total,
                                       count(*) filter (where kind in ('document','bank_statement') and status <> 'new') as done
                                       from import_files where import_id=%s""", (import_id,)).fetchone()
        if imp["status"] == "needs_mapping":
            f = c.execute("select path from import_files where import_id=%s and kind='register' limit 1", (import_id,)).fetchone()
            raw = zipfile.ZipFile(io.BytesIO(storage.get_bytes(imp["storage_path"]))).read(f["path"])
            header = next(csv.reader(io.StringIO(raw.decode("utf-8-sig", errors="replace"))))
            imp["mapping_needed"] = {"columns": header, "guess": guess_mapping(header), "canonical": list(CANON),
                                     "required": REQUIRED + ["one of claim_no / preauth_no / ip_no"]}
        return imp


class MappingIn(BaseModel):
    name: str = "register"
    columns: dict[str, str]


@router.put("/imports/{import_id}/mapping")
def set_mapping(import_id: str, body: MappingIn, user: User = Depends(current_user)):
    _staff(user)
    bad = [k for k in body.columns if k not in CANON]
    if bad:
        raise HTTPException(422, f"Unknown fields: {bad}")
    if not mapping_ok(body.columns):
        raise HTTPException(422, "Map patient name, admission date and one of claim / pre-auth / IP number")
    with tx() as c:
        imp = c.execute("select * from imports where id=%s and hospital_id=%s", (import_id, user.hospital_id)).fetchone()
        if not imp:
            raise HTTPException(404, "Import not found")
        f = c.execute("select path from import_files where import_id=%s and kind='register' limit 1", (import_id,)).fetchone()
        raw = zipfile.ZipFile(io.BytesIO(storage.get_bytes(imp["storage_path"]))).read(f["path"])
        header = next(csv.reader(io.StringIO(raw.decode("utf-8-sig", errors="replace"))))
        missing = [v for v in body.columns.values() if v not in header]
        if missing:
            raise HTTPException(422, f"Columns not in the register: {missing}")
        prof = c.execute("""insert into mapping_profiles (hospital_id, name, signature, columns, created_by) values (%s,%s,%s,%s,%s)
                            on conflict (hospital_id, signature) do update set columns=excluded.columns, name=excluded.name
                            returning id""", (user.hospital_id, body.name, signature(header), Jsonb(body.columns), _uid(c, user))).fetchone()
        c.execute("update imports set mapping_profile_id=%s, status='unpacked' where id=%s", (prof["id"], import_id))
        jobs.enqueue(c, hospital_id=user.hospital_id, engine="replay", kind="replay.parse_register",
                     payload={"import_id": import_id, "profile": str(prof["id"])}, run_mode="replay")
    return {"profile_id": str(prof["id"])}


# ---------------------------------------------------------------- import: jobs
def _imp(c, job) -> dict:
    return c.execute("select * from imports where id=%s", (job["payload"]["import_id"],)).fetchone()


def _zip(imp) -> zipfile.ZipFile:
    return zipfile.ZipFile(io.BytesIO(storage.get_bytes(imp["storage_path"])))


def _next(c, imp, name: str, status: str | None = None, **payload):
    if status:
        c.execute("update imports set status=%s where id=%s", (status, imp["id"]))
    jobs.emit(c, hospital_id=str(imp["hospital_id"]), name=name, payload={"import_id": str(imp["id"]), **payload}, run_mode="replay")


def _csv_kind(data: bytes) -> str:
    head = _hnorm(data[:2000].decode("utf-8-sig", errors="replace").splitlines()[0] if data else "")
    if re.search(r"narration|particulars|withdrawal|deposit|balance", head):
        return "bank_statement"
    if re.search(r"claim|patient|admission|insurer|tpa", head):
        return "register"
    return "other"


@jobs.handler("replay.unpack")
def unpack(c, job):
    imp = _imp(c, job)
    z = _zip(imp)
    seen: dict[str, str] = {}
    present = {"documents": 0, "register": 0, "bank_statement": 0, "other": 0, "duplicates": 0}
    for info in z.infolist():
        if info.is_dir() or info.filename.startswith("__MACOSX") or info.filename.split("/")[-1].startswith("."):
            continue
        data = z.read(info.filename)
        sha = hashlib.sha256(data).hexdigest()
        low = info.filename.lower()
        if low.endswith((".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff")):
            kind = "document"
        elif low.endswith((".csv", ".txt")):
            kind = _csv_kind(data)
        else:
            kind = "other"
        fdate = datetime(*info.date_time, tzinfo=IST) if info.date_time[0] >= 1990 else None
        row = c.execute("""insert into import_files (hospital_id, import_id, path, sha256, kind, size_bytes, file_date, duplicate_of, status)
                           values (%s,%s,%s,%s,%s,%s,%s,%s,%s) returning id""",
                        (imp["hospital_id"], imp["id"], info.filename, sha, kind, len(data), fdate, seen.get(sha),
                         "skipped" if sha in seen else "new")).fetchone()
        if sha in seen:
            present["duplicates"] += 1
        else:
            seen[sha] = row["id"]
        present["documents" if kind == "document" else kind] += 1
    c.execute("update imports set present=%s where id=%s", (Jsonb(present), imp["id"]))
    _next(c, imp, "import.unpacked", "unpacked")
    return present


@jobs.handler("replay.parse_register")
def parse_register(c, job):
    imp = _imp(c, job)
    f = c.execute("select * from import_files where import_id=%s and kind='register' and status='new' order by path limit 1",
                  (imp["id"],)).fetchone()
    if not f:                                   # no register: documents and letters only (spec: allowed, flagged in report)
        _next(c, imp, "import.register_parsed", "registered")
        return {"rows": 0}
    raw = _zip(imp).read(f["path"])
    rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig", errors="replace"))))
    header = rows[0]
    prof = c.execute("select * from mapping_profiles where hospital_id=%s and signature=%s",
                     (imp["hospital_id"], signature(header))).fetchone()
    m = prof["columns"] if prof else guess_mapping(header)
    if not mapping_ok(m):
        c.execute("update imports set status='needs_mapping' where id=%s", (imp["id"],))
        c.execute("""insert into tasks (hospital_id, import_id, kind, role, title, due_at) values (%s,%s,'other','operator',%s, now() + interval '1 day')""",
                  (imp["hospital_id"], imp["id"], f"Map the register columns for import {imp['filename']}"[:200]))
        return {"needs_mapping": True, "guess": m}
    if not prof:
        prof = c.execute("""insert into mapping_profiles (hospital_id, name, signature, columns) values (%s,%s,%s,%s)
                            on conflict do nothing returning id""",
                         (imp["hospital_id"], "auto: " + f["path"].split("/")[-1], signature(header), Jsonb(m))).fetchone()
    c.execute("delete from register_rows where import_id=%s", (imp["id"],))
    idx = {h: i for i, h in enumerate(header)}
    n = 0
    for no, r in enumerate(rows[1:], start=2):
        if not any(x.strip() for x in r):
            continue
        mapped = {k: (r[idx[col]].strip() if idx[col] < len(r) else "") for k, col in m.items()}
        c.execute("insert into register_rows (hospital_id, import_id, row_no, raw, mapped) values (%s,%s,%s,%s,%s)",
                  (imp["hospital_id"], imp["id"], no, Jsonb(dict(zip(header, r))), Jsonb(mapped)))
        n += 1
    c.execute("update import_files set status='ingested' where id=%s", (f["id"],))
    if prof:
        c.execute("update imports set mapping_profile_id=coalesce(mapping_profile_id, %s) where id=%s", (prof["id"], imp["id"]))
    _next(c, imp, "import.register_parsed", "registered")
    return {"rows": n}


@jobs.handler("replay.ingest")
def ingest(c, job):
    """Rules reader only (text layer, OCR for scans). The model reader is for the review queue, not bulk import:
    a 500-file bundle must not cost model calls before anyone has looked at it."""
    imp = _imp(c, job)
    z = _zip(imp)
    hid = imp["hospital_id"]
    c.execute("update imports set status='ingesting' where id=%s", (imp["id"],))
    done = failed = credits = 0
    batch = c.execute("""select * from import_files where import_id=%s and status='new' and kind in ('document','bank_statement')
                         order by kind desc, path limit %s""", (imp["id"], INGEST_BATCH)).fetchall()
    for f in batch:
        data = z.read(f["path"])
        try:
            if f["kind"] == "bank_statement":
                for t in tracking.parse_bank_csv(data):
                    r = c.execute("""insert into bank_transactions (hospital_id, import_id, txn_date, narration, reference, amount, utr, raw)
                                     values (%s,%s,%s,%s,%s,%s,%s,%s) on conflict do nothing returning id""",
                                  (hid, imp["id"], t["txn_date"], t["narration"], t["reference"], t["amount"], t["utr"], Jsonb(t["raw"]))).fetchone()
                    credits += bool(r)
                c.execute("update import_files set status='ingested' where id=%s", (f["id"],))
                continue
            mime = "application/pdf" if data[:5] == b"%PDF-" else ("image/png" if data[:4] == b"\x89PNG" else "image/jpeg")
            existing = c.execute("select id from documents where hospital_id=%s and sha256=%s", (hid, f["sha256"])).fetchone()
            if existing:                            # already in the hospital's store (an earlier import or upload)
                c.execute("update import_files set status='skipped', document_id=%s, error='already stored' where id=%s",
                          (existing["id"], f["id"]))
                continue
            res = intake.read_document(data, mime)
            path = f"{hid}/{f['sha256'][:2]}/{f['sha256']}"
            storage.put(path, data, mime)
            ids = identifiers("\n".join(res.pages))
            if ids.get("printed"):
                eff, src = _at(ids["printed"], end_of_day=False), "printed"
            elif f["file_date"]:
                eff, src = f["file_date"], "file"
            else:
                eff, src = imp["created_at"], "import"
            doc = c.execute("""insert into documents (hospital_id, case_id, sha256, storage_path, filename, mime, doc_type, pages,
                               read_method, page_types, type_scores, size_bytes, import_id, channel, source_ref, effective_at, effective_source)
                               values (%s,null,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'import',%s,%s,%s) returning id""",
                            (hid, f["sha256"], path, f["path"].split("/")[-1], mime, res.doc_type, len(res.pages), res.method,
                             Jsonb(res.page_types), Jsonb(res.scores), len(data), imp["id"], f["path"], eff, src)).fetchone()
            for i, (text, pt, q, wd) in enumerate(zip(res.pages, res.page_types, res.quality, res.words), start=1):
                c.execute("insert into document_pages (document_id, hospital_id, page, text, page_type, quality, quality_notes, words) values (%s,%s,%s,%s,%s,%s,%s,%s)",
                          (doc["id"], hid, i, text, pt, q[0], Jsonb(q[1]), Jsonb(wd)))
            for fl in res.fields:
                c.execute("""insert into extracted_fields (hospital_id, case_id, document_id, name, value, original_value, page,
                             start_pos, end_pos, snippet, method, needs_review, reader, bbox) values (%s,null,%s,%s,%s,%s,%s,%s,%s,%s,%s,false,'rules',%s)""",
                          (hid, doc["id"], fl.name, fl.value, fl.value, fl.page, fl.start, fl.end, fl.snippet, fl.method,
                           Jsonb(fl.bbox) if fl.bbox else None))
            c.execute("update import_files set status='ingested', document_id=%s, mime=%s where id=%s", (doc["id"], mime, f["id"]))
            done += 1
        except Exception as e:                     # noqa: BLE001 - one bad file never stops the import
            c.execute("update import_files set status='failed', error=%s where id=%s", (str(e)[:300], f["id"]))
            failed += 1
    left = c.execute("""select count(*) n from import_files where import_id=%s and status='new' and kind in ('document','bank_statement')""",
                     (imp["id"],)).fetchone()["n"]
    if left:                                       # the next batch is its own job (and its own transaction)
        jobs.enqueue(c, hospital_id=str(imp["hospital_id"]), engine="replay", kind="replay.ingest", payload={"import_id": str(imp["id"])},
                     run_mode="replay", key=f"ingest:{imp['id']}:{left}")
        return {"documents": done, "failed": failed, "credits": credits, "left": left}
    _next(c, imp, "import.ingested", "ingested")
    return {"documents": done, "failed": failed, "credits": credits, "left": 0}


# ---------------------------------------------------------------- linking
PROC_RX = [("lapchole", r"cholecystectomy|cholelithiasis|gall ?stone"), ("appendix", r"appendic"),
           ("cataract", r"cataract|phaco")]
BILL_LINE = re.compile(r"^\s*([a-z_]+)\s*\|\s*(.+?)\s*\|\s*([\d.]+)\s*\|\s*([\d,.]+)\s*\|\s*([\d,.]+)\s*$", re.I | re.M)
CATS = {"room", "icu", "ot", "surgeon", "anaesthesia", "consult", "procedure", "investigations", "pharmacy",
        "consumables", "implants", "misc", "nonpayable"}


def _payer(c, hid, insurer: str, tpa: str | None) -> str:
    name = (insurer or "Unknown payer").strip()
    r = c.execute("select id from payers where hospital_id=%s and lower(name)=lower(%s)", (hid, name)).fetchone()
    if r:
        return r["id"]
    return c.execute("insert into payers (hospital_id, name, kind, via_tpa) values (%s,%s,'insurer',%s) returning id",
                     (hid, name, tpa or None)).fetchone()["id"]


def _case_from_row(c, imp, row) -> str:
    m, hid = row["mapped"], imp["hospital_id"]
    doa, dod = tracking.parse_date(m.get("doa")), tracking.parse_date(m.get("dod"))
    payer = _payer(c, hid, m.get("insurer") or m.get("tpa"), m.get("tpa"))
    pat = c.execute("insert into patients (hospital_id, full_name, uhid) values (%s,%s,%s) returning id",
                    (hid, m.get("patient_name") or "Unknown", m.get("uhid") or None)).fetchone()["id"]
    pol = None
    if m.get("policy_no"):
        pol = c.execute("insert into policies (hospital_id, patient_id, payer_id, policy_number) values (%s,%s,%s,%s) returning id",
                        (hid, pat, payer, m["policy_no"])).fetchone()["id"]
    num = f"RP-{str(imp['id'])[:4].upper()}-{row['row_no']:04d}"
    cs = c.execute("""insert into cases (hospital_id, case_number, patient_id, policy_id, payer_id, stage, admitted_at, discharged_at,
                      import_id, claim_no, preauth_no, ip_no, billed_amount) values (%s,%s,%s,%s,%s,'closed',%s,%s,%s,%s,%s,%s,%s) returning id""",
                   (hid, num, pat, pol, payer, _at(doa) or imp["created_at"], _at(dod), imp["id"], m.get("claim_no") or None,
                    m.get("preauth_no") or None, m.get("ip_no") or None, tracking.money(m.get("claimed")) or 0)).fetchone()["id"]
    c.execute("update register_rows set case_id=%s where id=%s", (cs, row["id"]))
    return cs


def link_document(ids: dict, cases: list[dict]) -> tuple[str | None, str | None, str | None]:
    """(case_id, method, confidence). Spec key order; a key that hits more than one case is not used."""
    def one(pred):
        hits = [x for x in cases if pred(x)]
        return hits[0]["id"] if len(hits) == 1 else None
    eq = lambda a, b: bool(a) and bool(b) and a.strip().upper() == b.strip().upper()
    for key, method, conf in (("claim_no", "claim_no", "high"), ("preauth_no", "preauth_no", "high")):
        if ids.get(key):
            h = one(lambda x: eq(x.get(key), ids[key]))
            if h:
                return h, method, conf
    doa = ids.get("doa")
    for key, method in (("policy_no", "policy_doa"), ("uhid", "uhid_doa"), ("ip_no", "ip_doa")):
        if ids.get(key):
            h = one(lambda x: eq(x.get(key), ids[key]) and (doa is None or x["doa"] == doa) if key != "ip_no"
                    else eq(x.get(key), ids[key]))
            if h:
                return h, method, "high" if key == "ip_no" or doa else "medium"
    if ids.get("patient_name") and doa:
        h = one(lambda x: x["doa"] == doa and jaro_winkler(_pname(x["name"]), _pname(ids["patient_name"])) >= 0.92)
        if h:
            return h, "name_doa", "low"
    return None, None, None


@jobs.handler("replay.link")
def link(c, job):
    imp = _imp(c, job)
    hid = imp["hospital_id"]
    for row in c.execute("select * from register_rows where import_id=%s and case_id is null order by row_no", (imp["id"],)).fetchall():
        _case_from_row(c, imp, row)
    cases = c.execute("""select cs.id, cs.claim_no, cs.preauth_no, cs.ip_no, pt.uhid, pt.full_name as name, po.policy_number as policy_no,
                         (cs.admitted_at at time zone 'Asia/Kolkata')::date as doa
                         from cases cs join patients pt on pt.id=cs.patient_id left join policies po on po.id=cs.policy_id
                         where cs.import_id=%s""", (imp["id"],)).fetchall()
    docs = c.execute("""select d.id, d.source_ref, string_agg(p.text, E'\\n' order by p.page) as text from documents d
                        join document_pages p on p.document_id=d.id where d.import_id=%s and d.case_id is null group by d.id""",
                     (imp["id"],)).fetchall()
    # learn uhid / ip from documents that link by claim or pre-auth number, so later documents can use them
    by_case = {x["id"]: x for x in cases}
    result: dict = {}
    for rnd in range(3):                       # name+DOA only on the last pass, after UHID/IP have been learned
        for d in docs:
            if d["id"] in result:
                continue
            ids = identifiers(d["text"] or "")
            cid, method, conf = link_document(ids, cases)
            if cid and (method != "name_doa" or rnd == 2):
                result[d["id"]] = (cid, method, conf)
                x = by_case[cid]
                for k in ("uhid", "ip_no", "policy_no"):
                    if ids.get(k) and not x.get(k):
                        x[k] = ids[k]
    # folder: a document that names nobody (an ID card, an e-card) takes the case its folder agrees on, if unanimous
    folders: dict[str, set] = {}
    for d in docs:
        if d["id"] in result:
            folders.setdefault(d["source_ref"].rsplit("/", 1)[0], set()).add(result[d["id"]][0])
    for d in docs:
        if d["id"] not in result:
            got = folders.get(d["source_ref"].rsplit("/", 1)[0], set())
            if len(got) == 1:
                result[d["id"]] = (next(iter(got)), "folder", "medium")
    counts: dict[str, int] = {}
    for did, (cid, method, conf) in result.items():
        c.execute("update documents set case_id=%s, link_method=%s, link_confidence=%s where id=%s", (cid, method, conf, did))
        c.execute("update extracted_fields set case_id=%s where document_id=%s", (cid, did))
        counts[method] = counts.get(method, 0) + 1
    unlinked = [d for d in docs if d["id"] not in result]
    for d in unlinked:
        if c.execute("select 1 from tasks where import_id=%s and title=%s and status='open'", (imp["id"], f"Link document {d['source_ref']} to a claim"[:200])).fetchone():
            continue
        c.execute("""insert into tasks (hospital_id, import_id, kind, role, title, due_at) values (%s,%s,'other','reviewer',%s, now() + interval '2 days')""",
                  (hid, imp["id"], f"Link document {d['source_ref']} to a claim"[:200]))
    for x in cases:
        _hydrate(c, x["id"], by_case[x["id"]])
    _next(c, imp, "import.linked", "linked")
    return {"linked": counts, "unlinked": len(unlinked)}


def _hydrate(c, case_id, known: dict):
    """Fill the case from its documents: procedure, diagnosis, dates, room, policy limits, bill lines."""
    docs = c.execute("""select d.id, d.doc_type, string_agg(p.text, E'\\n' order by p.page) as text from documents d
                        join document_pages p on p.document_id=d.id where d.case_id=%s group by d.id""", (case_id,)).fetchall()
    text = {d["doc_type"]: d for d in docs}
    allt = "\n".join(d["text"] or "" for d in docs if d["doc_type"] in ("preauth_form", "admission_note", "discharge_summary"))
    proc = next((p for p, rx in PROC_RX if re.search(rx, allt, re.I)), None)
    dx = re.search(r"(?:final|provisional) diagnosis\s*[:\-]\s*(.+)", allt, re.I)
    icd = re.search(r"icd-?10\s*[:\-]\s*([A-Z]\d{2}(?:\.\d{1,2})?)", allt, re.I)
    c.execute("update cases set procedure_id=coalesce(procedure_id,%s), provisional_dx=coalesce(provisional_dx,%s), icd10=coalesce(icd10,%s) where id=%s",
              (proc, dx.group(1).strip() if dx else None, icd.group(1) if icd else None, case_id))
    if known.get("uhid"):
        c.execute("update patients set uhid=coalesce(uhid,%s) where id=(select patient_id from cases where id=%s)", (known["uhid"], case_id))
    if known.get("ip_no"):
        c.execute("update cases set ip_no=coalesce(ip_no,%s) where id=%s", (known["ip_no"], case_id))
    card = text.get("policy_card")
    if card:
        t = card["text"] or ""
        si = tracking.money((re.search(r"sum insured\s*[:\-]\s*" + tracking.MONEY, t, re.I) or [None, None])[1])
        pct = re.search(r"room rent eligibility\s*[:\-]\s*([\d.]+)\s*%\s*of sum insured", t, re.I)
        cop = re.search(r"co-?pay\s*[:\-]\s*([\d.]+)\s*%", t, re.I)
        rule = {"kind": "pctSI", "roomPct": float(pct.group(1)), "icuPct": float(pct.group(1)) * 2} if pct else {"kind": "none"}
        c.execute("""update policies set sum_insured=coalesce(%s, sum_insured), room_rule=%s, copay_pct=%s
                     where id=(select policy_id from cases where id=%s)""",
                  (si, Jsonb(rule), Decimal(cop.group(1)) if cop else 0, case_id))
    bill = text.get("bill")
    if bill and not c.execute("select 1 from bill_lines where case_id=%s", (case_id,)).fetchone():
        n, total = 0, Decimal(0)
        for m in BILL_LINE.finditer(bill["text"] or ""):
            cat = m.group(1).lower()
            if cat not in CATS:
                continue
            qty, rate = Decimal(m.group(3)), tracking.money(m.group(4)) or Decimal(0)
            c.execute("""insert into bill_lines (hospital_id, case_id, position, category, description, qty, rate, document_id)
                         select hospital_id, id, %s, %s, %s, %s, %s, %s from cases where id=%s""",
                      (n, cat, m.group(2), qty, rate, bill["id"], case_id))
            n += 1
            total += qty * rate
            if cat == "room":
                room = "single" if re.search(r"single", m.group(2), re.I) else "deluxe" if re.search(r"deluxe", m.group(2), re.I) \
                    else "twin" if re.search(r"twin", m.group(2), re.I) else "general"
                c.execute("update cases set room_category=%s, room_rent_per_day=%s where id=%s", (room, rate, case_id))
        if n:
            c.execute("update cases set billed_amount=%s where id=%s", (total, case_id))


# ---------------------------------------------------------------- outcomes
@jobs.handler("replay.outcomes")
def outcomes(c, job):
    imp = _imp(c, job)
    hid = imp["hospital_id"]
    stats = {"letters": 0, "sum_mismatch": 0, "conflicts": 0, "complete": 0}
    cases = c.execute("""select cs.id, cs.claim_no, py.name as payer, py.via_tpa as tpa, r.mapped
                         from cases cs left join payers py on py.id=cs.payer_id left join register_rows r on r.case_id=cs.id
                         where cs.import_id=%s""", (imp["id"],)).fetchall()
    out: dict = {}
    for cs in cases:
        cid = cs["id"]
        c.execute("delete from payer_events where case_id=%s and source in ('letter','register','bank')", (cid,))
        o = {"claimed": None, "settled": None, "tds": None, "utr": None, "settled_on": None, "queried": False,
             "rejected": False, "sources": {}, "conflicts": []}
        for d in c.execute("""select d.id, d.effective_at, string_agg(p.text, E'\\n' order by p.page) as text from documents d
                              join document_pages p on p.document_id=d.id where d.case_id=%s and d.doc_type='payer_letter'
                              group by d.id order by d.effective_at""", (cid,)).fetchall():
            L = tracking.read_letter(d["text"] or "", hospital_id=str(hid), case_id=str(cid))
            stats["letters"] += 1
            kind = {"settlement_advice": "settlement_advice", "query": "query", "rejection": "rejection",
                    "final_approved": "final_approved"}.get(L["kind"])
            if not kind:
                continue
            ev = c.execute("""insert into payer_events (hospital_id, case_id, kind, amount, reference, document_id, received_at, details, source)
                              values (%s,%s,%s,%s,%s,%s,%s,%s,'letter') returning id""",
                           (hid, cid, kind, L["settled"], L["utr"] or L["claim_no"], d["id"], d["effective_at"],
                            Jsonb({"reader": L["reader"], **({"text": L["text"]} if L["text"] else {})}))).fetchone()
            if kind == "query":
                o["queried"] = True
            if kind == "rejection":
                o["rejected"] = True
            if kind == "settlement_advice":
                for k in ("claimed", "settled", "tds", "utr"):
                    if L[k] is not None:
                        o[k], o["sources"][k] = L[k], "letter"
                o["settled_on"], o["sources"]["settled_on"] = d["effective_at"].astimezone(IST).date(), "letter"
                c.execute("delete from deductions where case_id=%s", (cid,))
                for x in L["deductions"]:
                    code, method = tracking.reason_code(x["reason_text"])
                    c.execute("""insert into deductions (hospital_id, case_id, payer_event_id, amount, reason_text, reason_code, reason_method, cause, document_id)
                                 values (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                              (hid, cid, ev["id"], x["amount"], x["reason_text"], code, method, tracking.CAUSE[code], d["id"]))
                if L["sum_ok"] is False:
                    stats["sum_mismatch"] += 1
                    o["conflicts"].append({"field": "deductions", "note": "deduction lines do not add up to claimed minus settled"})
        m = cs["mapped"] or {}
        for k, src in (("claimed", "claimed"), ("settled", "settled"), ("tds", "tds"), ("utr", "utr"), ("settled_on", "settled_on")):
            v = tracking.parse_date(m.get(src)) if k == "settled_on" else (m.get(src) or None) if k == "utr" else tracking.money(m.get(src))
            if v in (None, ""):
                continue
            if o[k] is None:
                o[k], o["sources"][k] = v, "register"
            elif str(o[k]).upper() != str(v).upper():
                o["conflicts"].append({"field": k, "letter": str(o[k]), "register": str(v)})
        if (m.get("status") or "").lower().startswith("reject"):
            o["rejected"] = True
        decided = (c.execute("select overrides from claim_outcomes where case_id=%s", (cid,)).fetchone() or {}).get("overrides") or {}
        open_conf = [x for x in o["conflicts"] if x["field"] not in decided]
        if open_conf:
            stats["conflicts"] += 1
            title = f"Outcome conflict on {cs['claim_no'] or 'claim'}: " + ", ".join(x["field"] for x in open_conf)
            if not c.execute("select 1 from tasks where case_id=%s and title=%s and status='open'", (cid, title)).fetchone():
                c.execute("""insert into tasks (hospital_id, case_id, import_id, kind, role, title, due_at)
                             values (%s,%s,%s,'other','reviewer',%s, now() + interval '2 days')""", (hid, cid, imp["id"], title))
        out[cid] = (cs, o)
    # bank
    # every credit of the hospital not already matched: a statement sent twice, or overlapping months, is one ledger
    credits = c.execute("""select b.id, b.txn_date, b.narration, b.amount, b.utr from bank_transactions b
                           where b.hospital_id=%s and not exists (select 1 from payments p where p.bank_txn_id=b.id
                                and p.status='matched' and not (p.case_id = any(%s)))
                           order by b.txn_date""", (hid, [cs["id"] for cs in cases])).fetchall()
    c.execute("delete from payments where status='unmatched' and bank_txn_id = any(%s)", ([x["id"] for x in credits],))
    claims = [{"case_id": cid, "payer": cs["payer"], "tpa": cs["tpa"], "utr": o["utr"], "settled_on": o["settled_on"],
               "net": (o["settled"] - (o["tds"] or 0)) if o["settled"] is not None else None} for cid, (cs, o) in out.items()]
    c.execute("delete from payments where case_id = any(%s) and coalesce(match_method,'') <> 'manual'", (list(out),))
    manual = {r["case_id"]: r["amount"] for r in c.execute(
        "select case_id, amount from payments where case_id = any(%s) and match_method='manual'", (list(out),)).fetchall()}
    claims = [x for x in claims if x["case_id"] not in manual]
    matches = tracking.match_credits(credits, claims)
    received: dict = dict(manual)
    amt = {x["id"]: x for x in credits}
    net = {x["case_id"]: x["net"] for x in claims}
    ignored = {r["bank_txn_id"] for r in c.execute("select bank_txn_id from payments where status='disputed' and bank_txn_id = any(%s)",
                                                   ([x["id"] for x in credits],)).fetchall()}
    for mt in matches:
        for cid in mt["case_ids"]:
            got = net[cid] if len(mt["case_ids"]) > 1 else amt[mt["credit_id"]]["amount"]
            received[cid] = got
            c.execute("""insert into payments (hospital_id, case_id, bank_txn_id, amount, tds, utr, match_method, match_score, status)
                         values (%s,%s,%s,%s,%s,%s,%s,1,'matched')""",
                      (hid, cid, mt["credit_id"], got, out[cid][1]["tds"], amt[mt["credit_id"]]["utr"], mt["method"]))
    matched_credit_ids = {m["credit_id"] for m in matches}
    for cr in credits:
        if cr["id"] not in matched_credit_ids and cr["id"] not in ignored:
            c.execute("insert into payments (hospital_id, bank_txn_id, amount, utr, status) values (%s,%s,%s,%s,'unmatched')",
                      (hid, cr["id"], cr["amount"], cr["utr"]))
    prev = {r["case_id"]: r["overrides"] for r in c.execute(
        "select case_id, overrides from claim_outcomes where case_id = any(%s)", (list(out),)).fetchall()}
    for cid, (cs, o) in out.items():
        ov = prev.get(cid) or {}
        for k, v in ov.items():                    # a reviewer decided this field: it wins, and its conflict is closed
            o[k] = tracking.parse_date(v) if k == "settled_on" else v if k == "utr" else Decimal(str(v))
            o["sources"][k] = "reviewer"
            o["conflicts"] = [x for x in o["conflicts"] if x["field"] != k]
        deducted = (o["claimed"] - o["settled"]) if o["claimed"] is not None and o["settled"] is not None else None
        if cid in received:
            o["sources"]["received"] = "bank"
        complete = o["settled"] is not None and o["claimed"] is not None and not o["conflicts"]
        stats["complete"] += complete
        c.execute("""insert into claim_outcomes (case_id, hospital_id, claimed, approved, settled, deducted, tds, received, utr, settled_on,
                     queried, rejected, sources, conflicts, complete) values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                     on conflict (case_id) do update set claimed=excluded.claimed, approved=excluded.approved, settled=excluded.settled,
                     deducted=excluded.deducted, tds=excluded.tds, received=excluded.received, utr=excluded.utr,
                     settled_on=excluded.settled_on, queried=excluded.queried, rejected=excluded.rejected, sources=excluded.sources,
                     conflicts=excluded.conflicts, complete=excluded.complete, updated_at=now()""",
                  (cid, hid, o["claimed"], o["settled"], o["settled"], deducted, o["tds"], received.get(cid), o["utr"], o["settled_on"],
                   o["queried"], o["rejected"], Jsonb(o["sources"]), Jsonb(o["conflicts"], dumps=lambda x: json.dumps(x, default=str)), complete))
        c.execute("update cases set settled_amount=%s, received_amount=%s where id=%s", (o["settled"], received.get(cid), cid))
    stats["bank"] = {"credits": len(credits), "matched": len(matches), "by_method": _count(m["method"] for m in matches),
                     "unmatched_credits": len(credits) - len(matched_credit_ids)}
    # deductions were rebuilt: re-mark them predicted / missed from the latest run, if there is one
    last = c.execute("select id from replay_runs where import_id=%s and status='done' order by created_at desc limit 1", (imp["id"],)).fetchone()
    if last:
        from . import knowledge
        for p in c.execute("select case_id, flags from replay_predictions where run_id=%s and checkpoint='final_filed'", (last["id"],)).fetchall():
            knowledge.record_outcomes(c, str(p["case_id"]), p["flags"], "replay")
    _next(c, imp, "import.outcomes_built", "built")
    return stats


def _count(xs) -> dict:
    out: dict = {}
    for x in xs:
        out[x] = out.get(x, 0) + 1
    return out


@jobs.handler("replay.report")
def report(c, job):
    imp = _imp(c, job)
    rep = build_import_report(c, imp["id"])
    c.execute("update imports set report=%s where id=%s", (Jsonb(rep, dumps=lambda x: json.dumps(x, default=str)), imp["id"]))
    return rep["summary"]


def build_import_report(c, import_id) -> dict:
    q = lambda sql: c.execute(sql, (import_id,)).fetchall()
    files = q("select kind, status, count(*) n from import_files where import_id=%s group by 1,2")
    links = q("select coalesce(link_method,'unlinked') m, coalesce(link_confidence,'-') conf, count(*) n from documents where import_id=%s group by 1,2")
    unl = q("select source_ref from documents where import_id=%s and case_id is null order by 1")
    oc = q("""select count(*) claims, count(*) filter (where o.complete) complete, count(*) filter (where o.queried) queried,
              count(*) filter (where jsonb_array_length(o.conflicts) > 0) conflicts, count(*) filter (where o.received is not null) paid,
              sum(o.claimed) claimed, sum(o.settled) settled, sum(o.deducted) deducted
              from cases cs left join claim_outcomes o on o.case_id=cs.id where cs.import_id=%s""")[0]
    ded = q("""select d.reason_code, d.cause, count(*) n, sum(d.amount) rupees from deductions d join cases cs on cs.id=d.case_id
               where cs.import_id=%s group by 1,2 order by 4 desc""")
    bank = q("""select coalesce(p.match_method, p.status) m, count(*) n from payments p join bank_transactions b on b.id=p.bank_txn_id
                where b.import_id=%s group by 1""")
    missing = q("""select cs.claim_no, array_agg(distinct d.doc_type) types from cases cs left join documents d on d.case_id=cs.id
                   where cs.import_id=%s group by cs.id""")
    no_letter = [m["claim_no"] for m in missing if "payer_letter" not in (m["types"] or [])]
    summary = {"claims": oc["claims"], "complete": oc["complete"], "conflicts": oc["conflicts"], "paid_matched": oc["paid"],
               "documents_unlinked": len(unl), "claimed": oc["claimed"], "deducted": oc["deducted"],
               "preventable_deducted": sum(d["rupees"] for d in ded if d["cause"] == "preventable")}
    return {"summary": summary, "files": files, "links": links, "unlinked": [u["source_ref"] for u in unl], "outcomes": oc,
            "deductions": ded, "bank": bank, "claims_without_letter": no_letter}


# ---------------------------------------------------------------- Replay runs
CHECKPOINTS = ["preauth_filed", "query_received", "final_filed", "after_settlement"]
STAGE_AT = {"preauth_filed": "preauth", "query_received": "claim", "final_filed": "claim", "after_settlement": "claim"}
# which deduction a Scrubber rule would have prevented
RULE_REASON = {"bill.nonpayable": {"NON_PAYABLE"}, "bill.room_proportion": {"PROPORTIONATE", "ROOM_RENT_EXCESS"},
               "bill.above_mou": {"TARIFF_OR_PACKAGE_DIFF"}, "clinical.los": {"EXCESS_LOS"}}


def rule_reasons(rule_id: str) -> set[str]:
    if rule_id.startswith("learned."):              # learned.<reason code>.<group>: the cut it was learned from
        return {rule_id.split(".")[1].upper()}
    if rule_id == "doc.page_quality":
        return set()                                 # a rescan request, not a missing document
    if rule_id in RULE_REASON:
        return RULE_REASON[rule_id]
    if rule_id.startswith("waiting."):
        return {"WAITING_PERIOD"}
    if rule_id == "coverage.policy_active":
        return {"POLICY_EXCLUSION"}
    if rule_id == "coverage.balance":
        return {"SUBLIMIT"}
    if rule_id.startswith("doc."):
        return {"DOCUMENT_MISSING"}
    if rule_id.startswith(("clinical.", "defence.")):
        return {"NOT_MEDICALLY_JUSTIFIED", "DOCUMENT_MISSING"}
    return set()


DOC_WORDS = {"investigation": {"investigation", "investigations", "diagnostic", "diagnostics", "ultrasound", "usg", "lab",
                                "laboratory", "cbc", "x-ray", "xray", "scan", "radiology"},
             "discharge_summary": {"discharge"}, "bill": {"bill", "itemised", "itemized", "breakup"},
             "policy_card": {"policy", "e-card", "ecard", "card"}, "id_proof": {"id", "kyc", "aadhaar", "identity"},
             "ot_notes": {"ot", "operation", "operative notes", "surgery notes"}, "implant_invoice": {"implant", "sticker", "invoice"},
             "icu_chart": {"icu", "chart", "vitals"}}


GENERIC_NONPAYABLE = re.compile(r"non[- ]?payable items|irdai|non[- ]?medical (items|expenses)|\bnme\b|consumables? not payable", re.I)


def explains(rule_id: str, code: str, reason_text: str | None, flag: dict | None = None) -> bool:
    """Did this flag point at this deduction? Money rules by reason code. Document and clinical flags only when the
    payer's words name what the flag asked for: a missing-ultrasound flag does not get credit for an ECG cut."""
    if code not in rule_reasons(rule_id):
        return False
    t = (reason_text or "").lower()
    if rule_id == "bill.nonpayable" and (flag or {}).get("items"):
        # the flag named lines; the cut must be for one of them, or worded generically ("non-payable items as per IRDAI")
        words = {w for it in flag["items"] for w in re.findall(r"[a-z]{4,}", it.lower())}
        return bool(GENERIC_NONPAYABLE.search(t)) or any(re.search(rf"\b{w}\b", t) for w in words)
    if code not in ("DOCUMENT_MISSING", "NOT_MEDICALLY_JUSTIFIED") or rule_id.startswith("learned."):
        return True
    words: set[str] = set()
    if rule_id.startswith("doc."):
        typ = rule_id[4:]
        words = DOC_WORDS.get(typ, set(typ.split("_")))
    elif rule_id.startswith("clinical."):
        from .scrubber import clinical
        ev = rule_id[9:]
        for p in clinical()["procedures"].values():
            for e in p.get("evidence", []):
                if e["id"] == ev:
                    words |= set(e["any_keywords"]) | set(e["in_types"])
        words |= set(ev.split("_"))
        words |= {w for t_ in list(words) for w in DOC_WORDS.get(t_, set())}
    else:
        return True
    return any(re.search(rf"\b{re.escape(w)}\b", t) for w in words if len(w) > 1)


def commit_sha() -> str:
    if os.environ.get("GIT_COMMIT"):
        return os.environ["GIT_COMMIT"]
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, timeout=5,
                              cwd=os.path.dirname(__file__)).stdout.strip() or "unknown"
    except Exception:                                      # noqa: BLE001
        return "unknown"


def prompt_versions() -> dict:
    base = os.path.join(os.path.dirname(__file__), "..", "prompts")
    out = {}
    for p in sorted(os.listdir(base)) if os.path.isdir(base) else []:
        vs = sorted(f for f in os.listdir(os.path.join(base, p)) if f.endswith(".yaml"))
        if vs:
            data = open(os.path.join(base, p, vs[-1]), "rb").read()
            out[p] = f"{vs[-1][:-5]}:{hashlib.sha256(data).hexdigest()[:12]}"
    return out


def rulebook() -> str:
    h = hashlib.sha256()
    root = os.path.join(os.path.dirname(__file__), "..", "rules")
    for dp, _, fs in sorted(os.walk(root)):
        for f in sorted(fs):
            h.update(f.encode())
            h.update(open(os.path.join(dp, f), "rb").read())
    return h.hexdigest()[:16]


def split(cases: list[dict], holdout: float = 0.3) -> dict:
    """By admission date: the earliest 70% develop, the latest 30% are held out. Never random: a random split
    lets the rules learn from claims admitted after the ones they are tested on."""
    cs = sorted(cases, key=lambda x: (x["admitted_at"], str(x["id"])))
    k = len(cs) - math.ceil(len(cs) * holdout)
    return {"dev": [str(x["id"]) for x in cs[:k]], "holdout": [str(x["id"]) for x in cs[k:]],
            "cutoff_doa": cs[k]["admitted_at"].isoformat() if k < len(cs) else None}


class RunIn(BaseModel):
    import_id: str


@router.post("/replay/runs")
def create_run(body: RunIn, user: User = Depends(current_user)):
    _staff(user)
    with tx() as c:
        imp = c.execute("select id, status from imports where id=%s and hospital_id=%s", (body.import_id, user.hospital_id)).fetchone()
        if not imp:
            raise HTTPException(404, "Import not found")
        if imp["status"] != "built":
            raise HTTPException(409, f"Import is {imp['status']}; outcomes must be built before a run")
        cases = c.execute("select id, admitted_at from cases where import_id=%s", (body.import_id,)).fetchall()
        run = c.execute("""insert into replay_runs (hospital_id, import_id, split, commit_sha, rulebook, prompt_versions, created_by)
                           values (%s,%s,%s,%s,%s,%s,%s) returning id""",
                        (user.hospital_id, body.import_id, Jsonb(split(cases)), commit_sha(), rulebook(), Jsonb(prompt_versions()),
                         _uid(c, user))).fetchone()
        jobs.emit(c, hospital_id=user.hospital_id, name="replay_run.created", payload={"run_id": str(run["id"])}, run_mode="replay")
    return {"run_id": str(run["id"])}


def cursors(c, case: dict) -> dict:
    """The moment each checkpoint happened, from the claim's own dates and payer events."""
    out = {}
    adm, dis = case["admitted_at"], case["discharged_at"]
    out["preauth_filed"] = adm.astimezone(IST).replace(hour=23, minute=59, second=59)
    q = c.execute("select min(received_at) t from payer_events where case_id=%s and kind in ('query','final_query','preauth_query')",
                  (case["id"],)).fetchone()["t"]
    if q:
        out["query_received"] = q
    if dis:
        out["final_filed"] = dis.astimezone(IST).replace(hour=23, minute=59, second=59)
    s = c.execute("select min(received_at) t from payer_events where case_id=%s and kind='settlement_advice'", (case["id"],)).fetchone()["t"]
    if s:
        out["after_settlement"] = s.astimezone(IST).replace(hour=23, minute=59, second=59)
    return out


@jobs.handler("replay.run_claims")
def run_claims(c, job):
    run = c.execute("select * from replay_runs where id=%s", (job["payload"]["run_id"],)).fetchone()
    if run["frozen"]:
        raise RuntimeError("frozen runs are never re-run; make a new run")
    hid = str(run["hospital_id"])
    sysuser = User(id="00000000-0000-0000-0000-000000000000", hospital_id=hid, role="admin", full_name="Replay")
    n = 0
    todo = c.execute("""select id, admitted_at, discharged_at from cases cs where import_id=%s and not exists
                        (select 1 from replay_predictions p where p.run_id=%s and p.case_id=cs.id) order by admitted_at limit %s""",
                     (run["import_id"], run["id"], RUN_BATCH)).fetchall()
    for case in todo:
        for cp, at in cursors(c, case).items():
            s = checks.run(c, str(case["id"]), sysuser, STAGE_AT[cp], trigger="replay", as_of=at, persist=False)
            flags = [{"rule_id": r["rule_id"], "level": r["level"], "severity": r.get("severity"),
                      "rupees_at_risk": r.get("rupees_at_risk"), **({"items": r["items"]} if r.get("items") else {})}
                     for r in s["results"] if r["level"] in ("red", "amber")]
            rupees = sum(float(f["rupees_at_risk"] or 0) for f in flags)
            events = [str(e["id"]) for e in c.execute("select id from payer_events where case_id=%s and received_at <= %s",
                                                     (case["id"], at)).fetchall()]
            c.execute("""insert into replay_predictions (run_id, hospital_id, case_id, checkpoint, cursor_at, flags, rupees_at_risk, seen)
                         values (%s,%s,%s,%s,%s,%s,%s,%s) on conflict do nothing""",
                      (run["id"], hid, case["id"], cp, at, Jsonb(flags), rupees, Jsonb({**s.get("_seen", {}), "events": events})))
            n += 1
    left = c.execute("""select count(*) n from cases cs where import_id=%s and not exists
                        (select 1 from replay_predictions p where p.run_id=%s and p.case_id=cs.id)""", (run["import_id"], run["id"])).fetchone()["n"]
    if left:
        jobs.enqueue(c, hospital_id=hid, engine="replay", kind="replay.run_claims", payload={"run_id": str(run["id"])},
                     run_mode="replay", key=f"run:{run['id']}:{left}")
        return {"predictions": n, "left": left}
    # outcome rows for the knowledge loop: each deduction predicted or missed at final filing (latest run wins)
    from . import knowledge
    for p in c.execute("""select case_id, flags from replay_predictions where run_id=%s and checkpoint='final_filed'""", (run["id"],)).fetchall():
        knowledge.record_outcomes(c, str(p["case_id"]), p["flags"], "replay")
    c.execute("update replay_runs set status='done' where id=%s", (run["id"],))
    return {"predictions": n}


# ---------------------------------------------------------------- scoring
def wilson(k: int, n: int, z: float = 1.96) -> list[float] | None:
    if n == 0:
        return None
    p = k / n
    d = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / d
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return [round(max(0, centre - half), 3), round(min(1, centre + half), 3)]


def _labelled_codes(c, hid) -> dict:
    """Reviewer corrections to deduction codes. Read here and nowhere else: engines never see labels."""
    rows = c.execute("""select distinct on (target_ref) target_ref, value from labels
                        where hospital_id=%s and target_type='deduction' order by target_ref, created_at desc""", (hid,)).fetchall()
    return {r["target_ref"]: r["value"] for r in rows}


def score(c, run_id: str, part: str = "holdout", checkpoint: str = "final_filed") -> dict:
    run = c.execute("select * from replay_runs where id=%s", (run_id,)).fetchone()
    ids = run["split"][part]
    fix = _labelled_codes(c, run["hospital_id"])
    preds = {str(p["case_id"]): p for p in c.execute(
        "select case_id, flags from replay_predictions where run_id=%s and checkpoint=%s and case_id::text = any(%s)",
        (run_id, checkpoint, ids)).fetchall()}
    tot_rupees = caught_rupees = 0.0
    tp = fp = fn = 0
    by_code: dict = {}
    q_tp = q_fn = q_fp = 0
    for cid in ids:
        ded = c.execute("select id, amount, reason_code, cause, reason_text from deductions where case_id=%s", (cid,)).fetchall()
        for d in ded:
            lab = fix.get(str(d["id"]))
            if lab:
                d["reason_code"] = lab.get("code", d["reason_code"])
                d["cause"] = lab.get("cause", tracking.CAUSE.get(d["reason_code"], d["cause"]))
        prev = [d for d in ded if d["cause"] == "preventable"]
        flags = (preds.get(cid) or {}).get("flags") or []
        predicted = set().union(*[rule_reasons(f["rule_id"]) for f in flags]) if flags else set()
        money_flags = {f["rule_id"] for f in flags if rule_reasons(f["rule_id"])}
        for d in prev:
            amt = float(d["amount"])
            tot_rupees += amt
            hit = any(explains(f["rule_id"], d["reason_code"], d["reason_text"], f) for f in flags)
            caught_rupees += amt * hit
            b = by_code.setdefault(d["reason_code"], {"deductions": 0, "caught": 0, "rupees": 0.0, "rupees_caught": 0.0})
            b["deductions"] += 1
            b["caught"] += hit
            b["rupees"] += amt
            b["rupees_caught"] += amt * hit
        had = bool(prev)
        flagged = bool(money_flags)
        tp += had and flagged
        fp += flagged and not had
        fn += had and not flagged
        o = c.execute("select queried from claim_outcomes where case_id=%s", (cid,)).fetchone()
        doc_flag = any(f["rule_id"].startswith(("doc.", "clinical.")) for f in flags)
        if o:
            q_tp += o["queried"] and doc_flag
            q_fn += o["queried"] and not doc_flag
            q_fp += doc_flag and not o["queried"]
    return {
        "part": part, "checkpoint": checkpoint, "claims": len(ids),
        "preventable_rupees": round(tot_rupees), "caught_rupees": round(caught_rupees),
        "catch_rate_rupees": round(caught_rupees / tot_rupees, 3) if tot_rupees else None,
        "claim_precision": round(tp / (tp + fp), 3) if tp + fp else None, "claim_precision_ci": wilson(tp, tp + fp),
        "claim_recall": round(tp / (tp + fn), 3) if tp + fn else None, "claim_recall_ci": wilson(tp, tp + fn),
        "counts": {"tp": tp, "fp": fp, "fn": fn},
        "query": {"recall": round(q_tp / (q_tp + q_fn), 3) if q_tp + q_fn else None, "recall_ci": wilson(q_tp, q_tp + q_fn),
                  "precision": round(q_tp / (q_tp + q_fp), 3) if q_tp + q_fp else None, "precision_ci": wilson(q_tp, q_tp + q_fp)},
        "by_reason": {k: {**v, "rupees": round(v["rupees"]), "rupees_caught": round(v["rupees_caught"])} for k, v in sorted(by_code.items())},
        "small_sample": len(ids) < 100,
    }


def _run(c, run_id, user: User) -> dict:
    run = c.execute("select * from replay_runs where id=%s and hospital_id=%s", (run_id, user.hospital_id)).fetchone()
    if not run:
        raise HTTPException(404, "Run not found")
    return run


@router.get("/replay/runs/{run_id}")
def get_run(run_id: str, user: User = Depends(current_user)):
    _staff(user, write=False)
    with tx() as c:
        run = _run(c, run_id, user)
        run["dev"] = score(c, run_id, "dev")
        if run["frozen"]:
            run["holdout"] = run["metrics"]
        return run


@router.post("/replay/runs/{run_id}/freeze")
def freeze(run_id: str, user: User = Depends(current_user)):
    """Freeze, then score the holdout once. The metrics are hashed so the number in a report can be checked."""
    _staff(user)
    with tx() as c:
        run = _run(c, run_id, user)
        if run["frozen"]:
            raise HTTPException(409, "Already frozen")
        if run["status"] != "done":
            raise HTTPException(409, "Run has not finished")
        if run["commit_sha"] != commit_sha() or run["rulebook"] != rulebook():
            raise HTTPException(409, "Code or rules changed since this run; make a new run and freeze that")
        m = {cp: score(c, run_id, "holdout", cp) for cp in ("final_filed", "preauth_filed")}
        blob = json.dumps(m, sort_keys=True, default=str)
        c.execute("update replay_runs set frozen=true, frozen_at=now(), metrics=%s, metrics_sha256=%s where id=%s",
                  (Jsonb(m), hashlib.sha256(blob.encode()).hexdigest(), run_id))
    return {"frozen": True, "metrics": m, "metrics_sha256": hashlib.sha256(blob.encode()).hexdigest()}


@router.get("/replay/runs/{run_id}/predictions")
def predictions(run_id: str, case_id: str | None = None, user: User = Depends(current_user)):
    _staff(user, write=False)
    with tx() as c:
        _run(c, run_id, user)
        return c.execute("""select case_id, checkpoint, cursor_at, flags, rupees_at_risk, seen from replay_predictions
                            where run_id=%s and (%s::uuid is null or case_id=%s::uuid) order by case_id, cursor_at""",
                         (run_id, case_id, case_id)).fetchall()


class LabelIn(BaseModel):
    target_type: str
    target_ref: str
    value: dict


@router.post("/labels")
def add_label(body: LabelIn, user: User = Depends(current_user)):
    if body.target_type not in ("field", "deduction", "link", "bank_match", "flag"):
        raise HTTPException(422, "Unknown label type")
    if body.target_type == "deduction" and body.value.get("code") not in tracking.REASON_CODES:
        raise HTTPException(422, "Deduction labels carry a code from the reason list")
    with tx() as c:
        uid = _uid(c, user)
        if not uid:
            raise HTTPException(403, "Labels need a signed-in person")
        c.execute("""insert into labels (hospital_id, labeller_id, target_type, target_ref, value) values (%s,%s,%s,%s,%s)
                     on conflict (labeller_id, target_type, target_ref) do update set value=excluded.value, created_at=now()""",
                  (user.hospital_id, uid, body.target_type, body.target_ref, Jsonb(body.value)))
    return {"ok": True}


# ---------------------------------------------------------------- report PDF
@router.get("/replay/runs/{run_id}/report.pdf")
def report_pdf(run_id: str, user: User = Depends(current_user)):
    _staff(user, write=False)
    with tx() as c:
        run = _run(c, run_id, user)
        imp = c.execute("select filename, report from imports where id=%s", (run["import_id"],)).fetchone()
        hosp = c.execute("select name from hospitals where id=%s", (user.hospital_id,)).fetchone()
        dev = score(c, run_id, "dev")
        hold = (run["metrics"] or {}).get("final_filed") if run["frozen"] else None
    return Response(render_pdf(hosp["name"], imp, run, dev, hold), media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="replay-{str(run_id)[:8]}.pdf"'})


def _pct(x):
    return "-" if x is None else f"{x * 100:.0f}%"


def _ci(x):
    return "" if not x else f" ({x[0] * 100:.0f}-{x[1] * 100:.0f}%)"


def render_pdf(hospital: str, imp: dict, run: dict, dev: dict, hold: dict | None) -> bytes:
    from fpdf import FPDF
    p = FPDF()
    p.add_page()
    p.set_font("Helvetica", "B", 16)
    p.cell(0, 10, "Replay report", new_x="LMARGIN", new_y="NEXT")
    p.set_font("Helvetica", size=10)
    w = lambda s: p.multi_cell(0, 6, str(s).encode("latin-1", "replace").decode("latin-1"), new_x="LMARGIN", new_y="NEXT")
    w(f"{hospital} - bundle {imp['filename']}")
    w(f"Run {str(run['id'])[:8]}  code {str(run['commit_sha'])[:10]}  rules {run['rulebook']}  "
      f"{'FROZEN ' + run['frozen_at'].strftime('%d %b %Y') if run['frozen'] else 'not frozen (development numbers only)'}")
    s = (imp.get("report") or {}).get("summary", {})
    p.ln(2)
    p.set_font("Helvetica", "B", 12)
    w("What was in the bundle")
    p.set_font("Helvetica", size=10)
    w(f"{s.get('claims')} claims, {s.get('complete')} with a complete outcome, {s.get('conflicts')} with letter/register conflicts, "
      f"{s.get('paid_matched')} matched to a bank credit, {s.get('documents_unlinked')} documents not linked.")
    w(f"Claimed Rs {float(s.get('claimed') or 0):,.0f}; deducted Rs {float(s.get('deducted') or 0):,.0f}, "
      f"of which Rs {float(s.get('preventable_deducted') or 0):,.0f} preventable (the packet could have avoided it).")
    for title, m in (("Held-out claims (frozen, the number to quote)", hold), ("Development claims (rules were tuned on these)", dev)):
        p.ln(2)
        p.set_font("Helvetica", "B", 12)
        w(title)
        p.set_font("Helvetica", size=10)
        if not m:
            w("Not scored yet: freeze the run to score the held-out claims.")
            continue
        w(f"{m['claims']} claims. Preventable deductions Rs {m['preventable_rupees']:,}; the Scrubber flagged the cause of "
          f"Rs {m['caught_rupees']:,} ({_pct(m['catch_rate_rupees'])}) before filing.")
        w(f"Claims flagged that were then cut: {_pct(m['claim_precision'])}{_ci(m['claim_precision_ci'])}. "
          f"Cut claims that were flagged: {_pct(m['claim_recall'])}{_ci(m['claim_recall_ci'])}.")
        w(f"Queries: {_pct(m['query']['recall'])}{_ci(m['query']['recall_ci'])} of queried claims had a document or clinical flag.")
        for code, b in m["by_reason"].items():
            w(f"   {code}: {b['caught']}/{b['deductions']} caught, Rs {b['rupees_caught']:,} of Rs {b['rupees']:,}")
        if m.get("small_sample"):
            w("Fewer than 100 claims: the ranges are wide. Read them, not the point figure.")
    p.ln(2)
    w("Every prediction was made with the time cursor at the checkpoint: the engine saw only documents dated on or before it. "
      "Payer outcomes, settlement letters and bank credits were used only to score.")
    return bytes(p.output())


# ---------------------------------------------------------------- review queue (the internal console)
def _rebuild(c, hid, import_id: str, why: str):
    """Outcomes and the report are rebuilt after any reviewer decision; decisions are kept (overrides, manual links)."""
    jobs.enqueue(c, hospital_id=str(hid), engine="replay", kind="replay.outcomes", payload={"import_id": import_id},
                 run_mode="replay", key=f"rebuild:{import_id}:{datetime.now(timezone.utc).timestamp()}:{why}")


def _own_import(c, import_id, user):
    imp = c.execute("select * from imports where id=%s and hospital_id=%s", (import_id, user.hospital_id)).fetchone()
    if not imp:
        raise HTTPException(404, "Import not found")
    return imp


@router.get("/imports/{import_id}/cases")
def import_cases(import_id: str, user: User = Depends(current_user)):
    _staff(user, write=False)
    with tx() as c:
        _own_import(c, import_id, user)
        return c.execute("""select cs.id, cs.claim_no, pt.full_name as patient, py.name as payer, cs.admitted_at, cs.discharged_at,
                            cs.procedure_id, cs.billed_amount, o.settled, o.deducted, o.received, o.queried, o.complete,
                            jsonb_array_length(coalesce(o.conflicts,'[]')) as conflicts,
                            (select count(*) from documents d where d.case_id=cs.id) as documents,
                            (select count(*) from documents d where d.case_id=cs.id and d.link_confidence='low') as low_links
                            from cases cs join patients pt on pt.id=cs.patient_id left join payers py on py.id=cs.payer_id
                            left join claim_outcomes o on o.case_id=cs.id where cs.import_id=%s order by cs.admitted_at""",
                         (import_id,)).fetchall()


@router.get("/imports/{import_id}/review")
def review(import_id: str, user: User = Depends(current_user)):
    """Everything in this import a person must decide: documents not linked (or linked only by name and date),
    outcome conflicts, bank credits nobody matched, deductions the rules couldn't code."""
    _staff(user, write=False)
    with tx() as c:
        _own_import(c, import_id, user)
        cases = c.execute("""select cs.id, cs.claim_no, pt.full_name as patient, (cs.admitted_at at time zone 'Asia/Kolkata')::date as doa,
                             py.name as payer, o.settled, o.tds, o.settled_on from cases cs join patients pt on pt.id=cs.patient_id
                             left join payers py on py.id=cs.payer_id left join claim_outcomes o on o.case_id=cs.id
                             where cs.import_id=%s""", (import_id,)).fetchall()
        docs = c.execute("""select d.id, d.source_ref, d.doc_type, d.link_method, d.link_confidence, d.case_id, d.effective_at,
                            left(string_agg(p.text, E'\\n' order by p.page), 600) as preview
                            from documents d join document_pages p on p.document_id=d.id
                            where d.import_id=%s and (d.case_id is null or d.link_confidence='low') group by d.id order by d.source_ref""",
                         (import_id,)).fetchall()
        for d in docs:
            ids = identifiers(d.pop("preview") or "")
            d["read"] = {k: str(v) for k, v in ids.items() if k != "printed"}
            name = _pname(ids.get("patient_name"))
            d["candidates"] = sorted(
                ({"case_id": x["id"], "claim_no": x["claim_no"], "patient": x["patient"], "doa": x["doa"],
                  "score": round(jaro_winkler(_pname(x["patient"]), name), 3) if name else 0} for x in cases),
                key=lambda x: (-(x["doa"] == ids.get("doa")), -x["score"]))[:5]
        conflicts = c.execute("""select cs.id as case_id, cs.claim_no, o.conflicts from claim_outcomes o join cases cs on cs.id=o.case_id
                                 where cs.import_id=%s and jsonb_array_length(o.conflicts) > 0""", (import_id,)).fetchall()
        credits = c.execute("""select b.id, b.txn_date, b.narration, b.reference, b.amount, b.utr from bank_transactions b
                               where b.hospital_id=%s and not exists (select 1 from payments p where p.bank_txn_id=b.id
                                     and p.status in ('matched','disputed')) order by b.txn_date""", (user.hospital_id,)).fetchall()
        open_cases = [x for x in cases if x["settled"] is not None and not c.execute(
            "select 1 from payments where case_id=%s and status='matched'", (x["id"],)).fetchone()]
        for cr in credits:
            cr["candidates"] = sorted(
                ({"case_id": x["id"], "claim_no": x["claim_no"], "payer": x["payer"], "net": x["settled"] - (x["tds"] or 0),
                  "settled_on": x["settled_on"]} for x in open_cases),
                key=lambda x: abs(float(x["net"]) - float(cr["amount"])))[:5]
        deds = c.execute("""select d.id, cs.claim_no, d.amount, d.reason_text, d.reason_code, d.reason_method, d.cause from deductions d
                            join cases cs on cs.id=d.case_id where cs.import_id=%s and (d.reason_code='OTHER' or d.reason_method='model')
                            and not exists (select 1 from labels l where l.target_type='deduction' and l.target_ref=d.id::text)
                            order by d.amount desc""", (import_id,)).fetchall()
    return {"documents": docs, "conflicts": conflicts, "credits": credits, "deductions": deds,
            "counts": {"documents": sum(d["case_id"] is None for d in docs), "low_links": sum(d["case_id"] is not None for d in docs),
                       "conflicts": len(conflicts), "credits": len(credits), "deductions": len(deds)},
            "reason_codes": tracking.REASON_CODES}


class LinkIn(BaseModel):
    case_id: str | None          # null = not part of any claim in this import


@router.post("/imports/{import_id}/documents/{doc_id}/link")
def link_by_hand(import_id: str, doc_id: str, body: LinkIn, user: User = Depends(current_user)):
    _staff(user, write=False)
    with tx() as c:
        _own_import(c, import_id, user)
        d = c.execute("select id, source_ref from documents where id=%s and import_id=%s", (doc_id, import_id)).fetchone()
        if not d:
            raise HTTPException(404, "Document not in this import")
        if body.case_id and not c.execute("select 1 from cases where id=%s and import_id=%s", (body.case_id, import_id)).fetchone():
            raise HTTPException(422, "That claim is not in this import")
        c.execute("update documents set case_id=%s, link_method='manual', link_confidence=%s where id=%s",
                  (body.case_id, "high" if body.case_id else None, doc_id))
        c.execute("update extracted_fields set case_id=%s where document_id=%s", (body.case_id, doc_id))
        c.execute("update tasks set status='done', done_at=now() where import_id=%s and title=%s and status='open'",
                  (import_id, f"Link document {d['source_ref']} to a claim"[:200]))
        if body.case_id:
            c.execute("delete from bill_lines where case_id=%s", (body.case_id,))
            _hydrate(c, body.case_id, {})
        _rebuild(c, user.hospital_id, import_id, "link")
    return {"ok": True}


class ResolveIn(BaseModel):
    field: str
    value: str


@router.post("/imports/{import_id}/cases/{case_id}/resolve")
def resolve_conflict(import_id: str, case_id: str, body: ResolveIn, user: User = Depends(current_user)):
    if body.field not in ("claimed", "settled", "tds", "utr", "settled_on"):
        raise HTTPException(422, "Unknown outcome field")
    if body.field == "settled_on" and not tracking.parse_date(body.value):
        raise HTTPException(422, "Date as dd/mm/yyyy")
    if body.field in ("claimed", "settled", "tds") and tracking.money(body.value) is None:
        raise HTTPException(422, "Amount in rupees")
    _staff(user, write=False)
    with tx() as c:
        _own_import(c, import_id, user)
        if not c.execute("select 1 from claim_outcomes o join cases cs on cs.id=o.case_id where o.case_id=%s and cs.import_id=%s",
                         (case_id, import_id)).fetchone():
            raise HTTPException(404, "Claim not in this import")
        c.execute("update claim_outcomes set overrides = overrides || jsonb_build_object(%s::text, %s::text) where case_id=%s",
                  (body.field, body.value.strip(), case_id))
        c.execute("update tasks set status='done', done_at=now() where case_id=%s and title like 'Outcome conflict%%' and status='open'", (case_id,))
        _rebuild(c, user.hospital_id, import_id, "resolve")
    return {"ok": True}


class MatchIn(BaseModel):
    case_ids: list[str] = []
    ignore: bool = False         # not a claim payment (interest, refund...)
    note: str = ""


@router.post("/imports/{import_id}/credits/{txn_id}/match")
def match_by_hand(import_id: str, txn_id: str, body: MatchIn, user: User = Depends(current_user)):
    _staff(user, write=False)
    with tx() as c:
        _own_import(c, import_id, user)
        cr = c.execute("select * from bank_transactions where id=%s and hospital_id=%s", (txn_id, user.hospital_id)).fetchone()
        if not cr:
            raise HTTPException(404, "Credit not found")
        if c.execute("select 1 from payments where bank_txn_id=%s and status in ('matched','disputed')", (txn_id,)).fetchone():
            raise HTTPException(409, "Already decided")
        c.execute("delete from payments where bank_txn_id=%s and status='unmatched'", (txn_id,))
        if body.ignore:
            c.execute("insert into payments (hospital_id, bank_txn_id, amount, utr, status, match_method) values (%s,%s,%s,%s,'disputed','manual')",
                      (user.hospital_id, txn_id, cr["amount"], cr["utr"]))
        else:
            if not body.case_ids:
                raise HTTPException(422, "Pick the claims this credit paid, or mark it not a claim payment")
            rows = c.execute("""select cs.id, o.settled - coalesce(o.tds,0) as net, o.tds from cases cs join claim_outcomes o on o.case_id=cs.id
                                where cs.id = any(%s::uuid[]) and cs.import_id=%s""", (body.case_ids, import_id)).fetchall()
            if len(rows) != len(body.case_ids) or any(r["net"] is None for r in rows):
                raise HTTPException(422, "Every claim must be in this import and have a settled amount")
            total = sum(Decimal(r["net"]) for r in rows)
            if abs(total - Decimal(cr["amount"])) > len(rows):
                raise HTTPException(422, f"Claims add up to Rs {total:,.0f}; the credit is Rs {cr['amount']:,.0f}")
            for r in rows:
                amt = cr["amount"] if len(rows) == 1 else r["net"]
                c.execute("""insert into payments (hospital_id, case_id, bank_txn_id, amount, tds, utr, match_method, match_score, status)
                             values (%s,%s,%s,%s,%s,%s,'manual',1,'matched')""", (user.hospital_id, r["id"], txn_id, amt, r["tds"], cr["utr"]))
        _rebuild(c, user.hospital_id, import_id, "match")
    return {"ok": True}


@router.get("/replay/runs")
def list_runs(import_id: str | None = None, user: User = Depends(current_user)):
    _staff(user, write=False)
    with tx() as c:
        return c.execute("""select r.id, r.import_id, i.filename, r.status, r.frozen, r.frozen_at, r.commit_sha, r.rulebook, r.created_at,
                            jsonb_array_length(r.split->'dev') as dev, jsonb_array_length(r.split->'holdout') as holdout,
                            (select count(distinct case_id) from replay_predictions p where p.run_id=r.id) as claims_done,
                            r.metrics->'final_filed'->'catch_rate_rupees' as holdout_catch
                            from replay_runs r join imports i on i.id=r.import_id
                            where r.hospital_id=%s and (%s::uuid is null or r.import_id=%s::uuid) order by r.created_at desc""",
                         (user.hospital_id, import_id, import_id)).fetchall()


# ---------------------------------------------------------------- blind labelling (reading accuracy)
LABEL_FIELDS = ("patient_name", "admission_date", "discharge_date", "diagnosis", "icd10", "policy_number", "total_amount", "uhid")


@router.get("/labelling/next")
def label_next(import_id: str, user: User = Depends(current_user)):
    """The next field for this person to read off the page themselves. The engine's value is NOT sent: a labeller who
    sees the machine's answer tends to agree with it. Revealed only after the label is saved."""
    _staff(user, write=False)
    with tx() as c:
        uid = _uid(c, user)
        if not uid:
            raise HTTPException(403, "Labels need a signed-in person")
        f = c.execute("""select f.id, f.name, f.page, f.document_id, d.doc_type, d.filename, d.mime, p.text as page_text
                         from extracted_fields f join documents d on d.id=f.document_id
                         join document_pages p on p.document_id=d.id and p.page=f.page
                         where d.import_id=%s and f.name = any(%s)
                           and not exists (select 1 from labels l where l.labeller_id=%s and l.target_type='field' and l.target_ref=f.id::text)
                         order by md5(f.id::text) limit 1""", (import_id, list(LABEL_FIELDS), uid)).fetchone()
        done = c.execute("""select count(*) n from labels l join extracted_fields f on f.id::text=l.target_ref join documents d on d.id=f.document_id
                            where l.labeller_id=%s and l.target_type='field' and d.import_id=%s""", (uid, import_id)).fetchone()["n"]
    return {"field": f, "done": done}


@router.get("/labelling/reveal/{field_id}")
def label_reveal(field_id: str, user: User = Depends(current_user)):
    """After the label is saved: what the engine read, and whether they agree."""
    _staff(user, write=False)
    with tx() as c:
        uid = _uid(c, user)
        lab = c.execute("select value from labels where labeller_id=%s and target_type='field' and target_ref=%s", (uid, field_id)).fetchone()
        if not lab:
            raise HTTPException(409, "Save your reading first")
        f = c.execute("""select f.name, f.value, f.bbox from extracted_fields f join documents d on d.id=f.document_id
                         where f.id=%s and d.hospital_id=%s""", (field_id, user.hospital_id)).fetchone()
    if not f:
        raise HTTPException(404, "Field not found")
    return {"engine": f["value"], "bbox": f["bbox"], "yours": lab["value"].get("value"), "agree": _same(f["name"], f["value"], lab["value"].get("value"))}


def _same(name: str, a: str | None, b: str | None) -> bool:
    from .reader import normalise
    n = lambda v: re.sub(r"\s+", " ", normalise(name, v or "")).strip().lower()
    return n(a) == n(b)


@router.get("/labelling/accuracy")
def label_accuracy(import_id: str, user: User = Depends(current_user)):
    """Reading accuracy per field from blind labels (a scorer: reads labels, never feeds an engine)."""
    _staff(user, write=False)
    with tx() as c:
        rows = c.execute("""select f.name, f.value, l.value as label from labels l join extracted_fields f on f.id::text=l.target_ref
                            join documents d on d.id=f.document_id
                            where l.target_type='field' and d.import_id=%s and d.hospital_id=%s""", (import_id, user.hospital_id)).fetchall()
    out: dict = {}
    for r in rows:
        b = out.setdefault(r["name"], {"labelled": 0, "agree": 0})
        b["labelled"] += 1
        b["agree"] += _same(r["name"], r["value"], (r["label"] or {}).get("value"))
    return {k: {**v, "accuracy": round(v["agree"] / v["labelled"], 3), "ci": wilson(v["agree"], v["labelled"])} for k, v in sorted(out.items())}
