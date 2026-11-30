"""Engine 4, Resolution: fix what can be fixed safely, route the rest, and get a named sign-off on the exact
claim version that will be filed.

- Fix catalogue: money and paperwork only. No fix may change a clinical fact (NO_CLINICAL guard, tested).
  A fix runs only when a person asks for it; it is recorded as a case event and makes a new claim version.
- The loop: apply the requested fixes, re-run the pre-flight, repeat while a requested fix still applies,
  at most MAX_PASSES times. What remains is routed: clinical items to the treating doctor, the rest to the desk.
- Sign-off: allowed when nothing blocks. Above the payer's query-risk threshold it needs a stated reason.
  The sign-off records the claim version's hash; filing is refused if the claim changed after sign-off.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from fastapi import APIRouter, Depends, HTTPException
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field

from . import checks, versions
from .auth import User, current_user
from .config import get_settings
from .db import tx

MAX_PASSES = 4
SIGN_ROLES = ("desk", "admin", "owner")
# fields a fix may never touch (clinical facts). Enforced in apply_fix and covered by tests.
NO_CLINICAL = {"provisional_dx", "final_dx", "icd10", "procedure_id", "admitted_at", "discharged_at"}


@dataclass(frozen=True)
class Fix:
    rule_id: str
    label: str
    touches: tuple[str, ...]                 # table.column it changes
    apply: Callable                          # (conn, case_id) -> rows changed


def _move_nonpayable(c, case_id: str) -> int:
    return c.execute("update bill_lines set to_payer=false where case_id=%s and category='nonpayable' and to_payer",
                     (case_id,)).rowcount


def _bill_at_mou(c, case_id: str) -> int:
    return c.execute("update bill_lines set rate=mou_rate where case_id=%s and mou_rate is not null and rate > mou_rate",
                     (case_id,)).rowcount


CATALOGUE: dict[str, Fix] = {f.rule_id: f for f in [
    Fix("bill.nonpayable", "Move non-medical items to the family's bill", ("bill_lines.to_payer",), _move_nonpayable),
    Fix("bill.above_mou", "Bill those lines at the MoU rate", ("bill_lines.rate",), _bill_at_mou),
]}


def apply_fix(c, case_id: str, rule_id: str, user: User) -> int:
    fx = CATALOGUE[rule_id]
    if any(t.split(".")[-1] in NO_CLINICAL for t in fx.touches):
        raise HTTPException(500, "A fix may not change a clinical fact")   # guard; the catalogue never allows it
    n = fx.apply(c, case_id)
    if n:
        st = c.execute("select stage from cases where id=%s", (case_id,)).fetchone()["stage"]
        c.execute("""insert into case_events (hospital_id, case_id, event, from_stage, to_stage, actor_id, actor_role, payload, note)
                     values (%s,%s,'fix_applied',%s,%s,%s,%s,%s,%s)""",
                  (user.hospital_id, case_id, st, st, user.id, user.role,
                   Jsonb({"rule_id": rule_id, "rows": n, "touches": list(fx.touches)}), fx.label))
        versions.record(c, hospital_id=user.hospital_id, case_id=case_id, reason="fix_applied",
                        actor_id=user.id, actor_role=user.role)
    return n


def plan(summary: dict) -> dict:
    """What can be fixed here, and who must act on the rest."""
    fixable, doctor, desk = [], [], []
    for r in summary["results"]:
        if r["level"] == "green" or r.get("cleared"):
            continue
        item = {"rule_id": r["rule_id"], "level": r["level"], "title": r["title"], "fix": r.get("fix", ""),
                "rupees_at_risk": r.get("rupees_at_risk"), "query_likelihood": r.get("query_likelihood")}
        if r["rule_id"] in CATALOGUE:
            fixable.append({**item, "fix_label": CATALOGUE[r["rule_id"]].label})
        elif r.get("clinical"):
            doctor.append(item)
        else:
            desk.append(item)
    return {"fixable": fixable, "doctor": doctor, "desk": desk}


def resolve(case_id: str, stage: str, apply: list[str], user: User) -> dict:
    unknown = [r for r in apply if r not in CATALOGUE]
    if unknown:
        raise HTTPException(422, {"code": "unknown_fix", "message": f"No safe fix for {', '.join(unknown)}"})
    log = []
    with tx() as c:
        if not c.execute("select 1 from cases where id=%s and hospital_id=%s", (case_id, user.hospital_id)).fetchone():
            raise HTTPException(404, "Case not found")
        summary = checks.run(c, case_id, user, stage, trigger="resolve")
        for n in range(1, MAX_PASSES + 1):
            todo = [r["rule_id"] for r in summary["results"]
                    if r["rule_id"] in apply and r["level"] != "green" and not r.get("cleared")]
            if not todo:
                break
            changed = {rid: apply_fix(c, case_id, rid, user) for rid in todo}
            log.append({"pass": n, "applied": changed})
            summary = checks.run(c, case_id, user, stage, trigger="resolve")
            if not any(changed.values()):
                break
    return {"passes": len(log), "log": log, "summary": summary, "plan": plan(summary)}


def latest_signoff(c, case_id: str, stage: str) -> dict | None:
    return c.execute("select * from signoffs where case_id=%s and stage=%s order by id desc limit 1", (case_id, stage)).fetchone()


def signoff_gate(case_id: str, user: User, stage: str) -> None:
    """Called before a filing. The latest sign-off must be on the claim exactly as it stands now."""
    if not get_settings().signoff_required:
        return
    with tx() as c:
        s = latest_signoff(c, case_id, stage)
        now = c.execute("select version, hash from claim_versions where case_id=%s order by version desc limit 1",
                        (case_id,)).fetchone()
    if not s:
        raise HTTPException(422, {"code": "signoff_missing", "message": "A named person must sign off this claim before it is filed"})
    if not now or now["hash"] != s["version_hash"]:
        raise HTTPException(422, {"code": "signoff_stale",
                                  "message": f"The claim changed after {s['signed_name']} signed off version {s['version']}. Sign off again."})


class ResolveIn(BaseModel):
    stage: str | None = None
    apply: list[str] = []


class SignoffIn(BaseModel):
    stage: str | None = None
    accept_risk: str | None = Field(None, description="Reason for filing above the payer's query-risk threshold")


def _j(o):
    """Error details must be plain JSON (ids are UUIDs, dates are datetimes)."""
    import json
    return json.loads(json.dumps(o, default=str))


router = APIRouter(tags=["resolution"])


def _stage(c, case_id: str, user: User, stage: str | None) -> str:
    st = c.execute("select stage from cases where id=%s and hospital_id=%s", (case_id, user.hospital_id)).fetchone()
    if not st:
        raise HTTPException(404, "Case not found")
    s = stage or checks.stage_for(st["stage"])
    if s not in ("preauth", "discharge", "claim"):
        raise HTTPException(422, "stage must be preauth, discharge or claim")
    return s


@router.get("/cases/{case_id}/resolution")
def get_plan(case_id: str, stage: str | None = None, user: User = Depends(current_user)):
    with tx() as c:
        stage = _stage(c, case_id, user, stage)
        summary = checks.run(c, case_id, user, stage, trigger="resolve")
        s = latest_signoff(c, case_id, stage)
        now = c.execute("select version, hash from claim_versions where case_id=%s order by version desc limit 1",
                        (case_id,)).fetchone()
    return {"stage": stage, "summary": summary, "plan": plan(summary), "catalogue": {k: f.label for k, f in CATALOGUE.items()},
            "signoff": s, "signoff_current": bool(s and now and s["version_hash"] == now["hash"]),
            "current_version": now["version"] if now else None, "signoff_required": get_settings().signoff_required}


@router.post("/cases/{case_id}/resolve")
def post_resolve(case_id: str, body: ResolveIn, user: User = Depends(current_user)):
    if user.role not in SIGN_ROLES:
        raise HTTPException(403, "Only the desk can apply fixes")
    with tx() as c:
        stage = _stage(c, case_id, user, body.stage)
    return resolve(case_id, stage, body.apply, user)


@router.post("/cases/{case_id}/signoff", status_code=201)
def post_signoff(case_id: str, body: SignoffIn, user: User = Depends(current_user)):
    if user.role not in SIGN_ROLES:
        raise HTTPException(403, {"code": "role", "message": "Sign-off is for the insurance desk"})
    with tx() as c:
        stage = _stage(c, case_id, user, body.stage)
        summary = checks.run(c, case_id, user, stage, trigger="signoff")
        if summary["blocked"]:
            raise HTTPException(422, {"code": "preflight_blocked", "summary": _j(summary),
                                      "message": f"{summary['red']} red and {summary['amber_open']} amber still open"})
        reason = (body.accept_risk or "").strip()
        if not summary["is_green"] and len(reason) < 10:
            raise HTTPException(422, {"code": "risk_above_threshold", "summary": _j(summary),
                                      "message": f"Query risk {summary['query_risk']:.0%} is above this payer's "
                                                 f"{summary['query_risk_threshold']:.0%}. Give a reason to file anyway."})
        versions.record(c, hospital_id=user.hospital_id, case_id=case_id, reason="signoff_snapshot",
                        actor_id=user.id, actor_role=user.role)
        v = c.execute("select version, hash, stage from claim_versions where case_id=%s order by version desc limit 1",
                      (case_id,)).fetchone()
        row = c.execute("""insert into signoffs (hospital_id, case_id, stage, version, version_hash, checks_status, query_risk,
                           rulebook, accepted_risk, signed_by, signed_name, signed_role)
                           values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) returning *""",
                        (user.hospital_id, case_id, stage, v["version"], v["hash"], summary["status"], summary["query_risk"],
                         summary["rulebook"], reason or None, user.id, user.full_name, user.role)).fetchone()
        c.execute("""insert into case_events (hospital_id, case_id, event, from_stage, to_stage, actor_id, actor_role, payload, note)
                     values (%s,%s,'signed_off',%s,%s,%s,%s,%s,%s)""",
                  (user.hospital_id, case_id, v["stage"], v["stage"], user.id, user.role,
                   Jsonb({"stage": stage, "version": v["version"], "hash": v["hash"], "query_risk": summary["query_risk"]}),
                   reason or None))
    return row
