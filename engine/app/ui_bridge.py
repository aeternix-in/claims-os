"""Bridge: the product UI's claim documents -> the engine's case model.

The product (web/src/demo-ui, served at /) keeps each claim as one JSON document in `ui_claims`. The engines
(reading, pre-flight, clinical defence, resolution, sign-off, claim versions, NHCX) work on `cases` and the
tables around it. `sync_claim` projects one UI claim into those tables, idempotently, inside the caller's
transaction, and records a claim version when anything changed.

Direction: UI document -> engine rows, always. The engine never edits the UI document here; engine results
(flags, confidence, sign-off) are read by the UI through the engine's own endpoints.

The bridge must never lose a save: put_claim calls `sync_claim_safely`, which runs in a savepoint and stores
any error on ui_claims.bridge_error instead of raising.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from decimal import Decimal

from psycopg.types.json import Jsonb

from . import versions
from .privacy import scrub_error

log = logging.getLogger("aeternix.bridge")

# UI checklist code -> engine document type
DOC_TYPE = {
    "id-proof": "id_proof", "preauth-form": "preauth_form", "admission-note": "admission_note",
    "investigations": "investigation", "consultation-notes": "prescription", "scheme-referral": "referral",
    "past-records": "other", "mlc": "other", "case-papers": "icu_chart", "implant-invoice": "implant_invoice",
    "pharmacy-bills": "bill", "final-bill": "bill", "discharge-summary": "discharge_summary", "consents": "consent",
    "original-receipts": "bill", "claim-form": "other", "policy-card": "policy_card",
}
ATTACHED = {"received", "verified"}
STAGES = {"admitted", "preauth", "preauth_pending", "preauth_query", "denied", "in_treatment", "discharge",
          "discharge_pending", "discharge_query", "discharged", "claim", "submitted", "claim_query", "settled",
          "rejected", "paid", "closed"}
# UI stage moves that send something to the payer -> the engine's filing event (its version is locked)
FILING_INTO = {"preauth_pending": "submit_preauth", "discharge_pending": "request_final_auth", "submitted": "submit_claim"}
FILING_MOVES = {(old, new): ev for new, ev in FILING_INTO.items() for old in STAGES if old != new
                and old not in ("preauth_pending", "discharge_pending", "submitted")}
FILING_STAGE = {"submit_preauth": "preauth", "request_final_auth": "discharge", "submit_claim": "claim"}
ROOM = {"general": "general", "twin": "twin", "single": "single", "deluxe": "deluxe", "icu": "icu"}   # same names both sides


def _ts(ms) -> datetime | None:
    if ms in (None, "", 0):
        return None
    try:
        return datetime.fromtimestamp(float(ms) / 1000, tz=timezone.utc)
    except (TypeError, ValueError, OSError):
        return None


def _num(x):
    if x is None or x == "":
        return None
    try:
        return Decimal(str(x))
    except Exception:
        return None


def payer_rules(ui_rules: dict | None) -> dict:
    """UI payer rules (camelCase) -> engine payer rules (snake_case, read by billing.rules_from and the scrubber)."""
    r = ui_rules or {}
    out = {
        "basis": r.get("basis", "itemised"), "mou_discount_pct": r.get("mouDiscountPct", 0),
        "discount_excludes": r.get("discountExcludes", ["pharmacy", "implants"]),
        "applies_proportionate": r.get("appliesProportionate", True), "package_rates": r.get("packageRates", {}),
        "tds_pct": r.get("tdsPct", 10),
    }
    if r.get("claimFileWindowDays"):
        out["claim_file_window_days"] = r["claimFileWindowDays"]
    if r.get("queryRiskThreshold") is not None:
        out["query_risk_threshold"] = r["queryRiskThreshold"]
    return out


def _payer(c, hospital_id: str, insurer_id: str | None, state: dict) -> str | None:
    if not insurer_id:
        return None
    ins = next((i for i in (state.get("insurers") or []) if i.get("id") == insurer_id), {}) if isinstance(
        state.get("insurers"), list) else (state.get("insurers") or {}).get(insurer_id, {})
    rules = payer_rules((state.get("rules") or {}).get(insurer_id))
    kind = "scheme" if ins.get("kind") == "scheme" else "insurer"
    name = ins.get("name") or insurer_id
    row = c.execute("select id from payers where hospital_id=%s and ui_insurer_id=%s", (hospital_id, insurer_id)).fetchone()
    if row:
        c.execute("update payers set name=%s, kind=%s, rules=%s where id=%s", (name, kind, Jsonb(rules), row["id"]))
        return row["id"]
    # adopt an existing payer with the same name (seeded or made on /classic) before creating one
    row = c.execute("select id from payers where hospital_id=%s and ui_insurer_id is null and lower(name)=lower(%s)",
                    (hospital_id, name)).fetchone()
    if row:
        c.execute("update payers set ui_insurer_id=%s, kind=%s, rules=%s where id=%s", (insurer_id, kind, Jsonb(rules), row["id"]))
        return row["id"]
    return c.execute("insert into payers (hospital_id, name, kind, rules, ui_insurer_id) values (%s,%s,%s,%s,%s) returning id",
                     (hospital_id, name, kind, Jsonb(rules), insurer_id)).fetchone()["id"]


def _patient(c, hospital_id: str, doc: dict, existing: str | None) -> str:
    p = doc.get("patient") or {}
    vals = (p.get("name") or "Unknown", (p.get("sex") or None), p.get("phone"), doc.get("uhid"))
    if existing:
        c.execute("update patients set full_name=%s, sex=%s, phone=%s, uhid=%s where id=%s", (*vals, existing))
        return existing
    return c.execute("insert into patients (hospital_id, full_name, sex, phone, uhid) values (%s,%s,%s,%s,%s) returning id",
                     (hospital_id, *vals)).fetchone()["id"]


def _policy(c, hospital_id: str, patient_id: str, payer_id, doc: dict, existing: str | None):
    p = doc.get("policy") or {}
    if not payer_id:
        return existing
    vals = (patient_id, payer_id, p.get("policyNo") or "unknown", p.get("memberId"), _num(p.get("sumInsured")),
            _num(p.get("balance")), _num(p.get("copayPct")) or 0, _num(p.get("subLimit")), Jsonb(p.get("roomRule") or {"kind": "none"}),
            _ts(p.get("startDate")))
    if existing:
        c.execute("""update policies set patient_id=%s, payer_id=%s, policy_number=%s, member_id=%s, sum_insured=%s,
                     balance_available=%s, copay_pct=%s, sub_limit=%s, room_rule=%s, valid_from=%s where id=%s""", (*vals, existing))
        return existing
    return c.execute("""insert into policies (hospital_id, patient_id, payer_id, policy_number, member_id, sum_insured,
                        balance_available, copay_pct, sub_limit, room_rule, valid_from)
                        values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) returning id""", (hospital_id, *vals)).fetchone()["id"]


def _approved(doc: dict) -> Decimal | None:
    total = sum(Decimal(str(a.get("approved") or 0)) for a in doc.get("auths") or [] if a.get("status") in ("approved", "partial"))
    return total or None


def _settled(doc: dict):
    """The settlement letter's settled amount (before TDS), and the money actually matched in the bank."""
    letter = doc.get("letter") or {}
    received = sum(Decimal(str(p.get("amount") or 0)) for p in doc.get("payments") or [])
    return _num(letter.get("settled")), (received or None)


def checklist(doc: dict) -> list[dict]:
    return [{"code": d.get("code"), "type": DOC_TYPE.get(d.get("code"), "other"), "label": d.get("label") or d.get("code"),
             "stage": d.get("stage"), "required": bool(d.get("required")), "attached": d.get("status") in ATTACHED,
             "status": d.get("status"), "ui_doc_id": d.get("id")} for d in doc.get("docs") or []]


def _bill(c, hospital_id: str, case_id: str, doc: dict) -> bool:
    want = [(l.get("category") or "misc", (l.get("description") or l.get("label") or "Item")[:200], _num(l.get("qty")) or 0,
             _num(l.get("rate")) or 0, _num(l.get("mouRate")), bool(l.get("toPayer", True))) for l in doc.get("bill") or []]
    have = [(r["category"], r["description"], r["qty"], r["rate"], r["mou_rate"], r["to_payer"]) for r in c.execute(
        "select category, description, qty, rate, mou_rate, to_payer from bill_lines where case_id=%s order by position", (case_id,))]
    norm = lambda rows: [(a, b, Decimal(q).normalize(), Decimal(r).normalize(), Decimal(m).normalize() if m is not None else None, t)
                         for a, b, q, r, m, t in rows]
    if norm(want) == norm(have):
        return False
    c.execute("delete from bill_lines where case_id=%s", (case_id,))
    for i, (cat, desc, qty, rate, mou, to_payer) in enumerate(want):
        c.execute("""insert into bill_lines (hospital_id, case_id, position, category, description, qty, rate, mou_rate, to_payer)
                     values (%s,%s,%s,%s,%s,%s,%s,%s,%s)""", (hospital_id, case_id, i, cat, desc, qty, rate, mou, to_payer))
    return True


def _files(c, hospital_id: str, case_id: str, ui_claim_id: str, doc: dict) -> int:
    """UI uploads -> documents + pages + extracted fields (once per file)."""
    codes = {d.get("id"): d.get("code") for d in doc.get("docs") or []}
    rows = c.execute("""select f.* from ui_files f where f.hospital_id=%s and f.claim_id=%s and f.removed_at is null
                        and not exists (select 1 from documents d where d.ui_file_id = f.id)""",
                     (hospital_id, ui_claim_id)).fetchall()
    n = 0
    for f in rows:
        dtype = DOC_TYPE.get(codes.get(f["doc_id"]) or "", None) or f["doc_type"] or "other"
        dup = c.execute("select id from documents where hospital_id=%s and sha256=%s", (hospital_id, f["sha256"])).fetchone()
        if dup:      # the same file is already on the engine side (e.g. uploaded twice): link, don't duplicate
            continue
        pages = (f["text"] or "").split("\f") if f["text"] else []
        d = c.execute("""insert into documents (hospital_id, case_id, sha256, storage_path, filename, mime, doc_type, pages,
                         uploaded_by, read_method, type_confirmed, size_bytes, ui_file_id, ui_doc_id, ai_status)
                         values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,true,%s,%s,%s,%s) returning id""",
                      (hospital_id, case_id, f["sha256"], f["storage_path"], f["filename"], f["mime"], dtype, f["pages"] or len(pages),
                       f["uploaded_by"], f["read_method"], f["size_bytes"], f["id"], f["doc_id"], f.get("ai_status"))).fetchone()
        for i, t in enumerate(pages, start=1):
            c.execute("insert into document_pages (document_id, hospital_id, page, text, page_type) values (%s,%s,%s,%s,%s)",
                      (d["id"], hospital_id, i, t, dtype))
        for fl in f["fields"] or []:
            c.execute("""insert into extracted_fields (hospital_id, case_id, document_id, name, value, original_value, page,
                         start_pos, end_pos, snippet, method, confidence, quote, sources, flags, needs_review, reader)
                         values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                      (hospital_id, case_id, d["id"], fl.get("name"), fl.get("value"), fl.get("value"), fl.get("page") or 1,
                       fl.get("start"), fl.get("end"), fl.get("snippet"), fl.get("method") or "regex", fl.get("confidence"),
                       fl.get("quote"), Jsonb(fl.get("sources") or []), Jsonb(fl.get("flags") or []),
                       fl.get("needs_review"), fl.get("method")))
        n += 1
    return n


def sync_claim(c, *, hospital_id: str, ui_claim_id: str, actor_id: str | None = None, actor_role: str | None = None) -> dict:
    """Project one UI claim into the case model. Returns {case_id, created, changed, version}."""
    row = c.execute("select doc, version from ui_claims where hospital_id=%s and id=%s", (hospital_id, ui_claim_id)).fetchone()
    if not row:
        raise LookupError(f"UI claim {ui_claim_id} not found")
    doc = row["doc"]
    st = c.execute("select doc from ui_state where hospital_id=%s", (hospital_id,)).fetchone()
    state = (st or {}).get("doc") or {}
    case = c.execute("select * from cases where hospital_id=%s and ui_claim_id=%s for update", (hospital_id, ui_claim_id)).fetchone()

    payer_id = _payer(c, hospital_id, (doc.get("policy") or {}).get("insurerId"), state)
    patient_id = _patient(c, hospital_id, doc, case["patient_id"] if case else None)
    policy_id = _policy(c, hospital_id, patient_id, payer_id, doc, case["policy_id"] if case else None)
    stage = doc.get("stage") if doc.get("stage") in STAGES else "admitted"
    settled, received = _settled(doc)
    doctor = next((d.get("name") for d in (state.get("doctors") or []) if d.get("id") == doc.get("doctorId")), None) \
        if isinstance(state.get("doctors"), list) else None
    vals = dict(
        case_number=ui_claim_id, patient_id=patient_id, policy_id=policy_id, payer_id=payer_id, stage=stage,
        admitted_at=_ts(doc.get("admittedAt")) or datetime.now(timezone.utc), discharged_at=_ts(doc.get("dischargedAt")),
        treating_doctor=doctor, provisional_dx=doc.get("diagnosis"), icd10=doc.get("icd10"),
        estimate=_num((doc.get("estimate") or {}).get("total")), approved_amount=_approved(doc) or 0,
        billed_amount=_num(sum((l.get("qty") or 0) * (l.get("rate") or 0) for l in doc.get("bill") or [])) or 0,
        settled_amount=settled, received_amount=received or 0, procedure_id=doc.get("procedureId"),
        room_category=ROOM.get(doc.get("room") or ""), ui_checklist=Jsonb(checklist(doc)),
    )
    created = not case
    if case:
        sets = ", ".join(f"{k}=%({k})s" for k in vals)
        c.execute(f"update cases set {sets} where id=%(id)s", {**vals, "id": case["id"]})
        case_id = case["id"]
        if case["stage"] != stage:
            c.execute("""insert into case_events (hospital_id, case_id, event, from_stage, to_stage, actor_id, actor_role, payload)
                         values (%s,%s,'ui_stage',%s,%s,%s,%s,%s)""",
                      (hospital_id, case_id, case["stage"], stage, actor_id, actor_role, Jsonb({"ui_version": row["version"]})))
    else:
        from .run_mode import default_mode
        vals["run_mode"] = default_mode(c, hospital_id)
        cols = ", ".join(["hospital_id", "ui_claim_id", *vals])
        ph = ", ".join(["%(hospital_id)s", "%(ui_claim_id)s", *[f"%({k})s" for k in vals]])
        case_id = c.execute(f"insert into cases ({cols}) values ({ph}) returning id",
                            {**vals, "hospital_id": hospital_id, "ui_claim_id": ui_claim_id}).fetchone()["id"]
        c.execute("""insert into case_events (hospital_id, case_id, event, from_stage, to_stage, actor_id, actor_role, payload)
                     values (%s,%s,'ui_linked',null,%s,%s,%s,%s)""",
                  (hospital_id, case_id, stage, actor_id, actor_role, Jsonb({"ui_claim_id": ui_claim_id})))
    bill_changed = _bill(c, hospital_id, case_id, doc)
    files = _files(c, hospital_id, case_id, ui_claim_id, doc)
    filing = FILING_MOVES.get((case["stage"] if case else None, stage))
    v = versions.record(c, hospital_id=hospital_id, case_id=case_id,
                        reason=filing or ("ui_save" if not created else "ui_linked"), actor_id=actor_id, actor_role=actor_role)
    c.execute("update ui_claims set bridged_version=%s, bridge_error=null, bridged_at=now() where hospital_id=%s and id=%s",
              (row["version"], hospital_id, ui_claim_id))
    return {"case_id": str(case_id), "created": created, "changed": bool(v), "version": v["version"] if v else None,
            "bill_changed": bill_changed, "files_linked": files}


def sync_claim_safely(c, **kw) -> dict | None:
    """For put_claim and uploads: a bridge failure must not lose the user's save."""
    try:
        with c.transaction():                     # savepoint
            return sync_claim(c, **kw)
    except Exception as e:                        # noqa: BLE001 - recorded, not swallowed silently
        log.exception("bridge failed for %s", kw.get("ui_claim_id"))
        c.execute("update ui_claims set bridge_error=%s where hospital_id=%s and id=%s",
                  (scrub_error(e), kw.get("hospital_id"), kw.get("ui_claim_id")))
        return None


def case_for(c, hospital_id: str, ui_claim_id: str) -> str | None:
    r = c.execute("select id from cases where hospital_id=%s and ui_claim_id=%s", (hospital_id, ui_claim_id)).fetchone()
    return str(r["id"]) if r else None


# ---------------------------------------------------------------- routes
from fastapi import APIRouter, Depends, HTTPException  # noqa: E402

from .auth import User, current_user  # noqa: E402
from .db import tx  # noqa: E402

router = APIRouter(prefix="/ui/engine", tags=["ui bridge"])


@router.get("/{claim_id}")
def engine_view(claim_id: str, user: User = Depends(current_user)):
    """Which engine case a product claim maps to, and whether the bridge is up to date."""
    with tx() as c:
        u = c.execute("select version, bridged_version, bridge_error, bridged_at from ui_claims where hospital_id=%s and id=%s",
                      (user.hospital_id, claim_id)).fetchone()
        if not u:
            raise HTTPException(404, "Claim not found")
        cid = case_for(c, user.hospital_id, claim_id)
    return {"case_id": cid, "ui_version": u["version"], "bridged_version": u["bridged_version"],
            "in_sync": u["bridged_version"] == u["version"], "bridge_error": u["bridge_error"], "bridged_at": u["bridged_at"]}


def filing_gate(c, hospital_id: str, ui_claim_id: str, old_stage: str | None, new_stage: str | None) -> None:
    """Raise 422 when a UI save would send the claim to the payer without a current named sign-off."""
    from fastapi import HTTPException as _H
    from .config import get_settings
    from .resolution import latest_signoff
    ev = FILING_MOVES.get((old_stage, new_stage))
    if not ev or not get_settings().signoff_required:
        return
    case_id = case_for(c, hospital_id, ui_claim_id)
    if not case_id:
        return                                   # not bridged yet (bridge error): the save proceeds, the error is visible
    from .run_mode import needs_signoff
    if not needs_signoff(c, case_id):
        return                                   # shadow / replay: the desk files on its own; nothing is signed off
    stage = FILING_STAGE[ev]
    so = latest_signoff(c, case_id, stage)
    now = c.execute("select version, hash from claim_versions where case_id=%s order by version desc limit 1", (case_id,)).fetchone()
    if not so:
        raise _H(422, {"code": "signoff_missing", "stage": stage,
                       "message": "Sign off this claim on its Pre-flight tab before it is sent to the payer"})
    if not now or now["hash"] != so["version_hash"]:
        raise _H(422, {"code": "signoff_stale", "stage": stage,
                       "message": f"The claim changed after {so['signed_name']} signed off. Sign off again on the Pre-flight tab."})


@router.get("/{claim_id}/can-file")
def can_file(claim_id: str, stage: str, user: User = Depends(current_user)):
    """Before the product sends a pre-auth (stage=preauth), final bill (discharge) or claim file (claim)."""
    from .config import get_settings
    from .resolution import latest_signoff
    if stage not in FILING_STAGE.values():
        raise HTTPException(422, "stage must be preauth, discharge or claim")
    with tx() as c:
        cid = case_for(c, user.hospital_id, claim_id)
        if not cid:
            raise HTTPException(409, {"code": "not_bridged", "message": "This claim hasn't reached the engine yet. Try again in a moment."})
        so = latest_signoff(c, cid, stage)
        now = c.execute("select version, hash from claim_versions where case_id=%s order by version desc limit 1", (cid,)).fetchone()
    if not get_settings().signoff_required:
        return {"ok": True, "case_id": cid}
    from .run_mode import needs_signoff
    with tx() as c:
        if not needs_signoff(c, cid):
            return {"ok": True, "case_id": cid, "run_mode": "shadow or replay: no sign-off"}
    if not so:
        return {"ok": False, "case_id": cid, "code": "signoff_missing",
                "message": "Sign off this claim on its Pre-flight tab before it is sent to the payer"}
    if not now or so["version_hash"] != now["hash"]:
        return {"ok": False, "case_id": cid, "code": "signoff_stale",
                "message": f"The claim changed after {so['signed_name']} signed off. Sign off again on the Pre-flight tab."}
    return {"ok": True, "case_id": cid, "signed_by": so["signed_name"], "version": so["version"]}


@router.post("/{claim_id}/sync")
def sync_one(claim_id: str, user: User = Depends(current_user)):
    with tx() as c:
        if not c.execute("select 1 from ui_claims where hospital_id=%s and id=%s", (user.hospital_id, claim_id)).fetchone():
            raise HTTPException(404, "Claim not found")
        return sync_claim(c, hospital_id=user.hospital_id, ui_claim_id=claim_id, actor_id=user.id, actor_role=user.role)


@router.post("/sync-all")
def sync_all(user: User = Depends(current_user)):
    """Bridge every product claim of this hospital (first run after deploying step 12, or after a fix). Owner/admin."""
    if user.role not in ("owner", "admin"):
        raise HTTPException(403, "Owner or admin only")
    with tx() as c:
        ids = [r["id"] for r in c.execute("select id from ui_claims where hospital_id=%s order by id", (user.hospital_id,))]
    done, failed = 0, []
    for i in ids:
        with tx() as c:
            r = sync_claim_safely(c, hospital_id=user.hospital_id, ui_claim_id=i, actor_id=user.id, actor_role=user.role)
        if r:
            done += 1
        else:
            failed.append(i)
    return {"claims": len(ids), "bridged": done, "failed": failed}
