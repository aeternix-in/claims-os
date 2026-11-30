"""Engine 4, Resolution: fix what can be fixed safely, route the rest, and get a named sign-off on the exact
claim version that will be filed.

- Fix catalogue: money and paperwork only. No fix may change a clinical fact (NO_CLINICAL guard, tested).
  A fix runs only when a person asks for it; it is recorded as a case event and makes a new claim version.
- The loop: apply the requested fixes, re-run the pre-flight, repeat while a requested fix still applies,
  at most MAX_PASSES (3) times. What remains is routed: clinical items to the treating doctor, the rest to the desk.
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
from .run_mode import needs_signoff

MAX_PASSES = 3                      # spec section 10: stop after 3 passes
SIGN_ROLES = ("desk", "admin", "owner")
# fields a fix may never touch (clinical facts and the encounter dates). Enforced in guard_paths and covered by tests.
NO_CLINICAL = {"provisional_dx", "final_dx", "icd10", "procedure_id", "admitted_at", "discharged_at", "diagnosis",
               "procedure", "treating_doctor", "doa", "dod", "notes", "text"}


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


def _bill_rows(c, case_id: str) -> list[dict]:
    return [dict(r) for r in c.execute("""select position, category, description, qty::text, rate::text, mou_rate::text, to_payer
                                           from bill_lines where case_id=%s order by position""", (case_id,)).fetchall()]


def record_fix(c, *, hospital_id: str, case_id: str, rule_id: str, fix_type: str, before, after, citation: dict,
               user_id: str | None) -> None:
    """Spec 10: every fix stores before, after and the source it relied on. A fix without a citation is refused."""
    if not citation or not (citation.get("source") or citation.get("evidence")):
        raise HTTPException(422, {"code": "fix_without_citation", "message": "A fix must cite the rule or page it relies on"})
    flag = c.execute("select id from flags where case_id=%s and rule_id=%s and status='open' order by first_seen_at desc limit 1",
                     (case_id, rule_id)).fetchone()
    c.execute("""insert into fixes (hospital_id, case_id, flag_id, rule_id, fix_type, before, after, citation, applied_by)
                 values (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
              (hospital_id, case_id, flag["id"] if flag else None, rule_id, fix_type, Jsonb(before), Jsonb(after), Jsonb(citation), user_id))
    if flag:
        c.execute("update flags set desk_action='fix', desk_action_by=%s, desk_action_at=now() where id=%s", (user_id, flag["id"]))


def citation_for(c, case_id: str, rule_id: str) -> dict:
    r = c.execute("""select summary from check_runs where case_id=%s order by id desc limit 1""", (case_id,)).fetchone()
    hit = next((x for x in ((r or {}).get("summary") or {}).get("results", []) if x["rule_id"] == rule_id), None)
    return {"rule_id": rule_id, "source": (hit or {}).get("source"), "rulebook": ((r or {}).get("summary") or {}).get("rulebook"),
            "evidence": (hit or {}).get("evidence") or []}


def guard_paths(touches: tuple[str, ...]) -> None:
    """Spec 10: an allow-list per fix; clinical paths are on none. A forced change to one must fail."""
    for t in touches:
        if t.split(".")[-1] in NO_CLINICAL or t.split(".")[0] in ("clinical", "diagnoses", "procedures", "notes", "encounter"):
            raise HTTPException(500, {"code": "clinical_fact", "message": f"A fix may not change a clinical fact ({t})"})


def apply_fix(c, case_id: str, rule_id: str, user: User) -> int:
    fx = CATALOGUE[rule_id]
    guard_paths(fx.touches)
    before = _bill_rows(c, case_id)
    cite = citation_for(c, case_id, rule_id)
    n = fx.apply(c, case_id)
    if n:
        record_fix(c, hospital_id=user.hospital_id, case_id=case_id, rule_id=rule_id, fix_type="bill_correction",
                   before=before, after=_bill_rows(c, case_id), citation=cite, user_id=user.id)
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
        if not needs_signoff(c, case_id):
            return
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


def stage_for_case(c, case_id: str) -> str:
    return checks.stage_for(c.execute("select stage from cases where id=%s", (case_id,)).fetchone()["stage"])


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


class FixRecordIn(BaseModel):
    rule_id: str
    before: list | dict
    after: list | dict


@router.post("/cases/{case_id}/fixes", status_code=201)
def post_fix_record(case_id: str, body: FixRecordIn, user: User = Depends(current_user)):
    """The product applies its one-tap fixes to its own claim data; it records them here with before and after."""
    if body.rule_id not in CATALOGUE:
        raise HTTPException(422, {"code": "unknown_fix", "message": f"No safe fix for {body.rule_id}"})
    guard_paths(CATALOGUE[body.rule_id].touches)
    with tx() as c:
        if not c.execute("select 1 from cases where id=%s and hospital_id=%s", (case_id, user.hospital_id)).fetchone():
            raise HTTPException(404, "Case not found")
        record_fix(c, hospital_id=user.hospital_id, case_id=case_id, rule_id=body.rule_id, fix_type="bill_correction",
                   before=body.before, after=body.after, citation=citation_for(c, case_id, body.rule_id), user_id=user.id)
    return {"recorded": True}


@router.post("/cases/{case_id}/signoff", status_code=201)
def post_signoff(case_id: str, body: SignoffIn, user: User = Depends(current_user)):
    return signoff(case_id, user, body.stage, body.accept_risk)


def signoff(case_id: str, user: User, stage: str | None = None, accept_risk: str | None = None) -> dict:
    """A named sign-off on the claim exactly as it stands (the app and the claim card both come here)."""
    if user.role not in SIGN_ROLES:
        raise HTTPException(403, {"code": "role", "message": "Sign-off is for the insurance desk"})
    with tx() as c:
        stage = _stage(c, case_id, user, stage)
        if not needs_signoff(c, case_id):
            raise HTTPException(409, {"code": "no_signoff_in_mode", "message": "Shadow and replay claims are never signed off; "
                                      "the engine's packet is kept for scoring only."})
        summary = checks.run(c, case_id, user, stage, trigger="signoff")
        if summary["blocked"]:
            raise HTTPException(422, {"code": "preflight_blocked", "summary": _j(summary),
                                      "message": f"{summary['red']} red and {summary['amber_open']} amber still open"})
        reason = (accept_risk or "").strip()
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
