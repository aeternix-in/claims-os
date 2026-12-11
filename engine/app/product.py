"""Read models for the product UI (the sandbox's screens on real data): Engine room, Needs a person, Claims, a claim.

Every number here is computed from the engine's own tables; nothing is simulated. Claims imported for Replay are
history, not live work: they are left out unless asked for (`scope=history` or `all`).

The sandbox's status line (Draft, Scrubbed, Ready, Filed, Queried, Approved, Settled, Reconciled, Denied) is derived
from the claim's stage, its open flags and its sign-off:
  denied / rejected                          -> Denied
  submitted, preauth_pending, discharge_pending -> Filed
  *_query                                    -> Queried
  in_treatment, discharged (after approval)  -> Approved
  settled / paid / closed                    -> Settled, or Reconciled once a bank credit is matched
  admitted, preauth, discharge, claim        -> Draft (never checked), Scrubbed (checked, not signed off on this
                                                version), Ready (signed off on the current version)
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException

from . import intake, rules_engine
from . import state_machine as sm
from .auth import User, current_user
from .db import tx

router = APIRouter(prefix="/product", tags=["product"])
STATUSES = ["Draft", "Scrubbed", "Ready", "Filed", "Queried", "Approved", "Settled", "Reconciled", "Denied"]
PREP = ("admitted", "preauth", "discharge", "claim")
STAGE_LABEL = {"admitted": "Admitted", "preauth": "Pre-auth", "preauth_pending": "Pre-auth with payer", "preauth_query": "Pre-auth query",
               "denied": "Denied", "in_treatment": "In treatment", "discharge": "Discharge", "discharge_pending": "Final approval with payer",
               "discharge_query": "Discharge query", "discharged": "Discharged", "claim": "Claim", "submitted": "Claim with payer",
               "claim_query": "Claim query", "settled": "Settled", "rejected": "Rejected", "paid": "Paid", "closed": "Closed"}
ROLE_FOR_TASK = {"desk": "desk", "doctor": "doctor", "billing": "billing", "accounts": "accounts", "operator": "owner", "reviewer": "owner"}


def status_of(stage: str, checked: bool, signed_current: bool, received: bool) -> str:
    if stage in ("denied", "rejected"):
        return "Denied"
    if stage in ("submitted", "preauth_pending", "discharge_pending"):
        return "Filed"
    if stage.endswith("_query"):
        return "Queried"
    if stage in ("in_treatment", "discharged"):
        return "Approved"
    if stage in ("settled", "paid", "closed"):
        return "Reconciled" if received else "Settled"
    if signed_current:
        return "Ready"
    return "Scrubbed" if checked else "Draft"


SCOPE_SQL = {"live": "cs.import_id is null", "history": "cs.import_id is not null", "all": "true"}

CASES_SQL = """
select cs.id, cs.case_number, cs.stage::text as stage, cs.admitted_at, cs.discharged_at, cs.procedure_id, cs.provisional_dx,
       cs.treating_doctor, cs.room_category, cs.ip_no, cs.approved_amount, cs.billed_amount, cs.estimate, cs.settled_amount,
       cs.received_amount, cs.run_mode, cs.import_id, cs.claim_no,
       pt.full_name as patient, pt.sex, pt.dob, py.id as payer_id, py.name as payer, py.via_tpa,
       exists(select 1 from check_runs r where r.case_id=cs.id) as checked,
       exists(select 1 from signoffs s where s.case_id=cs.id and s.version_hash =
              (select hash from claim_versions v where v.case_id=cs.id order by version desc limit 1)) as signed_current,
       exists(select 1 from payments p where p.case_id=cs.id and p.status='matched') as received,
       (select count(*) from flags f where f.case_id=cs.id and f.status='open') as open_flags,
       (select count(*) from flags f where f.case_id=cs.id and f.status='open' and f.severity='block') as blocking
from cases cs join patients pt on pt.id=cs.patient_id left join payers py on py.id=cs.payer_id
where cs.hospital_id=%(h)s and {scope}
"""


def _cases(c, hospital_id: str, scope: str = "live", case_id: str | None = None) -> list[dict]:
    sql = CASES_SQL.format(scope=SCOPE_SQL.get(scope, SCOPE_SQL["live"])) + (" and cs.id=%(id)s" if case_id else "") + " order by cs.admitted_at desc"
    rows = c.execute(sql, {"h": hospital_id, "id": case_id}).fetchall()
    for r in rows:
        r["status"] = status_of(r["stage"], r["checked"], r["signed_current"], r["received"])
        r["stage_label"] = STAGE_LABEL.get(r["stage"], r["stage"])
    return rows


# ---------------------------------------------------------------- Needs a person
def needs(c, hospital_id: str, case_id: str | None = None) -> list[dict]:
    """Everything the engines are waiting on a person for, from every engine, oldest due first."""
    only = " and x.case_id=%(c)s" if case_id else ""
    p = {"h": hospital_id, "c": case_id}
    out: list[dict] = []
    for t in c.execute(f"""select x.id, x.case_id, x.kind, x.role, x.title, x.due_at, x.created_at, cs.case_number, pt.full_name as patient
                           from tasks x left join cases cs on cs.id=x.case_id left join patients pt on pt.id=cs.patient_id
                           where x.hospital_id=%(h)s and x.status='open' and (cs.import_id is null or x.case_id is null){only}""", p).fetchall():
        out.append({"id": f"task:{t['id']}", "engine": _engine_for_task(t["kind"], t["title"]), "kind": t["kind"],
                    "role": ROLE_FOR_TASK.get(t["role"], t["role"]), "title": t["title"], "case_id": t["case_id"],
                    "case_number": t["case_number"], "patient": t["patient"], "due_at": t["due_at"], "at": t["created_at"]})
    for v in c.execute(f"""select d.id as doc, x.case_id, count(*) n, min(x.created_at) at, string_agg(distinct replace(x.name,'_',' '), ', ') as names,
                           cs.case_number, pt.full_name as patient from extracted_fields x join documents d on d.id=x.document_id
                           join cases cs on cs.id=x.case_id join patients pt on pt.id=cs.patient_id
                           where x.hospital_id=%(h)s and x.needs_review and not x.confirmed and cs.import_id is null{only}
                           group by d.id, x.case_id, cs.case_number, pt.full_name""", p).fetchall():
        out.append({"id": f"verify:{v['doc']}", "engine": "ingestion", "kind": "verify", "role": "desk",
                    "title": f"Confirm {v['n']} value(s) read with low confidence: {v['names']}", "case_id": v["case_id"],
                    "case_number": v["case_number"], "patient": v["patient"], "due_at": None, "at": v["at"]})
    for q in c.execute(f"""select x.id, x.case_id, x.created_at, x.signoff_role, cs.case_number, pt.full_name as patient from query_replies x
                           join cases cs on cs.id=x.case_id join patients pt on pt.id=cs.patient_id
                           where x.hospital_id=%(h)s and x.signed_at is null and x.sent_at is null{only}""", p).fetchall():
        out.append({"id": f"reply:{q['id']}", "engine": "query", "kind": "sign_reply", "role": "doctor" if q["signoff_role"] == "doctor" else "desk",
                    "title": "Read and sign the drafted reply to the payer's query", "case_id": q["case_id"],
                    "case_number": q["case_number"], "patient": q["patient"], "due_at": None, "at": q["created_at"]})
    if not case_id:
        for r in c.execute("""select r.id, r.created_at, g.reason_code, g.signature, g.rows_90d, p.name as payer from rule_candidates r
                              join missed_groups g on g.id=r.group_id left join payers p on p.id=g.payer_id
                              where r.hospital_id=%(h)s and r.status in ('proposed','backtested','needs_author')""", p).fetchall():
            out.append({"id": f"rule:{r['id']}", "engine": "knowledge", "kind": "approve_rule", "role": "owner",
                        "title": f"Approve or reject a rule learned from {r['rows_90d']} {r['reason_code']} cuts by {r['payer']} (“{r['signature']}”)",
                        "case_id": None, "case_number": None, "patient": None, "due_at": None, "at": r["created_at"]})
        for b in c.execute("""select b.id, b.value_date, b.amount, b.narration from bank_credits b
                              where b.hospital_id=%(h)s and b.status='unmatched' and not coalesce(b.is_sample, false)""", p).fetchall():
            out.append({"id": f"bank:{b['id']}", "engine": "tracking", "kind": "bank_match", "role": "accounts",
                        "title": f"Match a bank credit of Rs {float(b['amount']):,.0f} ({(b['narration'] or '')[:60]})", "case_id": None,
                        "case_number": None, "patient": None, "due_at": None,
                        "at": datetime.combine(b["value_date"], datetime.min.time(), tzinfo=timezone.utc) if b["value_date"] else None})
    far = datetime(9999, 1, 1, tzinfo=timezone.utc)
    out.sort(key=lambda x: (x["due_at"] or far, x["at"] or far))
    return out


def _engine_for_task(kind: str, title: str) -> str:
    k = (kind or "") + " " + (title or "").lower()
    if "link" in k or "verify" in k or "mail from" in k:
        return "ingestion"
    if "query" in k:
        return "query"
    if "conflict" in k or "bank" in k or "clock" in k:
        return "tracking"
    if "rule" in k:
        return "knowledge"
    return "resolution"


# ---------------------------------------------------------------- Engine room
@router.get("/engine-room")
def engine_room(user: User = Depends(current_user)):
    h = user.hospital_id
    with tx() as c:
        one = lambda sql, *a: c.execute(sql, (h, *a)).fetchone()
        live = "and exists (select 1 from cases cs where cs.id=x.case_id and cs.import_id is null)"
        ing = one(f"""select (select count(*) from document_pages p join documents x on x.id=p.document_id where x.hospital_id=%s {live}) pages""")
        fields = one(f"select count(*) n, count(*) filter (where needs_review and not confirmed) open from extracted_fields x where hospital_id=%s {live}")
        rec = one(f"select count(*) n, count(*) filter (where locked) locked from claim_versions x where hospital_id=%s {live}")
        fl = one(f"""select count(*) n, count(*) filter (where status='auto_fixed') auto, count(*) filter (where status in ('fixed','accepted_risk','dismissed')) person,
                     count(*) filter (where status='open') open from flags x where hospital_id=%s {live}""")
        signs = one(f"select count(*) n from signoffs x where hospital_id=%s {live}")["n"]
        filed = one(f"""select count(*) n from case_events x where hospital_id=%s and event in ('submit_preauth','request_final_auth','submit_claim') {live}""")["n"]
        replies = one(f"select count(*) filter (where sent_at is not null) sent, count(distinct (case_id, query_ref)) queries from query_replies x where hospital_id=%s {live}")
        open_q = one(f"select count(*) n from query_asks x where hospital_id=%s and status <> 'answered' {live}")["n"]
        again = one(f"select count(*) n from (select case_id from query_replies x where hospital_id=%s {live} group by case_id having max(round_no) > 1) z")["n"]
        ded = one("select count(*) n from deductions where hospital_id=%s")["n"]
        outcomes = one("select (select count(*) from payer_events where hospital_id=%s) + (select count(*) from outcome_rows where hospital_id=%s) n", h)["n"]
        learned = one("select count(*) n from rule_candidates where hospital_id=%s and status='approved'")["n"]
        cand = one("select count(*) n from rule_candidates where hospital_id=%s and status in ('proposed','backtested','needs_author')")["n"]
        frozen = c.execute("""select metrics->'final_filed'->>'catch_rate_rupees' as r from replay_runs where hospital_id=%s and frozen
                              order by frozen_at desc limit 1""", (h,)).fetchone()
        calls = one("select count(*) n from model_calls where hospital_id=%s")["n"]
        audit = one("select count(*) n from access_log where hospital_id=%s")["n"]
        hs = c.execute("select settings from hospitals where id=%s", (h,)).fetchone()["settings"] or {}
        payer_rules = one("select coalesce(sum(jsonb_array_length(coalesce(rules->'scrubber_rules','[]'))),0) n from payers where hospital_id=%s")["n"]
        cases = _cases(c, h)
        need = needs(c, h)
        feed = c.execute("""select * from (
                              select e.created_at, 'engine' as who, e.name as what, e.case_id, cs.case_number, pt.full_name as patient
                              from events e left join cases cs on cs.id=e.case_id left join patients pt on pt.id=cs.patient_id
                              where e.hospital_id=%(h)s and (cs.import_id is null or e.case_id is null)
                              union all
                              select e.created_at, coalesce(e.actor_role::text, 'engine'), e.event, e.case_id, cs.case_number, pt.full_name
                              from case_events e join cases cs on cs.id=e.case_id join patients pt on pt.id=cs.patient_id
                              where e.hospital_id=%(h)s and cs.import_id is null) z order by created_at desc limit 40""", {"h": h}).fetchall()
        checked = sum(1 for x in cases if x["checked"])
        clean = sum(1 for x in cases if x["checked"] and x["open_flags"] == 0)
        # pre-auth outcomes and waits, from real events and clocks
        pa = one("""select count(*) filter (where event='preauth_approved' or (from_stage='preauth_pending' and to_stage='in_treatment')) ok,
                    count(*) filter (where to_stage='preauth_query') q from case_events x where hospital_id=%s""")
        waits = c.execute("""select kind, percentile_cont(0.5) within group (order by extract(epoch from stopped_at - started_at) / 60) m,
                             count(*) n, count(*) filter (where stopped_at - started_at <= interval '60 minutes') in60
                             from clocks where hospital_id=%s and stopped_at is not null group by kind""", (h,)).fetchall()
    rules_in_force = len(rules_engine.layers("insurer")) + int(payer_rules) + len((hs.get("scrubber_rules") or []))
    waiting = lambda eng: sum(1 for x in need if x["engine"] == eng)
    counts = {s: 0 for s in STATUSES}
    for x in cases:
        counts[x["status"]] += 1
    acted = (fl["auto"] or 0) + (fl["person"] or 0)
    w = {r["kind"]: r for r in waits}
    return {
        "mode": hs.get("runMode") or "assist",
        "engines": {
            "ingestion": {"v": ing["pages"], "l": "pages read", "d": f"{fields['n']:,} fields, each with its page", "waiting": waiting("ingestion")},
            "record": {"v": rec["n"], "l": "claim versions", "d": f"{rec['locked']:,} locked on filing", "waiting": 0},
            "scrubber": {"v": fl["n"], "l": "red flags found",
                         "d": f"Catch rate {float(frozen['r']) * 100:.0f}% on back-test" if frozen and frozen["r"] else f"{checked} claims checked",
                         "waiting": 0},
            "resolution": {"v": f"{(fl['auto'] or 0) / acted * 100:.0f}%" if acted else "—", "l": "cleared with no person",
                           "d": f"{signs:,} named sign-offs", "waiting": waiting("resolution")},
            "tracking": {"v": filed, "l": "filings with a receipt", "d": f"{counts['Filed'] + counts['Queried']} with payers now", "waiting": waiting("tracking")},
            "query": {"v": replies["sent"] or 0, "l": "replies sent", "d": f"{open_q} open now", "waiting": waiting("query")},
            "knowledge": {"v": rules_in_force + learned, "l": "rules in force", "d": f"{ded:,} deductions on record", "waiting": cand},
        },
        "loops": {"files": checked, "clean": clean, "replies": replies["sent"] or 0, "queries": replies["queries"] or 0, "again": again,
                  "outcomes": outcomes, "learned": learned},
        "foundation": {"calls": calls, "audit": audit, "access": "By role"},
        "statuses": counts,
        "needs": need[:5], "needs_total": len(need), "feed": feed,
        "kpis": {
            "preauth_no_query": (pa["ok"] / (pa["ok"] + pa["q"])) if (pa["ok"] or 0) + (pa["q"] or 0) else None,
            "preauth_decided": (pa["ok"] or 0) + (pa["q"] or 0),
            "preauth_wait_min": w.get("preauth", {}).get("m"), "preauth_in60": (w["preauth"]["in60"] / w["preauth"]["n"]) if "preauth" in w else None,
            "flags_auto": (fl["auto"] or 0) / acted if acted else None, "flags_acted": acted, "flags_auto_n": fl["auto"] or 0,
            "final_wait_min": w.get("discharge", {}).get("m"),
        },
    }


@router.get("/needs")
def needs_route(user: User = Depends(current_user)):
    with tx() as c:
        return needs(c, user.hospital_id)


# ---------------------------------------------------------------- Claims
def next_step(x: dict, open_need: dict | None) -> dict:
    if open_need:
        return {"who": open_need["role"], "t": open_need["title"]}
    return {"Draft": {"who": "engine", "t": "Reading the documents"}, "Scrubbed": {"who": "desk", "t": "Clear the flags and sign off"},
            "Ready": {"who": "desk", "t": "File with the payer"}, "Filed": {"who": "payer", "t": "Decision from the payer"},
            "Queried": {"who": "desk", "t": "Reply to the payer's query"}, "Approved": {"who": "payer", "t": "Settlement"},
            "Settled": {"who": "accounts", "t": "Match the bank credit"}, "Reconciled": {"who": "none", "t": "Done"},
            "Denied": {"who": "none", "t": "Closed"}}[x["status"]]


@router.get("/claims")
def claims(scope: str = "live", user: User = Depends(current_user)):
    with tx() as c:
        rows = _cases(c, user.hospital_id, scope)
        need = needs(c, user.hospital_id)
    first = {}
    for n in need:
        if n["case_id"] and n["case_id"] not in first:
            first[n["case_id"]] = n
    for r in rows:
        r["next"] = next_step(r, first.get(r["id"]))
        r["held"] = False
    counts = {s: 0 for s in STATUSES}
    for r in rows:
        counts[r["status"]] += 1
    return {"claims": rows, "statuses": counts}


@router.get("/claims/{case_id}")
def claim(case_id: str, user: User = Depends(current_user)):
    h = user.hospital_id
    with tx() as c:
        rows = _cases(c, h, "all", case_id)
        if not rows:
            raise HTTPException(404, "Claim not found")
        x = rows[0]
        q = lambda sql: c.execute(sql, {"c": case_id, "h": h}).fetchall()
        x["events"] = q("""select 'case' as src, event as name, from_stage::text, to_stage::text, actor_role::text as who, note, payload, created_at from case_events
                           where case_id=%(c)s union all select 'engine', name, null, null, 'engine', null, payload, created_at from events
                           where case_id=%(c)s order by created_at desc limit 200""")
        x["documents"] = q("""select d.id, d.filename, d.doc_type, d.pages, d.mime, d.channel, d.effective_at, d.link_method, d.link_confidence, d.read_method,
                              (select min(quality) from document_pages p where p.document_id=d.id) as quality,
                              (select json_agg(json_build_object('id', f.id, 'name', f.name, 'value', f.value, 'page', f.page, 'confidence', f.confidence,
                                      'needs_review', f.needs_review, 'confirmed', f.confirmed, 'bbox', f.bbox) order by f.page, f.name)
                               from extracted_fields f where f.document_id=d.id) as fields
                              from documents d where d.case_id=%(c)s order by d.effective_at nulls last, d.created_at""")
        x["versions"] = q("""select version, stage, reason, hash, prev_hash, locked, filing, actor_role, created_at,
                             (select count(*) from jsonb_array_elements(coalesce(changed,'[]'::jsonb))) as changes, changed
                             from claim_versions where case_id=%(c)s order by version desc""")
        run = c.execute("select summary, created_at, stage from check_runs where case_id=%s order by created_at desc limit 1", (case_id,)).fetchone()
        x["scrub"] = {"at": run["created_at"], "stage": run["stage"], "status": run["summary"].get("status"),
                      "query_risk": run["summary"].get("query_risk"), "rulebook": run["summary"].get("rulebook"),
                      "results": [r for r in run["summary"].get("results", []) if r.get("level") in ("red", "amber")]} if run else None
        x["flags"] = q("""select id, rule_id, severity, family, title, detail, route, status, desk_action, desk_reason, rupee_impact, likelihood,
                          first_seen_at, resolved_at from flags where case_id=%(c)s order by status='open' desc, severity, first_seen_at""")
        x["fixes"] = q("select rule_id, fix_type, created_at from fixes where case_id=%(c)s order by created_at desc")
        x["signoffs"] = q("select stage, version, signed_name, signed_role, checks_status, query_risk, accepted_risk, created_at from signoffs where case_id=%(c)s order by id desc")
        x["clocks"] = q("select kind, started_at, due_at, stopped_at, breached, source from clocks where case_id=%(c)s order by started_at")
        x["payer_events"] = q("select kind, amount, reference, received_at, source from payer_events where case_id=%(c)s order by received_at")
        x["deductions"] = q("select amount, reason_text, reason_code, cause from deductions where case_id=%(c)s order by amount desc")
        x["packets"] = q("select id, stage, claim_version, manifest_sha256, created_at from packets where case_id=%(c)s order by created_at desc")
        x["messages"] = q("""select kind, template, to_address, status, error, created_at from outbound_messages where case_id=%(c)s
                             order by created_at desc limit 50""")
        x["payments"] = q("select amount, tds, utr, match_method, status, created_at from payments where case_id=%(c)s")
        x["queries"] = q("""select query_ref, round_no, ask_no, text, label, status, created_at from query_asks where case_id=%(c)s
                            order by round_no, ask_no""")
        x["payer_queries"] = q("""select id, stage::text stage, query_text, status::text status, received_at from queries
                                  where case_id=%(c)s order by received_at desc""")
        x["replies"] = q("""select id, body, signoff_role, query_ref, round_no, draft_version, subject, signed_name, signed_at, sent_at, outcome, created_at
                            from query_replies where case_id=%(c)s order by created_at desc""")
        x["outcome"] = c.execute("select * from claim_outcomes where case_id=%s", (case_id,)).fetchone()
        x["rules_for_payer"] = len(rules_engine.layers("insurer", None, ((c.execute("select rules from payers where id=%s", (x["payer_id"],)).fetchone()
                                                                       or {}).get("rules") or {}).get("scrubber_rules"))) if x["payer_id"] else None
        x["needs"] = needs(c, h, case_id)
    x["next"] = next_step(x, x["needs"][0] if x["needs"] else None)
    x["steps"] = steps(x)
    x["allowed_events"] = sm.allowed_events(x["stage"], user.role)
    x["doc_types"] = intake.DOC_TYPES
    return x


def steps(x: dict) -> list[dict]:
    """The claim's journey as the sandbox draws it: done, now, or still to come."""
    order = ["Draft", "Scrubbed", "Ready", "Filed", "Approved", "Settled", "Reconciled"]
    cur = x["status"]
    if cur == "Queried":
        cur_i = order.index("Filed")
    elif cur == "Denied":
        return [{"l": s, "st": "done" if i < 4 else ""} for i, s in enumerate(order[:4])] + [{"l": "Denied", "st": "bad"}]
    else:
        cur_i = order.index(cur)
    return [{"l": s, "st": "done" if i < cur_i else ("now" if i == cur_i else ""),
             "note": "Queried" if (s == "Filed" and cur == "Queried") else ""} for i, s in enumerate(order)]
