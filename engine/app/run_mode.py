"""Run modes and the outbound guard (29 Nov architecture, sections 3, 6, 11).

    replay  historical claims: engines run on the past; nothing is sent; no sign-off; no filing.
    shadow  live claims next to the desk: engines run and are scored; nothing is sent to the hospital
            or a payer by the engine; no sign-off (the packet is built for scoring only).
    assist  the engine's output reaches the desk; filing needs a named sign-off on the exact version.

Every message or submission the engine sends goes through `guard()`. It is enforced here, in one place,
not left to each engine. Every attempt is written to outbound_log, allowed or not.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from .auth import User, current_user
from .db import tx

MODES = ("replay", "shadow", "assist")
SEND_ALLOWED = {"assist"}

# Written exceptions to "nothing is sent in shadow" (docs/DECISIONS.md, D-001, 30 Nov 2026). These are operational
# messages to the person who just acted, not engine output: no verdict, flag, draft or claim content. They are
# allowed in shadow and assist, never in replay, and every one is logged like any other send.
SHADOW_EXCEPTIONS = {
    "receipt": "acknowledges a document the person just sent (\"Added 2 documents to claim ...\")",
    "login_code": "the one-time code the person asked for to open a claim card",
}


class OutboundRefused(HTTPException):
    def __init__(self, mode: str, channel: str, kind: str):
        super().__init__(409, {"code": "run_mode_blocks_send", "run_mode": mode,
                               "message": f"This claim runs in {mode} mode: the engine sends nothing ({kind} by {channel})."})


def mode_of(c, case_id: str) -> str:
    r = c.execute("select run_mode from cases where id=%s", (case_id,)).fetchone()
    return r["run_mode"] if r else "assist"


def default_mode(c, hospital_id: str) -> str:
    r = c.execute("select settings->>'runMode' as m from hospitals where id=%s", (hospital_id,)).fetchone()
    return r["m"] if r and r["m"] in MODES else "assist"


def guard(c, *, hospital_id: str, case_id: str | None, channel: str, kind: str, mode: str | None = None) -> None:
    """Raise OutboundRefused unless the claim's run mode allows sending. Always logs the attempt."""
    m = mode or (mode_of(c, case_id) if case_id else default_mode(c, hospital_id))
    exception = m == "shadow" and kind in SHADOW_EXCEPTIONS
    ok = m in SEND_ALLOWED or exception
    with tx() as own:          # its own transaction: a refusal stays on record even when the caller rolls back
        own.execute("""insert into outbound_log (hospital_id, case_id, run_mode, channel, kind, allowed, reason)
                       values (%s,%s,%s,%s,%s,%s,%s)""",
                    (hospital_id, case_id, m, channel, kind, ok,
                     "shadow exception D-001" if exception else (None if ok else f"run_mode={m}")))
    if not ok:
        raise OutboundRefused(m, channel, kind)


def needs_signoff(c, case_id: str) -> bool:
    """Only assist claims are signed off; shadow and replay never are (spec section 10)."""
    return mode_of(c, case_id) == "assist"


router = APIRouter(tags=["run mode"])


class ModeIn(BaseModel):
    run_mode: str


@router.put("/cases/{case_id}/run-mode")
def set_case_mode(case_id: str, body: ModeIn, user: User = Depends(current_user)):
    if user.role not in ("owner", "admin"):
        raise HTTPException(403, "Owner or admin only")
    if body.run_mode not in MODES:
        raise HTTPException(422, f"run_mode must be one of {', '.join(MODES)}")
    with tx() as c:
        r = c.execute("update cases set run_mode=%s where id=%s and hospital_id=%s returning id, stage, run_mode",
                      (body.run_mode, case_id, user.hospital_id)).fetchone()
        if not r:
            raise HTTPException(404, "Case not found")
        c.execute("""insert into case_events (hospital_id, case_id, event, from_stage, to_stage, actor_id, actor_role, payload)
                     values (%s,%s,'run_mode_set',%s,%s,%s,%s,jsonb_build_object('run_mode',%s::text))""",
                  (user.hospital_id, case_id, r["stage"], r["stage"], user.id, user.role, body.run_mode))
    return r


@router.put("/hospital/run-mode")
def set_default_mode(body: ModeIn, user: User = Depends(current_user)):
    """The mode new claims start in. Existing claims keep theirs."""
    if user.role not in ("owner", "admin"):
        raise HTTPException(403, "Owner or admin only")
    if body.run_mode not in MODES:
        raise HTTPException(422, f"run_mode must be one of {', '.join(MODES)}")
    with tx() as c:
        c.execute("update hospitals set settings = settings || jsonb_build_object('runMode', %s::text) where id=%s",
                  (body.run_mode, user.hospital_id))
    return {"default_run_mode": body.run_mode}
