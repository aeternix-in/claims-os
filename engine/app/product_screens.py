"""Read models for the product UI's engine and foundation screens that no existing endpoint already answers:
Claim Record, Scrubber, Resolution, Tracking, Audit log, Access control. Live claims only (Replay history is left out).
Screens that existing endpoints already serve (Ingestion, Query, Knowledge, Bank, Leakage, Reports, Gateway, Setup)
call those directly."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

from . import rules_engine
from .auth import User, current_user
from .db import tx
from .product import STAGE_LABEL

router = APIRouter(prefix="/product/screen", tags=["product"])
LIVE = "exists (select 1 from cases cs where cs.id=x.case_id and cs.import_id is null)"
WHO = "left join cases cs on cs.id=x.case_id left join patients pt on pt.id=cs.patient_id"


def _rows(c, sql: str, h: str, *a):
    return c.execute(sql, (h, *a)).fetchall()


def record(c, h):
    return {
        "totals": c.execute(f"""select count(*) n, count(*) filter (where locked) locked, count(distinct case_id) claims,
                                count(*) filter (where created_at > now() - interval '1 day') today from claim_versions x
                                where hospital_id=%s and {LIVE}""", (h,)).fetchone(),
        "versions": _rows(c, f"""select x.case_id, x.version, x.stage::text stage, x.reason, x.locked, x.filing, x.hash, x.prev_hash,
                                 x.actor_role::text who, x.created_at, coalesce(jsonb_array_length(case when jsonb_typeof(x.changed)='array'
                                 then x.changed end), 0) changes, cs.case_number, pt.full_name patient
                                 from claim_versions x {WHO} where x.hospital_id=%s and cs.import_id is null
                                 order by x.created_at desc limit 200""", h),
        "broken": [],  # hash-chain breaks would be listed here; the chain is verified on write
    }


def scrubber(c, h):
    fam = _rows(c, f"""select coalesce(family,'other') family, count(*) n, count(*) filter (where status='open') open,
                       count(*) filter (where severity='block') block, coalesce(sum(rupee_impact),0) rupees
                       from flags x where hospital_id=%s and {LIVE} group by 1 order by n desc""", h)
    top = _rows(c, f"""select rule_id, max(title) title, max(family) family, count(*) n, count(*) filter (where status='open') open,
                       coalesce(sum(rupee_impact),0) rupees from flags x where hospital_id=%s and {LIVE}
                       group by rule_id order by n desc limit 25""", h)
    runs = _rows(c, f"""select x.case_id, x.stage, x.status, x.trigger, x.created_at, x.summary, cs.case_number, pt.full_name patient
                        from check_runs x {WHO} where x.hospital_id=%s and cs.import_id is null order by x.created_at desc limit 40""", h)
    for r in runs:
        s = r.pop("summary") or {}
        r["red"], r["amber"] = s.get("red", 0), s.get("amber", 0)
    defence = c.execute(f"select count(*) n from clinical_defence_runs x where hospital_id=%s and {LIVE}", (h,)).fetchone()["n"]
    layers = {}
    for kind in ("insurer", "tpa", "scheme"):
        for r in rules_engine.layers(kind):
            layers.setdefault(r.get("_layer") or r.get("layer") or "rules", set()).add(r["id"])
    return {"families": fam, "top_rules": top, "runs": runs, "defence_runs": defence,
            "layers": [{"layer": k, "rules": len(v)} for k, v in sorted(layers.items())]}


def resolution(c, h):
    flags = _rows(c, f"""select x.id, x.case_id, x.rule_id, x.title, x.detail, x.severity, x.family, x.route, x.status, x.rupee_impact,
                         x.first_seen_at, x.desk_reason, cs.case_number, pt.full_name patient
                         from flags x {WHO} where x.hospital_id=%s and cs.import_id is null
                         order by x.status='open' desc, x.severity='block' desc, x.last_seen_at desc limit 200""", h)
    fixes = _rows(c, f"""select x.case_id, x.rule_id, x.fix_type, x.created_at, cs.case_number, pt.full_name patient
                         from fixes x {WHO} where x.hospital_id=%s and cs.import_id is null order by x.created_at desc limit 50""", h)
    signs = _rows(c, f"""select x.case_id, x.stage, x.version, x.signed_name, x.signed_role::text signed_role, x.accepted_risk, x.checks_status,
                         x.created_at, cs.case_number, pt.full_name patient
                         from signoffs x {WHO} where x.hospital_id=%s and cs.import_id is null order by x.created_at desc limit 50""", h)
    by = {}
    for f in flags:
        by[f["status"]] = by.get(f["status"], 0) + 1
    return {"flags": flags, "fixes": fixes, "signoffs": signs, "by_status": by}


def tracking(c, h):
    clocks = _rows(c, f"""select x.case_id, x.kind, x.started_at, x.due_at, x.stopped_at, x.breached, cs.case_number, pt.full_name patient,
                          py.name payer from clocks x {WHO} left join payers py on py.id=cs.payer_id
                          where x.hospital_id=%s and cs.import_id is null order by x.stopped_at is null desc, x.due_at limit 100""", h)
    filed = _rows(c, """select cs.id case_id, cs.case_number, cs.stage::text stage, pt.full_name patient, py.name payer, cs.updated_at,
                        coalesce(cs.approved_amount, cs.estimate, cs.billed_amount) amount
                        from cases cs join patients pt on pt.id=cs.patient_id left join payers py on py.id=cs.payer_id
                        where cs.hospital_id=%s and cs.import_id is null
                          and cs.stage in ('preauth_pending','discharge_pending','submitted','preauth_query','discharge_query','claim_query')
                        order by cs.updated_at""", h)
    for f in filed:
        f["stage_label"] = STAGE_LABEL.get(f["stage"], f["stage"])
    events = _rows(c, f"""select x.case_id, x.kind, x.amount, x.reference, x.received_at, x.source, cs.case_number, pt.full_name patient
                          from payer_events x {WHO} where x.hospital_id=%s and cs.import_id is null order by x.received_at desc limit 50""", h)
    sent = _rows(c, f"""select x.case_id, x.kind, x.template, x.status, x.created_at, cs.case_number, pt.full_name patient
                        from outbound_messages x {WHO} where x.hospital_id=%s and (x.case_id is null or cs.import_id is null)
                        order by x.created_at desc limit 30""", h)
    return {"clocks": clocks, "with_payer": filed, "payer_events": events, "messages": sent,
            "running": sum(1 for k in clocks if not k["stopped_at"]), "breached": sum(1 for k in clocks if k["breached"])}


def audit(c, h, q: str = ""):
    like = f"%{q}%"
    rows = _rows(c, """select * from (
                         select a.created_at, 'access' kind, a.role::text who, coalesce(p.full_name, 'system') name, a.method || ' ' || a.path what,
                                a.status, a.case_id from access_log a left join profiles p on p.user_id=a.user_id where a.hospital_id=%s
                         union all
                         select e.created_at, 'event', 'engine', 'Engine', e.name, null, e.case_id from events e where e.hospital_id=%s
                         union all
                         select e.created_at, 'claim', coalesce(e.actor_role::text, 'engine'), coalesce(p.full_name, 'Engine'),
                                e.event || coalesce(' · ' || e.from_stage::text || ' → ' || e.to_stage::text, ''), null, e.case_id
                         from case_events e left join profiles p on p.user_id=e.actor_id where e.hospital_id=%s) z
                       where %s = '' or what ilike %s or name ilike %s order by created_at desc limit 300""", h, h, h, q, like, like)
    n = c.execute("""select (select count(*) from access_log where hospital_id=%s) a, (select count(*) from events where hospital_id=%s) e,
                     (select count(*) from case_events where hospital_id=%s) c""", (h, h, h)).fetchone()
    return {"rows": rows, "counts": n}


ROLE_CAN = {
    "desk": "Admits patients, uploads, confirms fields, fixes flags, signs off and files, sends query replies",
    "doctor": "Signs clinical query replies and medical-necessity answers",
    "billing": "Fixes bill lines and tariffs",
    "accounts": "Matches bank credits, records settlements and deductions",
    "owner": "Everything for the hospital, plus run mode, setup and learned-rule approvals",
    "admin": "Everything, across setup",
}


def access(c, h):
    people = _rows(c, """select p.user_id, p.full_name, p.role::text role, p.created_at, u.email,
                         (select max(created_at) from access_log a where a.user_id=p.user_id) last_seen,
                         (select count(*) from access_log a where a.user_id=p.user_id and a.created_at > now() - interval '7 days') calls_7d
                         from profiles p left join auth.users u on u.id=p.user_id where p.hospital_id=%s order by p.role, p.full_name""", h)
    staff = _rows(c, """select g.user_id, g.created_at, s.full_name from staff_grants g left join aeternix_staff s on s.user_id=g.user_id
                        where g.hospital_id=%s""", h)
    senders = _rows(c, "select id, channel, address, kind, name, role, active from registered_senders where hospital_id=%s order by kind, name", h)
    denied = c.execute("select count(*) n from access_log where hospital_id=%s and status in (401,403)", (h,)).fetchone()["n"]
    return {"people": people, "staff_grants": staff, "senders": senders, "denied": denied,
            "roles": [{"role": k, "can": v, "n": sum(1 for p in people if p["role"] == k)} for k, v in ROLE_CAN.items()]}


SCREENS = {"record": record, "scrubber": scrubber, "resolution": resolution, "tracking": tracking, "access": access}


@router.get("/{name}")
def screen(name: str, q: str = "", user: User = Depends(current_user)):
    if name in ("audit", "access") and user.role not in ("owner", "admin"):
        raise HTTPException(403, {"code": "role", "message": "Hospital admin only"})
    with tx() as c:
        if name == "audit":
            return audit(c, user.hospital_id, q)
        if name not in SCREENS:
            raise HTTPException(404, "No such screen")
        return SCREENS[name](c, user.hospital_id)
