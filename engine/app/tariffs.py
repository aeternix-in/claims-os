"""The hospital's agreed tariff with a payer (MoU): item rates and package rates, uploaded as CSV.

Every hospital's tariff sheet looks different, so columns are mapped like the Replay register: a guess from the
header, else the uploader says which column is which. An upload is checked first (dry run: rows read, rows
refused and why, how many bill lines it would price), then saved with an effective date. A new upload supersedes
the previous one for that payer; the old rows stay for claims admitted before the new date.

What it changes: bill lines of open claims with that payer get the MoU rate (`mou_rate`) when the line matches a
tariff item (same code, the same description, or nearly the same words in the same category), so the
"charged above MoU" check and the adjudicator use it; package rates go into the payer's rules (`package_rates`
by procedure), so a packaged procedure is adjudicated at the package rate.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from datetime import date

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from psycopg.types.json import Jsonb

from .adjudicate import ROOM_LABEL
from .auth import User, current_user
from .db import tx

router = APIRouter(tags=["tariffs"])
CATEGORIES = {"room", "icu", "ot", "surgeon", "anaesthesia", "consult", "procedure", "investigations", "pharmacy", "consumables",
              "implants", "misc", "nonpayable"}
CANON = {
    "kind": ["type", "kind", "item type", "tariff type"],
    "code": ["code", "item code", "service code", "tariff code", "package code"],
    "description": ["description", "item", "service", "service name", "item name", "particulars", "package name", "name"],
    "category": ["category", "head", "service head", "department", "group"],
    "rate": ["rate", "amount", "price", "tariff", "agreed rate", "mou rate", "package rate", "rate (rs)", "rate rs"],
    "procedure_id": ["procedure", "procedure id", "surgery", "package for"],
    "room_category": ["room category", "room", "ward", "room type"],
}
OPEN_STAGES = ("closed", "settled", "paid", "rejected")
CAT_WORDS = {"room": r"room|ward|bed", "icu": r"\bicu\b|intensive", "ot": r"\bot\b|theatre|theater", "surgeon": r"surgeon",
             "anaesthesia": r"anaesth|anesth", "consult": r"consult|visit", "investigations": r"lab|investig|radiol|x-?ray|usg|scan|ct|mri",
             "pharmacy": r"pharm|medicine|drug", "consumables": r"consumable|disposable", "implants": r"implant|stent|iol|lens",
             "procedure": r"procedure"}


def _h(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9() ]", " ", s.lower())).strip()


def guess(header: list[str]) -> dict:
    norm = {_h(h): h for h in header}
    out = {}
    for k, names in CANON.items():
        for n in names:
            if n in norm and norm[n] not in out.values():
                out[k] = norm[n]
                break
    return out


def norm_desc(s: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", (s or "").lower()))


def parse(data: bytes, columns: dict | None) -> tuple[list[dict], list[str], dict, list[str]]:
    """(rows, refused, mapping, header)."""
    rows = list(csv.reader(io.StringIO(data.decode("utf-8-sig", errors="replace"))))
    if not rows:
        raise HTTPException(422, "Empty file")
    header = rows[0]
    m = columns or guess(header)
    if not {"description", "rate"} <= set(m):
        raise HTTPException(422, {"code": "mapping", "message": "Say which columns hold the description and the rate",
                                  "columns": header, "guess": m, "canonical": list(CANON)})
    bad = [v for v in m.values() if v not in header]
    if bad:
        raise HTTPException(422, f"Columns not in the file: {bad}")
    idx = {h: i for i, h in enumerate(header)}
    out, refused = [], []
    for n, r in enumerate(rows[1:], start=2):
        get = lambda k: (r[idx[m[k]]].strip() if k in m and idx[m[k]] < len(r) else "")
        if not any(x.strip() for x in r):
            continue
        desc, raw_rate = get("description"), get("rate")
        try:
            rate = float(re.sub(r"[^\d.]", "", raw_rate)) if raw_rate else None
        except ValueError:
            rate = None
        if not desc or rate is None or rate <= 0:
            refused.append(f"row {n}: needs a description and a rate above zero")
            continue
        kind = "package" if re.search(r"pack", get("kind").lower()) or (get("procedure_id") and not get("category")) else "item"
        cat = get("category").lower().strip()
        if cat and cat not in CATEGORIES:
            cat = next((k for k, rx in CAT_WORDS.items() if re.search(rx, cat)), "misc")
        if kind == "item" and not cat:
            cat = next((k for k, rx in CAT_WORDS.items() if re.search(rx, desc.lower())), None)
        room = get("room_category").lower() or None
        if room:
            room = next((k for k, v in ROOM_LABEL.items() if k in room or v.lower() in room), None)
        proc = get("procedure_id").lower().replace(" ", "") or None
        if kind == "package" and not proc:
            refused.append(f"row {n}: a package needs the procedure it covers")
            continue
        out.append({"kind": kind, "code": get("code") or None, "description": desc, "category": cat, "rate": rate,
                    "procedure_id": proc, "room_category": room})
    return out, refused, m, header


def match_line(line: dict, items: list[dict]) -> dict | None:
    """Same code, then the same description, then nearly the same words (Jaccard >= 0.8) in the same category."""
    d = norm_desc(line["description"])
    its = [i for i in items if i["kind"] == "item"]
    for i in its:
        if i["code"] and re.search(rf"\b{re.escape(i['code'].lower())}\b", line["description"].lower()):
            return i
    for i in its:
        if norm_desc(i["description"]) == d:
            return i
    a = set(d.split())
    best, score = None, 0.0
    for i in its:
        if i["category"] and i["category"] != line["category"]:
            continue
        b = set(norm_desc(i["description"]).split())
        j = len(a & b) / len(a | b) if a | b else 0
        if j > score:
            best, score = i, j
    return best if score >= 0.8 else None


def _payer(c, payer_id, user) -> dict:
    p = c.execute("select id, name, rules from payers where id=%s and hospital_id=%s", (payer_id, user.hospital_id)).fetchone()
    if not p:
        raise HTTPException(404, "Payer not found")
    return p


@router.post("/payers/{payer_id}/tariff")
async def upload(payer_id: str, file: UploadFile = File(...), effective_from: date = Form(...), columns: str | None = Form(None),
                 dry_run: bool = Form(True), user: User = Depends(current_user)):
    if user.role not in ("owner", "admin", "accounts"):
        raise HTTPException(403, "Owner, admin or accounts uploads tariffs")
    data = await file.read()
    m = json.loads(columns) if columns else None
    rows, refused, mapping, header = parse(data, m)
    with tx() as c:
        p = _payer(c, payer_id, user)
        lines = c.execute("""select l.id, l.description, l.category, l.rate, l.mou_rate, cs.stage::text as stage from bill_lines l
                             join cases cs on cs.id=l.case_id where cs.payer_id=%s and cs.hospital_id=%s""", (payer_id, user.hospital_id)).fetchall()
        matched = [(l, match_line(l, rows)) for l in lines]
        matched = [(l, i) for l, i in matched if i]
        above = [(l, i) for l, i in matched if float(l["rate"]) > i["rate"]]
        preview = {"rows": len(rows), "items": sum(r["kind"] == "item" for r in rows), "packages": sum(r["kind"] == "package" for r in rows),
                   "refused": refused, "mapping": mapping, "columns": header,
                   "bill_lines_matched": len(matched), "open_lines_to_price": sum(l["stage"] not in OPEN_STAGES for l, _ in matched),
                   "lines_above_tariff": len(above),
                   "examples": [{"line": l["description"], "billed": float(l["rate"]), "tariff": i["description"], "rate": i["rate"]}
                                for l, i in (above or matched)[:8]]}
        if dry_run:
            return preview
        if not rows:
            raise HTTPException(422, "Nothing to save")
        sha = hashlib.sha256(data).hexdigest()
        c.execute("update tariff_uploads set status='superseded' where payer_id=%s and status='active'", (payer_id,))
        up = c.execute("""insert into tariff_uploads (hospital_id, payer_id, filename, sha256, effective_from, columns, rows, created_by)
                          values (%s,%s,%s,%s,%s,%s,%s,%s) returning id""",
                       (user.hospital_id, payer_id, file.filename or "tariff.csv", sha, effective_from, Jsonb(mapping), len(rows),
                        user.id if c.execute("select 1 from auth.users where id=%s", (user.id,)).fetchone() else None)).fetchone()
        for r in rows:
            c.execute("""insert into tariff_items (hospital_id, payer_id, upload_id, kind, code, description, category, procedure_id, rate,
                         room_category, effective_from) values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                      (user.hospital_id, payer_id, up["id"], r["kind"], r["code"], r["description"], r["category"], r["procedure_id"],
                       r["rate"], r["room_category"], effective_from))
        pkgs = {r["procedure_id"]: r["rate"] for r in rows if r["kind"] == "package"}
        rules = dict(p["rules"] or {})
        if pkgs:
            rules["package_rates"] = {**(rules.get("package_rates") or {}), **pkgs}
        rules["tariff_upload_id"] = str(up["id"])
        c.execute("update payers set rules=%s where id=%s", (Jsonb(rules), payer_id))
        priced = apply(c, payer_id, user.hospital_id)
    return {**preview, "saved": True, "upload_id": str(up["id"]), "open_lines_priced": priced}


def items_for(c, payer_id, on: date | None) -> list[dict]:
    """The tariff in force on a date: the latest upload effective on or before it."""
    up = c.execute("""select id from tariff_uploads where payer_id=%s and effective_from <= coalesce(%s, current_date)
                      order by effective_from desc, created_at desc limit 1""", (payer_id, on)).fetchone()
    return c.execute("select * from tariff_items where upload_id=%s", (up["id"],)).fetchall() if up else []


def apply(c, payer_id, hospital_id) -> int:
    """Price the bill lines of open claims with this payer from the tariff in force at their admission."""
    n = 0
    for cs in c.execute("""select id, admitted_at from cases where payer_id=%s and hospital_id=%s and stage::text <> all(%s)""",
                        (payer_id, hospital_id, list(OPEN_STAGES))).fetchall():
        its = [dict(i) for i in items_for(c, payer_id, cs["admitted_at"].date())]
        for i in its:
            i["rate"] = float(i["rate"])
        for l in c.execute("select id, description, category from bill_lines where case_id=%s", (cs["id"],)).fetchall():
            i = match_line(l, its)
            if i:
                c.execute("update bill_lines set mou_rate=%s where id=%s", (i["rate"], l["id"]))
                n += 1
    return n


@router.get("/payers/{payer_id}/tariff")
def current(payer_id: str, user: User = Depends(current_user)):
    with tx() as c:
        _payer(c, payer_id, user)
        ups = c.execute("""select id, filename, effective_from, rows, status, created_at from tariff_uploads where payer_id=%s
                           order by effective_from desc, created_at desc""", (payer_id,)).fetchall()
        items = items_for(c, payer_id, None)
    return {"uploads": ups, "items": items}


@router.get("/payers")
def payers(user: User = Depends(current_user)):
    """The hospital's payers with their tariff status, clocks and own rules (for the console)."""
    with tx() as c:
        return c.execute("""select p.id, p.name, p.kind, p.via_tpa, p.rules->'clocks' as clocks,
                            jsonb_array_length(coalesce(p.rules->'scrubber_rules','[]')) as own_rules,
                            (select json_build_object('filename', u.filename, 'effective_from', u.effective_from, 'rows', u.rows)
                             from tariff_uploads u where u.payer_id=p.id and u.status='active' limit 1) as tariff
                            from payers p where p.hospital_id=%s order by p.name""", (user.hospital_id,)).fetchall()
