"""Run the pre-flight scrubber, clear ambers, and gate submissions."""
from fastapi import APIRouter, Depends, HTTPException
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field

from . import adjudicate as adj
from . import scrubber, preflight, clinical_defence
from .auth import User, current_user
from .billing import _context, _f
from .db import tx

router = APIRouter(tags=["checks"])


def stage_for(case_stage: str) -> str:
    if case_stage in ("admitted", "preauth", "preauth_pending", "preauth_query", "denied"):
        return "preauth"
    if case_stage in ("in_treatment", "discharge", "discharge_pending", "discharge_query"):
        return "discharge"
    return "claim"


def run(c, case_id: str, user: User, stage: str, trigger: str = "manual", as_of=None, persist: bool = True) -> dict:
    """Run the Scrubber. With as_of (Replay's time cursor) the engine sees only what existed then: documents whose
    effective date is on or before the cursor, fields read from them, bill lines from those bills, case dates that
    had happened; no clinical-defence run, no clearances, nothing written. The cursor is the only door to the
    past: Replay never passes anything else."""
    row, policy, rules, hospital = _context(c, case_id, user.hospital_id)
    vis = "" if as_of is None else " and d.effective_at <= %(as_of)s"
    p = {"case": case_id, "as_of": as_of}
    if as_of is None:
        lines = c.execute("select * from bill_lines where case_id=%(case)s order by position", p).fetchall()
    else:
        lines = c.execute("""select l.* from bill_lines l join documents d on d.id = l.document_id
                             where l.case_id=%(case)s and d.effective_at <= %(as_of)s order by l.position""", p).fetchall()
        row = dict(row)
        for k in ("admitted_at", "discharged_at"):
            if row.get(k) and row[k] > as_of:
                row[k] = None
        row["settled_amount"] = None
        row["received_amount"] = None
    audit = None
    if lines:
        bill = [adj.BillLine(l["category"], l["description"], _f(l["qty"]), _f(l["rate"]), _f(l["mou_rate"]), l["to_payer"])
                for l in lines]
        audit = adj.adjudicate(bill, policy, rules, hospital, row["procedure_id"], row["room_category"],
                               _f(row["approved_amount"]) or 0)
        audit["_categories"] = [l["category"] for l in lines]
        audit["_icu_days"] = sum(_f(l["qty"]) for l in lines if l["category"] == "icu")
    docs = c.execute(f"""select d.id, d.doc_type, d.filename, coalesce(string_agg(p.text, E'\\n' order by p.page), '') as text
                        from documents d left join document_pages p on p.document_id=d.id
                        where d.case_id=%(case)s{vis} group by d.id""", p).fetchall()
    fields = c.execute(f"""select f.id, f.document_id, f.name, f.value, f.page, f.confirmed, f.snippet from extracted_fields f
                           join documents d on d.id = f.document_id where f.case_id=%(case)s{vis}""", p).fetchall()
    payer = c.execute("select kind, rules from payers where id=%s", (row["payer_id"],)).fetchone()
    patient = c.execute("select full_name from patients where id=%s", (row["patient_id"],)).fetchone()
    results = scrubber.run_checks(stage, row, payer["kind"] if payer else "insurer", docs, fields, audit,
                                  (payer or {}).get("rules") or {}, patient["full_name"],
                                  today=as_of.date() if as_of is not None else None,
                                  checklist=row.get("ui_checklist"))
    from . import rules_engine
    hs = row.get("hospital_settings") or {}
    layer = rules_engine.layers((payer or {}).get("kind") or "insurer", row.get("product_code"),
                                ((payer or {}).get("rules") or {}).get("scrubber_rules"), hs.get("scrubber_rules"))
    have = {r["rule_id"] for r in results}
    pname = c.execute("select name from payers where id=%s", (row["payer_id"],)).fetchone() if row.get("payer_id") else None
    ctx = rules_engine.context(row, lines, fields, docs, audit, as_of, (pname or {}).get("name"))
    results += [r for r in rules_engine.run(layer, ctx) if r["rule_id"] not in have]
    for r in results:                       # which lines a money flag is about (so a later cut can be traced to it)
        if r["rule_id"] == "bill.nonpayable":
            r["items"] = [l["description"] for l in lines if l["category"] == "nonpayable" and l["to_payer"]]
    poor = c.execute("""select d.filename, p.page, p.quality from document_pages p join documents d on d.id=p.document_id
                        where d.id = any(%s) and p.quality is not null and p.quality < 0.5 order by d.filename, p.page""",
                     ([d["id"] for d in docs],)).fetchall()
    if poor:
        results.append({"rule_id": "doc.page_quality", "level": "amber", "family": "document",
                        "title": f"{len(poor)} page(s) hard to read",
                        "detail": "; ".join(f"{p['filename']} p{p['page']}" for p in poor[:6]),
                        "source": "Payers query unreadable pages; a clear rescan avoids it", "fix": "Rescan these pages and replace the document",
                        "clinical": False, "evidence": []})
    if as_of is None:
        defence = c.execute("select * from clinical_defence_runs where case_id=%s order by id desc limit 1", (case_id,)).fetchone()
        now = c.execute("select hash from claim_versions where case_id=%s order by version desc limit 1", (case_id,)).fetchone()
        results += clinical_defence.as_flags(defence, now["hash"] if now else None)
        clear = {r["rule_id"]: r for r in c.execute(
            "select rule_id, note, cleared_name, cleared_role, created_at from check_clearances where case_id=%s and stage=%s",
            (case_id, stage)).fetchall()}
    else:
        clear = {}
    summary = scrubber.summarise(results, clear)
    summary["stage"] = stage
    preflight.enrich(summary, audit, (payer or {}).get("rules") or {})
    for r in summary["results"]:
        for k in ("id",):
            r.pop(k, None)
    if as_of is not None:
        summary["_ctx"] = ctx
        summary["_seen"] = {"documents": [str(d["id"]) for d in docs], "bill_lines": len(lines)}
    if not persist:
        return summary
    c.execute("insert into check_runs (hospital_id, case_id, stage, status, summary, run_by, trigger) values (%s,%s,%s,%s,%s,%s,%s)",
              (user.hospital_id, case_id, stage, summary["status"], Jsonb(summary, dumps=_dumps), user.id, trigger))
    from . import flags
    summary["flag_changes"] = flags.sync(c, hospital_id=user.hospital_id, case_id=case_id, stage=stage, summary=summary)
    if summary["flag_changes"].get("opened") and trigger not in ("claim_card", "flag_action", "signoff"):
        # new problems on a live claim: the desk gets a claim card (the job throttles and the run-mode guard decides)
        from datetime import datetime, timezone
        from . import jobs
        jobs.enqueue(c, hospital_id=user.hospital_id, engine="submission", kind="card.verdict", case_id=case_id, payload={},
                     run_mode="assist", key=f"verdict:{case_id}:{int(datetime.now(timezone.utc).timestamp()) // 300}")
    return summary


def _json_safe(o):
    import json
    return json.loads(json.dumps(o, default=str))


def _dumps(o):
    import json
    return json.dumps(o, default=str)


def gate(case_id: str, user: User, event: str) -> None:
    """Called by apply_event before a submission. Red, or an uncleared amber, blocks it.
    The check run is committed first, so a refused attempt is still on record."""
    stage = scrubber.STAGE_FOR_EVENT.get(event)
    if not stage:
        return
    with tx() as c:
        s = run(c, case_id, user, stage, trigger="gate")
    if s["blocked"]:
        raise HTTPException(422, {"code": "preflight_blocked",
                                  "message": f"Pre-flight check: {s['red']} red, {s['amber_open']} amber to clear before submitting",
                                  "summary": _json_safe(s)})
    from .resolution import signoff_gate   # local import: resolution imports this module
    signoff_gate(case_id, user, stage)


@router.post("/cases/{case_id}/checks")
def run_check(case_id: str, stage: str | None = None, user: User = Depends(current_user)):
    with tx() as c:
        st = c.execute("select stage from cases where id=%s and hospital_id=%s", (case_id, user.hospital_id)).fetchone()
        if not st:
            raise HTTPException(404, "Case not found")
        stage = stage or stage_for(st["stage"])
        if stage not in ("preauth", "discharge", "claim"):
            raise HTTPException(422, "stage must be preauth, discharge or claim")
        return run(c, case_id, user, stage)


@router.get("/cases/{case_id}/checks/latest")
def latest(case_id: str, stage: str | None = None, user: User = Depends(current_user)):
    with tx() as c:
        st = c.execute("select stage from cases where id=%s and hospital_id=%s", (case_id, user.hospital_id)).fetchone()
        if not st:
            raise HTTPException(404, "Case not found")
        stage = stage or stage_for(st["stage"])
        r = c.execute("select summary, created_at from check_runs where case_id=%s and stage=%s order by id desc limit 1",
                      (case_id, stage)).fetchone()
    return {"stage": stage, "summary": r["summary"] if r else None, "at": r["created_at"] if r else None}


class ClearIn(BaseModel):
    stage: str
    note: str = Field(min_length=5)


@router.post("/cases/{case_id}/checks/{rule_id}/clear")
def clear(case_id: str, rule_id: str, body: ClearIn, user: User = Depends(current_user)):
    with tx() as c:
        last = c.execute("select summary from check_runs where case_id=%s and stage=%s and hospital_id=%s order by id desc limit 1",
                         (case_id, body.stage, user.hospital_id)).fetchone()
        if not last:
            raise HTTPException(409, "Run the check first")
        r = next((x for x in last["summary"]["results"] if x["rule_id"] == rule_id), None)
        if not r or r["level"] != "amber":
            raise HTTPException(422, {"code": "not_amber", "message": "Only amber items can be cleared; red must be fixed"})
        if r["clinical"] and user.role not in ("doctor", "admin"):
            raise HTTPException(403, {"code": "clinician_gate", "message": "A clinical item needs the treating doctor to clear it"})
        c.execute("""insert into check_clearances (hospital_id, case_id, stage, rule_id, note, cleared_by, cleared_name, cleared_role)
                     values (%s,%s,%s,%s,%s,%s,%s,%s)
                     on conflict (case_id, stage, rule_id) do update set note=excluded.note, cleared_by=excluded.cleared_by,
                       cleared_name=excluded.cleared_name, cleared_role=excluded.cleared_role, created_at=now()""",
                  (user.hospital_id, case_id, body.stage, rule_id, body.note.strip(), user.id, user.full_name, user.role))
        cs = c.execute("select id, stage from cases where id=%s", (case_id,)).fetchone()
        c.execute("""insert into case_events (hospital_id, case_id, event, from_stage, to_stage, actor_id, actor_role, payload, note)
                     values (%s,%s,'check_cleared',%s,%s,%s,%s,%s,%s)""",
                  (user.hospital_id, case_id, cs["stage"], cs["stage"], user.id, user.role,
                   Jsonb({"rule_id": rule_id, "stage": body.stage}), body.note.strip()))
        return run(c, case_id, user, body.stage)
