"""Engine 2, Claim Record: one immutable version per change.

`record(conn, ...)` snapshots the whole claim (case, patient, policy, bill, confirmed fields, documents)
inside the caller's transaction. A version is only written when the snapshot actually changed. The
version made by a filing event is locked: it is exactly what went to the payer, and can never change
(the table is append-only at the database level).
"""
from __future__ import annotations

import hashlib
import json
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from psycopg.types.json import Jsonb

from .auth import User, current_user
from .db import tx

# event -> filing kind. The version these events produce is locked.
FILING_EVENTS = {"submit_preauth": "preauth", "request_final_auth": "final_auth", "submit_claim": "claim"}

# fields that change on every save but say nothing about the claim
_VOLATILE = {"updated_at", "version", "created_at"}


def _plain(v):
    if isinstance(v, Decimal):
        return str(v.normalize()) if v == v.to_integral() else str(v)
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, UUID):
        return str(v)
    if isinstance(v, dict):
        return {k: _plain(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_plain(x) for x in v]
    return v


def canonical(snapshot: dict) -> str:
    return json.dumps(snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def build_snapshot(c, case_id: str) -> dict:
    case = c.execute("select * from cases where id=%s", (case_id,)).fetchone()
    if not case:
        raise HTTPException(404, "Case not found")
    patient = c.execute("select full_name, sex, dob, abha_id, uhid from patients where id=%s",
                        (case["patient_id"],)).fetchone()
    policy = c.execute("""select policy_number, member_id, sum_insured, balance_available, room_rent_cap,
                          room_rent_cap_pct, icu_cap, copay_pct, sub_limits, valid_from, valid_to
                          from policies where id=%s""", (case["policy_id"],)).fetchone() if case["policy_id"] else None
    payer = c.execute("select name, kind, via_tpa from payers where id=%s",
                      (case["payer_id"],)).fetchone() if case["payer_id"] else None
    bill = c.execute("""select position, category, description, qty, rate, mou_rate, to_payer, snomed_code
                        from bill_lines where case_id=%s order by position, id""", (case_id,)).fetchall()
    fields = c.execute("""select f.name, f.value, f.page, d.doc_type, d.sha256 as document_sha256
                          from extracted_fields f join documents d on d.id=f.document_id
                          where f.case_id=%s and f.confirmed order by f.name, f.created_at""", (case_id,)).fetchall()
    docs = c.execute("""select doc_type, filename, sha256, pages from documents where case_id=%s
                        order by created_at, sha256""", (case_id,)).fetchall()
    return _plain({
        "case": {k: v for k, v in case.items() if k not in _VOLATILE},
        "patient": patient, "policy": policy, "payer": payer,
        "bill": bill, "fields": fields, "documents": docs,
    })


def diff(a: dict | None, b: dict, path: str = "") -> list[dict]:
    """Flat list of changes from a to b: [{path, from, to}]. Lists are compared as whole values."""
    if a is None:
        return [{"path": "", "from": None, "to": "created"}]
    out = []
    for k in sorted(set(a) | set(b)):
        p = f"{path}.{k}" if path else k
        x, y = a.get(k), b.get(k)
        if isinstance(x, dict) and isinstance(y, dict):
            out += diff(x, y, p)
        elif x != y:
            out.append({"path": p, "from": x, "to": y})
    return out


def record(c, *, hospital_id: str, case_id: str, reason: str, actor_id: str | None = None,
           actor_role: str | None = None, force: bool = False) -> dict | None:
    """Write a new version if the claim changed (or if this is a filing, which always locks a version).
    Must run inside the transaction that made the change. Returns the version row, or None if unchanged."""
    filing = FILING_EVENTS.get(reason)
    snap = build_snapshot(c, case_id)
    last = c.execute("""select version, snapshot, hash from claim_versions where case_id=%s
                        order by version desc limit 1 for update""", (case_id,)).fetchone()
    changes = diff(last["snapshot"] if last else None, snap)
    if last and not changes and not filing and not force:
        return None
    prev_hash = last["hash"] if last else None
    h = hashlib.sha256(((prev_hash or "") + canonical(snap)).encode()).hexdigest()
    return c.execute("""insert into claim_versions (hospital_id, case_id, version, stage, reason, snapshot, changed,
                        hash, prev_hash, locked, filing, actor_id, actor_role)
                        values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                        returning id, version, stage, reason, hash, locked, filing, created_at""",
                     (hospital_id, case_id, (last["version"] + 1) if last else 1, snap["case"]["stage"], reason,
                      Jsonb(snap), Jsonb(changes), h, prev_hash, bool(filing), filing, actor_id, actor_role)).fetchone()


def verify_chain(c, case_id: str) -> dict:
    """Recompute every hash. Returns {ok, versions, broken_at}."""
    rows = c.execute("select version, snapshot, hash, prev_hash from claim_versions where case_id=%s order by version",
                     (case_id,)).fetchall()
    prev = None
    for r in rows:
        if r["prev_hash"] != prev or hashlib.sha256(((prev or "") + canonical(r["snapshot"])).encode()).hexdigest() != r["hash"]:
            return {"ok": False, "versions": len(rows), "broken_at": r["version"]}
        prev = r["hash"]
    return {"ok": True, "versions": len(rows), "broken_at": None}


# ---------------------------------------------------------------- routes
router = APIRouter(prefix="/cases", tags=["claim record"])


def _own(c, case_id: str, user: User):
    if not c.execute("select 1 from cases where id=%s and hospital_id=%s", (case_id, user.hospital_id)).fetchone():
        raise HTTPException(404, "Case not found")


@router.get("/{case_id}/versions")
def list_versions(case_id: str, user: User = Depends(current_user)):
    with tx() as c:
        _own(c, case_id, user)
        rows = c.execute("""select v.version, v.stage, v.reason, v.changed, v.hash, v.locked, v.filing, v.created_at,
                            v.actor_role, p.full_name as actor_name
                            from claim_versions v left join profiles p on p.user_id = v.actor_id
                            where v.case_id=%s order by v.version desc""", (case_id,)).fetchall()
        chain = verify_chain(c, case_id)
    return {"versions": rows, "chain": chain}


@router.get("/{case_id}/versions/{version}")
def get_version(case_id: str, version: int, user: User = Depends(current_user)):
    with tx() as c:
        _own(c, case_id, user)
        row = c.execute("select * from claim_versions where case_id=%s and version=%s", (case_id, version)).fetchone()
    if not row:
        raise HTTPException(404, "Version not found")
    return row


@router.get("/{case_id}/versions/{a}/diff/{b}")
def diff_versions(case_id: str, a: int, b: int, user: User = Depends(current_user)):
    with tx() as c:
        _own(c, case_id, user)
        rows = {r["version"]: r["snapshot"] for r in c.execute(
            "select version, snapshot from claim_versions where case_id=%s and version in (%s,%s)",
            (case_id, a, b)).fetchall()}
    if a not in rows or b not in rows:
        raise HTTPException(404, "Version not found")
    return {"from": a, "to": b, "changes": diff(rows[a], rows[b])}
