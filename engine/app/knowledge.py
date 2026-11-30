"""Engine 7, Knowledge (29 Nov architecture, section 15): learn from what payers actually cut.

1. Outcome rows. Every deduction becomes a row marked predicted (a pre-filing flag pointed at its reason) or
   missed. Replay writes them from a run's final-filing predictions; live claims from the last pre-filing check.
2. Nightly grouping. Missed preventable deductions are grouped by payer, reason code, procedure and the words the
   payer used. A group that recurs 3 or more times in 90 days becomes a rule candidate.
3. Candidates. Patterns the data can state are drafted as a payer-layer rule with fixtures (a non-payable item the
   payer names, a document the payer asks for, a stay longer than the payer accepts). Clinical reasons
   (NOT_MEDICALLY_JUSTIFIED) and anything else are never drafted by the machine: they wait for a person.
4. Backtest. A candidate is run over every past claim at its final-filing cursor: how many of the group it would
   have caught, how often it fires on claims the payer did not cut that way, rupees. A person approves or rejects;
   an approved rule goes into the payer's layer through the same validation as a hand-written one.
5. Monthly time test. Catch rate by settlement month, kept per rulebook, so drift shows.
"""
from __future__ import annotations

import hashlib
import re
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from psycopg.types.json import Jsonb
from pydantic import BaseModel

from . import checks, jobs, rules_engine
from .auth import User, current_user
from .db import tx
from .replay import IST, _staff, _uid, explains, rulebook, wilson

router = APIRouter(prefix="/knowledge", tags=["knowledge"])
WINDOW_DAYS, MIN_ROWS = 90, 3
BILLING_CODES = {"NON_PAYABLE", "TARIFF_OR_PACKAGE_DIFF", "ROOM_RENT_EXCESS", "PROPORTIONATE", "AGREED_DISCOUNT", "COPAY"}
DOC_WORDS = ["ecg", "echo", "xray", "usg", "ultrasound", "mri", "biometry", "histopathology", "cbc", "lft", "kft", "hba1c",
             "angiography", "consent", "prescription", "invoice", "sticker", "indoor", "icp", "fir", "mlc", "audiometry"]
GENERIC_DOC = {"report", "reports", "submitted", "provided", "enclosed", "document", "documents", "established", "fitness",
               "pre", "post", "operative", "copy", "original", "papers", "case", "required", "mandatory"}
STOP = set("""a an the of on in for to and or as per by with not no is are be been was were this that these those
from at it its any all charges charge amount rs inr deducted deduction payable paid claim claims policy item items
being has have only""".split())


def signature(reason_text: str) -> str:
    """The payer's words that carry the reason, in a stable order (numbers and filler dropped)."""
    words = [w for w in re.findall(r"[a-z]+", (reason_text or "").lower()) if len(w) > 2 and w not in STOP]
    return " ".join(sorted(set(words))[:6])


def group_key(payer_id, code: str, procedure: str | None, sig: str) -> str:
    return hashlib.sha256(f"{payer_id}|{code}|{procedure or '-'}|{sig}".encode()).hexdigest()[:20]


# ---------------------------------------------------------------- 1. outcome rows
def record_outcomes(c, case_id: str, flags: list[dict], source: str) -> int:
    case = c.execute("""select cs.hospital_id, cs.payer_id, cs.procedure_id, o.settled_on from cases cs
                        left join claim_outcomes o on o.case_id=cs.id where cs.id=%s""", (case_id,)).fetchone()
    ded = c.execute("""select d.id, d.amount, d.reason_code, d.cause, d.reason_text, coalesce(o.settled_on, e.received_at::date) as on_
                       from deductions d left join payer_events e on e.id=d.payer_event_id
                       left join claim_outcomes o on o.case_id=d.case_id where d.case_id=%s""", (case_id,)).fetchall()
    n = 0
    for d in ded:
        by = sorted({f["rule_id"] for f in flags if explains(f["rule_id"], d["reason_code"], d["reason_text"], f)})
        sig = signature(d["reason_text"])
        proc = None if d["reason_code"] in BILLING_CODES else case["procedure_id"]      # a billing cut doesn't depend on the surgery
        key = group_key(case["payer_id"], d["reason_code"], proc, sig) if not by and d["cause"] == "preventable" else None
        c.execute("""insert into outcome_rows (hospital_id, case_id, deduction_id, payer_id, procedure_id, reason_code, cause, amount,
                     reason_text, occurred_on, predicted, predicted_by, source, group_key)
                     values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                     on conflict (deduction_id, source) do update set predicted=excluded.predicted, predicted_by=excluded.predicted_by,
                     group_key=excluded.group_key""",
                  (case["hospital_id"], case_id, d["id"], case["payer_id"], proc, d["reason_code"], d["cause"], d["amount"],
                   d["reason_text"], d["on_"] or date.today(), bool(by), by, source, key))
        n += 1
    return n


def record_live(c, hospital_id: str) -> int:
    """Live claims with deductions and no outcome rows: judged by the last pre-filing check before the claim was filed."""
    rows = c.execute("""select distinct d.case_id from deductions d join cases cs on cs.id=d.case_id
                        where cs.hospital_id=%s and cs.import_id is null
                        and not exists (select 1 from outcome_rows r where r.deduction_id=d.id and r.source='live')""", (hospital_id,)).fetchall()
    n = 0
    for r in rows:
        run = c.execute("""select summary from check_runs where case_id=%s and stage in ('claim','discharge')
                           order by created_at desc limit 1""", (r["case_id"],)).fetchone()
        flags = [x for x in ((run or {}).get("summary") or {}).get("results", []) if x.get("level") in ("red", "amber")]
        n += record_outcomes(c, str(r["case_id"]), flags, "live")
    return n


# ---------------------------------------------------------------- 2. grouping
def regroup(c, hospital_id: str, today: date) -> list[dict]:
    since = today - timedelta(days=WINDOW_DAYS)
    rows = c.execute("""select group_key, payer_id, reason_code, procedure_id, min(reason_text) as sample, count(*) n, sum(amount) rupees,
                        min(occurred_on) first_seen, max(occurred_on) last_seen
                        from outcome_rows where hospital_id=%s and not predicted and group_key is not null
                        and occurred_on between %s and %s group by 1,2,3,4""", (hospital_id, since, today)).fetchall()
    out = []
    for r in rows:
        g = c.execute("""insert into missed_groups (hospital_id, group_key, payer_id, reason_code, procedure_id, signature, rows_90d, rupees_90d,
                         first_seen, last_seen) values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                         on conflict (hospital_id, group_key) do update set rows_90d=excluded.rows_90d, rupees_90d=excluded.rupees_90d,
                         first_seen=least(missed_groups.first_seen, excluded.first_seen), last_seen=excluded.last_seen, updated_at=now()
                         returning *""",
                      (hospital_id, r["group_key"], r["payer_id"], r["reason_code"], r["procedure_id"], signature(r["sample"]),
                       r["n"], r["rupees"], r["first_seen"], r["last_seen"])).fetchone()
        out.append(g)
    c.execute("""update missed_groups set rows_90d=0, rupees_90d=0, updated_at=now() where hospital_id=%s and group_key <> all(%s)""",
              (hospital_id, [r["group_key"] for r in rows] or [""]))
    return out


# ---------------------------------------------------------------- 3. candidates
def _ctx_at_filing(c, case_id: str, hospital_id: str) -> dict | None:
    cs = c.execute("select discharged_at, admitted_at from cases where id=%s", (case_id,)).fetchone()
    at = (cs["discharged_at"] or cs["admitted_at"])
    if not at:
        return None
    at = at.astimezone(IST).replace(hour=23, minute=59, second=59)
    u = User(id="00000000-0000-0000-0000-000000000000", hospital_id=hospital_id, role="admin", full_name="Knowledge")
    return checks.run(c, case_id, u, "claim", trigger="knowledge", as_of=at, persist=False)["_ctx"]


def _fixture(ctx: dict, keys: tuple) -> dict:
    """The smallest context a fixture needs: only the keys the rule reads, as plain JSON values."""
    out: dict = {}
    for k in keys:
        top, _, sub = k.partition(".")
        v = ctx.get(top) if not sub else (ctx.get(top) or {}).get(sub)
        if top == "record" and isinstance(v, str):
            v = v[:300]                            # enough to show what is (and isn't) on record
        if sub:
            out.setdefault(top, {})[sub] = v
        else:
            out[top] = v
    return out


def _common_words(texts: list[str], sig: str) -> list[str]:
    """Words of the payer's reason that appear in every claim's text (bill or record), longest first."""
    cands = sorted({w for w in sig.split() if len(w) > 2}, key=len, reverse=True)
    return [w for w in cands if texts and all(w in (t or "") for t in texts)]


def draft(c, g: dict) -> tuple[dict | None, str]:
    """A rule for the group, or None with the reason a person must write it."""
    hid = str(g["hospital_id"])
    rows = c.execute("""select distinct case_id from outcome_rows where hospital_id=%s and group_key=%s and not predicted""",
                     (hid, g["group_key"])).fetchall()
    ctxs = [x for x in (_ctx_at_filing(c, str(r["case_id"]), hid) for r in rows) if x]
    payer = (c.execute("select name from payers where id=%s", (g["payer_id"],)).fetchone() or {}).get("name") if g["payer_id"] else None
    if not ctxs or not payer:
        return None, "no claims to learn from"
    code, proc = g["reason_code"], g["procedure_id"]
    rid = f"learned.{code.lower()}.{g['group_key'][:8]}"
    base = {"id": rid, "level": "amber", "source": f"Learned from {g['rows_90d']} deductions by {payer} in 90 days ({g['signature']})",
            "learned_from": str(g["id"])}
    if code in ("NOT_MEDICALLY_JUSTIFIED",):
        return None, "clinical reasons are written by the clinical team, never drafted from data"
    if code in ("NON_PAYABLE", "TARIFF_OR_PACKAGE_DIFF"):
        words = _common_words([x["bill"].get("text") for x in ctxs], g["signature"])
        if not words:
            return None, "the payer's words don't appear on the bills; a person must say which line it was"
        w = words[0]
        rule = {**base, "family": "billing", "when": f'payer == "{payer}" and has(bill.text, "{w}")',
                "title": f"{payer} has cut '{w}' lines {g['rows_90d']} times in 90 days",
                "fix": f"Move the '{w}' line to the family's bill, or attach the MoU clause that covers it"}
        keys = ("payer", "bill.text")
    elif code == "DOCUMENT_MISSING":
        sig = g["signature"].split()
        known = [w for w in DOC_WORDS if w in sig]                 # a named document first (ECG, USG, biometry...)
        rest = [w for w in sorted(sig, key=len, reverse=True) if w not in known and w not in GENERIC_DOC]
        words = [w for w in known + rest if all(w not in (x.get("record") or "") for x in ctxs)]
        if not words:
            return None, "can't tell which document from the payer's words"
        w = words[0]
        cond = f'payer == "{payer}"' + (f' and case.procedure == "{proc}"' if proc else "")
        rule = {**base, "family": "document", "when": f'{cond} and not has(record, "{w}")',
                "title": f"{payer} asks for the {w} {'for ' + proc + ' ' if proc else ''}(cut {g['rows_90d']} times in 90 days)",
                "fix": f"Attach the {w} report"}
        keys = ("payer", "case.procedure", "record")
    elif code == "EXCESS_LOS" and proc:
        n = min(x["case"]["los"] for x in ctxs if x["case"].get("los") is not None) - 1
        rule = {**base, "family": "clinical", "level": "amber", "when": f'payer == "{payer}" and case.procedure == "{proc}" and case.los > {n}',
                "title": f"{payer} has cut stays over {n} days for {proc} ({g['rows_90d']} times in 90 days)",
                "fix": "Treating doctor documents why the stay was longer"}
        keys = ("payer", "case.procedure", "case.los")
    else:
        return None, f"{code} deductions aren't drafted automatically"
    fail = [_fixture(x, keys) for x in ctxs[:3]]
    passed = None
    for r in c.execute("""select cs.id from cases cs where cs.hospital_id=%s and cs.payer_id is distinct from %s
                          and cs.discharged_at is not null order by cs.admitted_at limit 5""", (hid, g["payer_id"])).fetchall():
        x = _ctx_at_filing(c, str(r["id"]), hid)
        if x and not rules_engine.evaluate(rule["when"], x):
            passed = _fixture(x, keys)
            break
    rule["fixtures"] = {"fail": fail, "pass": [passed or _fixture({"payer": "Some other payer", "bill": {"text": ""}, "record": "",
                                                                   "case": {"procedure": "other", "los": 0}}, keys)]}
    return rule, f"{g['rows_90d']} missed {code} deductions by {payer} with the same wording"


def propose(c, hospital_id: str) -> int:
    n = 0
    for g in c.execute("""select * from missed_groups g where hospital_id=%s and rows_90d >= %s and not exists
                          (select 1 from rule_candidates r where r.group_id=g.id and r.status in ('proposed','backtested','needs_author','approved'))""",
                       (hospital_id, MIN_ROWS)).fetchall():
        rule, why = draft(c, g)
        cand = c.execute("""insert into rule_candidates (hospital_id, group_id, rule, rationale, status) values (%s,%s,%s,%s,%s)
                            on conflict do nothing returning id""",
                         (hospital_id, g["id"], Jsonb(rule, dumps=_dumps) if rule else None, why, "proposed" if rule else "needs_author")).fetchone()
        if cand and rule:
            backtest(c, str(cand["id"]))
        n += bool(cand)
    return n


def _dumps(o):
    import json
    return json.dumps(o, default=lambda x: x.isoformat() if isinstance(x, (date, datetime)) else str(x))


# ---------------------------------------------------------------- 4. backtest
def backtest(c, candidate_id: str) -> dict:
    cand = c.execute("select r.*, g.payer_id, g.reason_code, g.group_key from rule_candidates r join missed_groups g on g.id=r.group_id where r.id=%s",
                     (candidate_id,)).fetchone()
    rule, hid = cand["rule"], str(cand["hospital_id"])
    problems = rules_engine.check_fixtures(rule)
    cases = c.execute("""select distinct cs.id from cases cs join deductions d on d.case_id=cs.id where cs.hospital_id=%s
                         union select cs.id from cases cs where cs.hospital_id=%s and cs.discharged_at is not null""", (hid, hid)).fetchall()
    group = {r["case_id"] for r in c.execute("select case_id from outcome_rows where hospital_id=%s and group_key=%s", (hid, cand["group_key"])).fetchall()}
    fired, hits, fp, rupees = 0, 0, 0, 0.0
    caught = set()
    for r in cases:
        x = _ctx_at_filing(c, str(r["id"]), hid)
        if not x or not rules_engine.evaluate(rule["when"], x):
            continue
        fired += 1
        ded = c.execute("select amount from deductions where case_id=%s and reason_code=%s", (r["id"], cand["reason_code"])).fetchall()
        if r["id"] in group or ded:
            hits += 1
            rupees += float(sum(d["amount"] for d in ded))
            if r["id"] in group:
                caught.add(r["id"])
        else:
            fp += 1
    res = {"claims_checked": len(cases), "fired": fired, "with_this_cut": hits, "without_it": fp,
           "precision": round(hits / fired, 3) if fired else None, "precision_ci": wilson(hits, fired),
           "group_caught": len(caught), "group_size": len(group), "rupees": round(rupees), "fixture_problems": problems,
           "rulebook": rulebook(), "at": datetime.now(timezone.utc).isoformat()}
    c.execute("update rule_candidates set backtest=%s, status='backtested' where id=%s", (Jsonb(res), candidate_id))
    return res


# ---------------------------------------------------------------- 5. time test
def time_test(c, hospital_id: str) -> list[dict]:
    rows = c.execute("""select date_trunc('month', occurred_on)::date m, sum(amount) total, sum(amount) filter (where predicted) caught,
                        count(*) n, count(*) filter (where predicted) k
                        from outcome_rows where hospital_id=%s and cause='preventable' group by 1 order by 1""", (hospital_id,)).fetchall()
    rb = rulebook()
    out = []
    for r in rows:
        m = {"deductions": r["n"], "caught": r["k"], "rupees": float(r["total"] or 0), "rupees_caught": float(r["caught"] or 0),
             "catch_rate_rupees": round(float(r["caught"] or 0) / float(r["total"]), 3) if r["total"] else None, "ci": wilson(r["k"], r["n"])}
        c.execute("""insert into time_tests (hospital_id, month, rulebook, metrics) values (%s,%s,%s,%s)
                     on conflict (hospital_id, month, rulebook) do update set metrics=excluded.metrics""", (hospital_id, r["m"], rb, Jsonb(m)))
        out.append({"month": r["m"], **m})
    for a, b in zip(out, out[1:]):
        if a["catch_rate_rupees"] is not None and b["catch_rate_rupees"] is not None and a["catch_rate_rupees"] - b["catch_rate_rupees"] > 0.10:
            b["drift"] = f"catch rate fell {round((a['catch_rate_rupees'] - b['catch_rate_rupees']) * 100)} points from the month before"
    return out


# ---------------------------------------------------------------- nightly
@jobs.handler("knowledge.nightly")
def nightly(c, job):
    hid = str(job["hospital_id"])
    today = date.fromisoformat(job["payload"]["today"]) if job["payload"].get("today") else datetime.now(IST).date()
    live = record_live(c, hid)
    groups = regroup(c, hid, today)
    new = propose(c, hid)
    months = time_test(c, hid)
    return {"live_rows": live, "groups": len(groups), "new_candidates": new, "months": len(months)}


def schedule_nightly(c, hospital_id: str, today: date | None = None) -> int | None:
    """One nightly job per hospital per day (the worker calls this; the key makes repeats free)."""
    d = today or datetime.now(IST).date()
    return jobs.enqueue(c, hospital_id=hospital_id, engine="knowledge", kind="knowledge.nightly", payload={"today": d.isoformat()},
                        run_mode="replay", run_after=datetime.combine(d, time(2, 0), tzinfo=IST) if today is None else None,
                        key=f"nightly:{hospital_id}:{d}")


# ---------------------------------------------------------------- routes
@router.post("/run")
def run_now(today: date | None = None, user: User = Depends(current_user)):
    _staff(user)
    with tx() as c:
        c.execute("delete from jobs where idempotency_key=%s and status in ('done','dead')", (f"nightly:{user.hospital_id}:{today or datetime.now(IST).date()}",))
        schedule_nightly(c, user.hospital_id, today or datetime.now(IST).date())
    jobs.run_pending(user.hospital_id, ignore_delay=True)
    return summary(user)


@router.get("/summary")
def summary(user: User = Depends(current_user)):
    _staff(user, write=False)
    with tx() as c:
        tot = c.execute("""select count(*) n, count(*) filter (where predicted) k, coalesce(sum(amount) filter (where cause='preventable'),0) prev,
                           coalesce(sum(amount) filter (where cause='preventable' and predicted),0) prev_caught
                           from outcome_rows where hospital_id=%s""", (user.hospital_id,)).fetchone()
        groups = c.execute("""select g.*, p.name as payer, (select count(*) from rule_candidates r where r.group_id=g.id) candidates
                              from missed_groups g left join payers p on p.id=g.payer_id where g.hospital_id=%s and g.rows_90d > 0
                              order by g.rupees_90d desc""", (user.hospital_id,)).fetchall()
        cands = c.execute("""select r.id, r.rule, r.rationale, r.status, r.backtest, r.decision_note, r.created_at, g.reason_code, g.signature,
                             g.rows_90d, g.rupees_90d, p.name as payer from rule_candidates r join missed_groups g on g.id=r.group_id
                             left join payers p on p.id=g.payer_id where r.hospital_id=%s order by r.created_at desc""", (user.hospital_id,)).fetchall()
        months = c.execute("""select month, metrics from time_tests where hospital_id=%s and rulebook=%s order by month""",
                           (user.hospital_id, rulebook())).fetchall()
    return {"totals": tot, "groups": groups, "candidates": cands, "months": months, "min_rows": MIN_ROWS, "window_days": WINDOW_DAYS}


@router.post("/candidates/{cid}/backtest")
def rerun_backtest(cid: str, user: User = Depends(current_user)):
    _staff(user)
    with tx() as c:
        if not c.execute("select 1 from rule_candidates where id=%s and hospital_id=%s and rule is not null", (cid, user.hospital_id)).fetchone():
            raise HTTPException(404, "Candidate not found")
        return backtest(c, cid)


class DecisionIn(BaseModel):
    approve: bool
    note: str = ""
    rule: dict | None = None          # an edited rule (reviewer changed the wording or the expression)


@router.post("/candidates/{cid}/decide")
def decide(cid: str, body: DecisionIn, user: User = Depends(current_user)):
    """Approve: the rule goes into the payer's layer (same validation and fixtures as a hand-written rule).
    Rejecting needs a reason; it stays on record so the same group isn't proposed again."""
    if not (user.role in ("owner", "admin") or user.staff_role == "clinical_admin"):
        raise HTTPException(403, "An operator, the hospital admin or a clinical admin decides rules")
    if not body.approve and not body.note.strip():
        raise HTTPException(422, "Say why it is rejected")
    with tx() as c:
        cand = c.execute("""select r.*, g.payer_id from rule_candidates r join missed_groups g on g.id=r.group_id
                            where r.id=%s and r.hospital_id=%s""", (cid, user.hospital_id)).fetchone()
        if not cand:
            raise HTTPException(404, "Candidate not found")
        if cand["status"] in ("approved", "rejected"):
            raise HTTPException(409, "Already decided")
        rule = body.rule or cand["rule"]
        if body.approve:
            if not rule:
                raise HTTPException(422, "Write the rule first")
            if (rule.get("family") == "clinical" or "clinical" in rule.get("id", "")) and user.staff_role not in ("clinical_admin",) \
                    and user.role != "doctor":
                raise HTTPException(403, "Clinical rules are approved by a clinical admin")
            p = c.execute("select kind, rules from payers where id=%s", (cand["payer_id"],)).fetchone()
            layer = [r for r in ((p["rules"] or {}).get("scrubber_rules") or []) if r.get("id") != rule["id"]] + [rule]
            rules_engine._check_layer(layer, p["kind"])
            c.execute("update payers set rules = coalesce(rules,'{}') || jsonb_build_object('scrubber_rules', %s::jsonb) where id=%s",
                      (Jsonb(layer, dumps=_dumps), cand["payer_id"]))
        c.execute("""update rule_candidates set status=%s, rule=%s, decided_by=%s, decided_at=now(), decision_note=%s where id=%s""",
                  ("approved" if body.approve else "rejected", Jsonb(rule, dumps=_dumps) if rule else None, _uid(c, user), body.note, cid))
    return {"ok": True}
