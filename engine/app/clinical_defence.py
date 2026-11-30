"""Engine 3, Layer 2: clinical defence. Four fixed questions a payer's medical officer asks, answered by
the largest model from the record only, with quotes. Every quote is checked against the documents: a
quote that isn't in the record is dropped, and an answer left with no verified quote can't be
"supported". Weak answers become amber clinical flags that the treating doctor clears.

The model never changes the record. The question wording is a draft for clinical review (QUESTIONS_VERSION).
"""
from __future__ import annotations

import re

from fastapi import APIRouter, Depends, HTTPException
from psycopg.types.json import Jsonb

from . import gateway as gw
from .auth import User, current_user
from .db import tx

QUESTIONS_VERSION = "cd-draft-2026.11 (pending clinical review)"
QUESTIONS = [
    ("q1", "Is in-patient admission medically necessary, rather than OPD or day care?"),
    ("q2", "Does the documented diagnosis support the treatment or procedure billed?"),
    ("q3", "Is the length of stay, and any ICU days, justified by the documented course?"),
    ("q4", "Are the investigations that establish the diagnosis present and consistent with it?"),
]
VERDICTS = ["supported", "weak", "not_supported", "not_applicable"]
MAX_CHARS = 40000

SCHEMA = {"type": "object", "properties": {"answers": {"type": "array", "items": {
    "type": "object", "properties": {
        "id": {"type": "string", "enum": [q for q, _ in QUESTIONS]},
        "verdict": {"type": "string", "enum": VERDICTS},
        "evidence": {"type": "array", "items": {"type": "object", "properties": {
            "quote": {"type": "string"}, "document": {"type": "integer"}}, "required": ["quote", "document"]}},
        "gap": {"type": "string"},
    }, "required": ["id", "verdict", "evidence", "gap"]}}}, "required": ["answers"]}

SYSTEM = ("You are a hospital's clinical reviewer preparing a claim for an Indian health insurer's medical officer. "
          "Answer each question only from the record given. For every answer quote the exact words from the record "
          "that support it, with the document number. If the record does not support it, say 'weak' or "
          "'not_supported' and write in `gap` what is missing. Never invent findings. Do not suggest changing "
          "clinical facts; only say what evidence is or isn't there.")


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s.%/]", " ", s.lower())).strip()


def verify(answers: list[dict], docs: list[dict]) -> list[dict]:
    """Keep only quotes found in the cited document (or anywhere in the record); downgrade unsupported answers."""
    texts = {i + 1: _norm(d.get("text") or "") for i, d in enumerate(docs)}
    whole = " ".join(texts.values())
    by_id = {a.get("id"): a for a in answers if a.get("id")}
    out = []
    for qid, question in QUESTIONS:
        a = by_id.get(qid) or {"verdict": "weak", "evidence": [], "gap": "No answer returned"}
        ev = []
        for e in a.get("evidence") or []:
            q = _norm(str(e.get("quote", "")))
            if len(q) < 4:
                continue
            n = e.get("document")
            found_in = n if isinstance(n, int) and q in texts.get(n, "") else next((k for k, t in texts.items() if q in t), None)
            ev.append({"quote": e.get("quote", ""), "document": found_in,
                       "document_id": str(docs[found_in - 1]["id"]) if found_in else None, "verified": bool(found_in)})
        verified = [e for e in ev if e["verified"]]
        verdict = a.get("verdict") if a.get("verdict") in VERDICTS else "weak"
        gap = a.get("gap") or ""
        if verdict == "supported" and not verified:
            verdict, gap = "weak", (gap + " " if gap else "") + "No quote could be found in the record."
        out.append({"id": qid, "question": question, "verdict": verdict, "evidence": verified,
                    "dropped_quotes": len(ev) - len(verified), "gap": gap.strip()})
    return out


def overall(answers: list[dict]) -> str:
    vs = {a["verdict"] for a in answers}
    return "not_supported" if "not_supported" in vs else "weak" if "weak" in vs else "supported"


def prompt(case: dict, docs: list[dict], fields: list[dict]) -> str:
    facts = [f"Provisional diagnosis: {case.get('provisional_dx') or '-'}", f"ICD-10: {case.get('icd10') or '-'}",
             f"Procedure: {case.get('procedure_id') or '-'}", f"Admitted: {case.get('admitted_at') or '-'}",
             f"Discharged: {case.get('discharged_at') or 'not yet'}"]
    facts += [f"{f['name'].replace('_', ' ')}: {f['value']}" for f in fields if f.get("confirmed")]
    parts = ["CASE FACTS\n" + "\n".join(facts), "QUESTIONS\n" + "\n".join(f"{q}: {t}" for q, t in QUESTIONS), "RECORD"]
    used = 0
    for i, d in enumerate(docs, start=1):
        t = (d.get("text") or "").strip()
        room = MAX_CHARS - used
        if room <= 200:
            parts.append(f"[document {i}: {d.get('doc_type')} - left out, record too long]")
            continue
        t = t[:room]
        used += len(t)
        parts.append(f"--- document {i}: {d.get('doc_type')} ({d.get('filename')}) ---\n{t}")
    return "\n\n".join(parts)


def run(case_id: str, user: User) -> dict:
    with tx() as c:
        case = c.execute("select * from cases where id=%s and hospital_id=%s", (case_id, user.hospital_id)).fetchone()
        if not case:
            raise HTTPException(404, "Case not found")
        docs = c.execute("""select d.id, d.doc_type, d.filename, coalesce(string_agg(p.text, E'\\n' order by p.page), '') as text
                            from documents d left join document_pages p on p.document_id=d.id
                            where d.case_id=%s group by d.id order by min(d.created_at)""", (case_id,)).fetchall()
        fields = c.execute("select name, value, confirmed from extracted_fields where case_id=%s", (case_id,)).fetchall()
        ver = c.execute("select version, hash from claim_versions where case_id=%s order by version desc limit 1",
                        (case_id,)).fetchone()
    if not docs:
        raise HTTPException(422, {"code": "no_documents", "message": "Upload the clinical documents first"})
    status, error, answers, model = "error", None, [], gw.model_for(gw.PURPOSES["clinical_defence"].tier)
    try:
        res = gw.call("clinical_defence", prompt(case, docs, fields), schema=SCHEMA, system=SYSTEM,
                      hospital_id=user.hospital_id, case_id=case_id, actor_id=user.id)
        answers = verify((res.data or {}).get("answers") or [], docs)
        status, model = overall(answers), res.model
    except gw.GatewayError as e:
        error = f"{e.code}: {e}"[:300]
    with tx() as c:
        row = c.execute("""insert into clinical_defence_runs (hospital_id, case_id, version, version_hash, model, questions_ver,
                           answers, status, error, run_by) values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) returning *""",
                        (user.hospital_id, case_id, ver["version"] if ver else None, ver["hash"] if ver else None, model,
                         QUESTIONS_VERSION, Jsonb(answers), status, error, user.id)).fetchone()
    if status == "error":
        raise HTTPException(502, {"code": "model_unavailable", "message": f"Clinical defence could not run ({error})"})
    return row


def as_flags(run_row: dict | None, current_hash: str | None) -> list[dict]:
    """Scrubber results from the latest clinical-defence run. Weak or unsupported answers are amber clinical flags."""
    if not run_row or run_row["status"] == "error":
        return []
    stale = bool(current_hash and run_row.get("version_hash") and run_row["version_hash"] != current_hash)
    out = []
    for a in run_row["answers"]:
        if a["verdict"] == "not_applicable":
            continue
        ok = a["verdict"] == "supported"
        detail = a["gap"] if not ok else "; ".join(f"“{e['quote']}”" for e in a["evidence"][:2])
        if stale:
            detail = (detail + " " if detail else "") + f"(Answered on claim version {run_row['version']}; the claim has changed since. Run it again.)"
        out.append({"rule_id": f"defence.{a['id']}", "level": "green" if ok else "amber",
                    "title": f"{a['question']} {'Supported' if ok else 'Not supported' if a['verdict'] == 'not_supported' else 'Weak'}",
                    "detail": detail, "source": f"Clinical defence {QUESTIONS_VERSION}, {run_row['model']}",
                    "fix": "" if ok else "Treating doctor adds the missing evidence to the record, or notes why it isn't needed",
                    "clinical": True, "evidence": [{"document_id": e["document_id"], "quote": e["quote"]} for e in a["evidence"]]})
    return out


router = APIRouter(tags=["clinical defence"])


@router.post("/cases/{case_id}/clinical-defence")
def run_defence(case_id: str, user: User = Depends(current_user)):
    if user.role not in ("desk", "doctor", "admin", "owner"):
        raise HTTPException(403, "Your role cannot run clinical defence")
    return run(case_id, user)


@router.get("/cases/{case_id}/clinical-defence")
def latest_defence(case_id: str, user: User = Depends(current_user)):
    with tx() as c:
        if not c.execute("select 1 from cases where id=%s and hospital_id=%s", (case_id, user.hospital_id)).fetchone():
            raise HTTPException(404, "Case not found")
        row = c.execute("select * from clinical_defence_runs where case_id=%s order by id desc limit 1", (case_id,)).fetchone()
    return {"run": row, "questions": [{"id": q, "question": t} for q, t in QUESTIONS], "questions_version": QUESTIONS_VERSION}
