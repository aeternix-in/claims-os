"""Flags and tasks as rows (29 Nov architecture, sections 9 and 10).

Every check run keeps the `flags` table in step with what the pre-flight found:
- a new problem opens a flag (rule id, rulebook version, severity, rupees, evidence);
- a problem that is no longer found closes its flag as `fixed` (or `auto_fixed` if a recorded fix closed it);
- a cleared amber becomes `accepted_risk` (or `dismissed`), with who and why: the desk's action is the
  adoption signal the spec scores.
Each open flag has one open task for a named role, due by the claim's clock; the task closes with its flag.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field

from .auth import User, current_user
from .db import tx

DISMISS_PREFIX = "[dismissed] "


def _kind(rule_id: str) -> str:
    fam = rule_id.split(".")[0]
    return {"doc": "completeness", "clinical": "clinical", "defence": "clinical", "bill": "arithmetic"}.get(fam, "rule")


def task_for(r: dict) -> tuple[str, str]:
    """(task kind, role) for a flag."""
    rid = r["rule_id"]
    if rid.startswith("doc."):
        return "missing_document", "desk"
    if r.get("clinical"):
        return "clinical_clarification", "doctor"
    if rid == "bill.enhancement":
        return "enhancement", "desk"
    if rid.startswith("bill."):
        return "billing", "desk"
    return "other", "desk"


def due_at(c, case_id: str, stage: str) -> datetime:
    """From the claim's clocks: pre-auth 1 h (IRDAI), final approval 3 h (IRDAI), claim file by the payer's window."""
    now = datetime.now(timezone.utc)
    k = c.execute("""select py.rules->'clocks' as k from cases cs left join payers py on py.id=cs.payer_id where cs.id=%s""",
                  (case_id,)).fetchone()
    k = (k or {}).get("k") or {}
    if stage == "preauth":
        return now + timedelta(minutes=int(k.get("preauth_minutes") or 60))
    if stage == "discharge":
        return now + timedelta(minutes=int(k.get("final_minutes") or 180))
    r = c.execute("""select cs.discharged_at, coalesce((py.rules->'clocks'->>'claim_file_days')::int,
                     (py.rules->>'claim_file_window_days')::int, 30) as days
                     from cases cs left join payers py on py.id = cs.payer_id where cs.id=%s""", (case_id,)).fetchone()
    if r and r["discharged_at"]:
        return r["discharged_at"] + timedelta(days=r["days"])
    return now + timedelta(days=7)


def sync(c, *, hospital_id: str, case_id: str, stage: str, summary: dict) -> dict:
    """Bring flags and tasks in line with this check run. Returns counts."""
    ver = c.execute("select max(version) v from claim_versions where case_id=%s", (case_id,)).fetchone()["v"]
    open_rows = {r["rule_id"]: r for r in c.execute(
        "select * from flags where case_id=%s and stage=%s and status='open'", (case_id, stage)).fetchall()}
    seen, opened, closed = set(), 0, 0
    for r in summary["results"]:
        if r["level"] == "green":
            continue
        rid = r["rule_id"]
        seen.add(rid)
        if r.get("cleared"):
            cl = r.get("clearance") or {}
            note = cl.get("note") or ""
            status = "dismissed" if note.startswith(DISMISS_PREFIX) else "accepted_risk"
            row = open_rows.get(rid)
            if row:
                c.execute("""update flags set status=%s, desk_action=%s, desk_reason=%s, desk_action_at=now(), resolved_at=now()
                             where id=%s""", (status, "dismiss" if status == "dismissed" else "accept_risk",
                                              note.removeprefix(DISMISS_PREFIX), row["id"]))
                c.execute("update tasks set status='done', done_at=now() where flag_id=%s and status='open'", (row["id"],))
                closed += 1
            continue
        vals = (summary.get("rulebook") or "", _kind(rid), r.get("severity") or ("block" if r["level"] == "red" else "medium"),
                r.get("family"), r["title"], r.get("detail"), Jsonb(r.get("evidence") or [], dumps=_dumps),
                r.get("rupees_at_risk"), r.get("query_likelihood"), r.get("route"), ver)
        row = open_rows.get(rid)
        if row:
            c.execute("""update flags set rule_version=%s, kind=%s, severity=%s, family=%s, title=%s, detail=%s, evidence=%s,
                         rupee_impact=%s, likelihood=%s, route=%s, claim_version=%s, last_seen_at=now() where id=%s""", (*vals, row["id"]))
            fid = row["id"]
        else:
            fid = c.execute("""insert into flags (hospital_id, case_id, stage, rule_id, rule_version, kind, severity, family, title,
                               detail, evidence, rupee_impact, likelihood, route, claim_version)
                               values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) returning id""",
                            (hospital_id, case_id, stage, rid, *vals)).fetchone()["id"]
            opened += 1
        if not c.execute("select 1 from tasks where flag_id=%s and status='open'", (fid,)).fetchone():
            kind, role = task_for(r)
            c.execute("""insert into tasks (hospital_id, case_id, flag_id, kind, role, title, due_at)
                         values (%s,%s,%s,%s,%s,%s,%s)""", (hospital_id, case_id, fid, kind, role, r["title"][:200], due_at(c, case_id, stage)))
    for rid, row in open_rows.items():
        if rid in seen:
            continue
        fixed = c.execute("select 1 from fixes where case_id=%s and rule_id=%s and created_at >= %s",
                          (case_id, rid, row["first_seen_at"])).fetchone()
        c.execute("update flags set status=%s, resolved_at=now() where id=%s", ("auto_fixed" if fixed else "fixed", row["id"]))
        c.execute("update tasks set status='done', done_at=now() where flag_id=%s and status='open'", (row["id"],))
        closed += 1
    return {"opened": opened, "closed": closed}


def _dumps(o):
    import json
    return json.dumps(o, default=str)


# ---------------------------------------------------------------- routes
router = APIRouter(tags=["flags and tasks"])


@router.get("/cases/{case_id}/flags")
def list_flags(case_id: str, stage: str | None = None, status: str | None = None, user: User = Depends(current_user)):
    with tx() as c:
        if not c.execute("select 1 from cases where id=%s and hospital_id=%s", (case_id, user.hospital_id)).fetchone():
            raise HTTPException(404, "Case not found")
        q = "select * from flags where case_id=%s"
        args: list = [case_id]
        if stage:
            q += " and stage=%s"; args.append(stage)
        if status:
            q += " and status=%s"; args.append(status)
        return {"flags": c.execute(q + " order by status='open' desc, first_seen_at", args).fetchall()}


class FlagAction(BaseModel):
    action: str                       # dismiss | accept_risk
    reason: str = Field(min_length=5)


@router.post("/flags/{flag_id}/actions")
def flag_action(flag_id: str, body: FlagAction, user: User = Depends(current_user)):
    return act_on_flag(flag_id, body.action, body.reason, user)


def act_on_flag(flag_id: str, action: str, reason: str, user: User) -> dict:
    """Dismiss (not a real problem) or accept the risk, with a reason. Blocking flags cannot be waved through."""
    body = FlagAction(action=action, reason=reason)
    if body.action not in ("dismiss", "accept_risk"):
        raise HTTPException(422, "action must be dismiss or accept_risk (fixes go through Resolution)")
    from . import checks
    with tx() as c:
        f = c.execute("select * from flags where id=%s and hospital_id=%s", (flag_id, user.hospital_id)).fetchone()
        if not f:
            raise HTTPException(404, "Flag not found")
        if f["status"] != "open":
            raise HTTPException(409, f"The flag is already {f['status']}")
        if f["severity"] == "block":
            raise HTTPException(422, {"code": "blocking", "message": "A blocking flag must be fixed, not dismissed"})
        if f["route"] == "doctor" and user.role not in ("doctor", "admin"):
            raise HTTPException(403, {"code": "clinician_gate", "message": "A clinical flag needs the treating doctor"})
        note = (DISMISS_PREFIX if body.action == "dismiss" else "") + body.reason.strip()
        c.execute("""insert into check_clearances (hospital_id, case_id, stage, rule_id, note, cleared_by, cleared_name, cleared_role)
                     values (%s,%s,%s,%s,%s,%s,%s,%s)
                     on conflict (case_id, stage, rule_id) do update set note=excluded.note, cleared_by=excluded.cleared_by,
                       cleared_name=excluded.cleared_name, cleared_role=excluded.cleared_role, created_at=now()""",
                  (user.hospital_id, f["case_id"], f["stage"], f["rule_id"], note, user.id, user.full_name, user.role))
        checks.run(c, str(f["case_id"]), user, f["stage"], trigger="flag_action")
        c.execute("update flags set desk_action_by=%s where id=%s", (user.id, flag_id))
        return c.execute("select * from flags where id=%s", (flag_id,)).fetchone()


@router.get("/tasks")
def list_tasks(role: str | None = None, status: str = "open", user: User = Depends(current_user)):
    with tx() as c:
        q = """select t.*, c.case_number, c.ui_claim_id, p.full_name as patient_name from tasks t join cases c on c.id=t.case_id
               join patients p on p.id=c.patient_id where t.hospital_id=%s and t.status=%s"""
        args: list = [user.hospital_id, status]
        if role:
            q += " and t.role=%s"; args.append(role)
        return {"tasks": c.execute(q + " order by t.due_at nulls last limit 500", args).fetchall()}


@router.post("/tasks/{task_id}/done")
def task_done(task_id: str, user: User = Depends(current_user)):
    with tx() as c:
        t = c.execute("""update tasks set status='done', done_by=%s, done_at=now() where id=%s and hospital_id=%s and status='open'
                         returning *""", (user.id, task_id, user.hospital_id)).fetchone()
    if not t:
        raise HTTPException(404, "Open task not found")
    return t
