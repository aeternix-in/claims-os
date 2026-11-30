"""The claim card (Phase C go 3): what a hospital sees instead of logging in.

A staff member gets a WhatsApp message with a link to one claim. The link is signed (HMAC with CARD_SECRET) and
valid 24 hours. Opening it asks for a 6-digit code, sent to that person's registered WhatsApp number (approved
login-code template); 10 minutes, 5 tries, 3 sends an hour. Once the code is right the card shows the claim's open
flags and five actions, each written as an event with the person's name:

  accept fix         apply the catalogue fix for a flag (e.g. move non-payables to the family's bill)
  dismiss            not a real problem / accept the risk, with a reason (never for a blocking flag)
  upload             add a document to the claim
  approve            the named sign-off on the claim exactly as it stands (assist claims only)
  mark filed         the desk filed it (the same pre-flight and sign-off gates as the app)

Each action runs as the person's own account (registered_senders.user_id) with their role, through the same code as
the app, so rules are the same everywhere. Pages are server-rendered, no JavaScript needed; forms carry a CSRF token.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import re
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse

from . import flags as flags_mod
from . import inbox, jobs, resolution, versions, whatsapp
from .auth import User
from .config import get_settings
from .db import tx

router = APIRouter(tags=["claim card"])
LINK_HOURS, OTP_MINUTES, OTP_TRIES, OTP_SENDS_PER_HOUR = 24, 10, 5, 3
STAGE_EVENT = {"preauth": "submit_preauth", "discharge": "request_final_auth", "claim": "submit_claim"}
FILE_TYPES = {"application/pdf", "image/png", "image/jpeg"}


# ---------------------------------------------------------------- tokens
def _key() -> bytes:
    k = get_settings().card_secret
    if not k:
        raise HTTPException(503, "Claim cards are not configured (CARD_SECRET)")
    return k.encode()


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def make_token(link_id: str, expires: datetime) -> str:
    body = f"{link_id}.{int(expires.timestamp())}"
    return body + "." + _b64(hmac.new(_key(), body.encode(), hashlib.sha256).digest()[:18])


def read_token(token: str) -> str:
    try:
        link_id, exp, sig = token.split(".")
    except ValueError:
        raise HTTPException(404, "This link is not valid")
    good = _b64(hmac.new(_key(), f"{link_id}.{exp}".encode(), hashlib.sha256).digest()[:18])
    if not hmac.compare_digest(good, sig):
        raise HTTPException(404, "This link is not valid")
    if int(exp) < datetime.now(timezone.utc).timestamp():
        raise HTTPException(410, "This link has expired. A new one comes with the next update on this claim.")
    return link_id


def _h(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def create_link(c, *, case_id: str, sender_id: str, reason: str) -> str:
    cs = c.execute("select hospital_id from cases where id=%s", (case_id,)).fetchone()
    exp = datetime.now(timezone.utc) + timedelta(hours=LINK_HOURS)
    row = c.execute("insert into card_links (hospital_id, case_id, sender_id, reason, expires_at) values (%s,%s,%s,%s,%s) returning id",
                    (cs["hospital_id"], case_id, sender_id, reason, exp)).fetchone()
    return f"{get_settings().public_base_url.rstrip('/')}/c/{make_token(str(row['id']), exp)}"


# ---------------------------------------------------------------- sending a card
def initials(name: str) -> str:
    """Only initials travel in the WhatsApp message; the card itself needs the code."""
    return "".join(p[0].upper() for p in re.findall(r"[A-Za-z]+", name or "")[:3]) or "-"


def recipients(c, hospital_id: str, roles: tuple = ("desk", "admin")) -> list[dict]:
    return c.execute("""select * from registered_senders where hospital_id=%s and channel='whatsapp' and active and kind='staff'
                        and user_id is not null and coalesce(role,'desk') = any(%s)""", (hospital_id, list(roles))).fetchall()


def send_card(c, case_id: str, reason: str, summary: str) -> list[dict]:
    cs = c.execute("""select cs.hospital_id, cs.case_number, pt.full_name from cases cs join patients pt on pt.id=cs.patient_id
                      where cs.id=%s""", (case_id,)).fetchone()
    out = []
    for r in recipients(c, str(cs["hospital_id"])):
        url = create_link(c, case_id=case_id, sender_id=str(r["id"]), reason=reason)
        try:
            out.append(whatsapp.send(c, hospital_id=str(cs["hospital_id"]), to=r["address"], template="claim_card",
                                     params=[cs["case_number"], initials(cs["full_name"]), summary[:120], url], kind="verdict", case_id=case_id))
        except HTTPException:                     # run mode refused: recorded by send(); nothing left
            out.append({"status": "refused"})
    return out


@jobs.handler("card.verdict")
def verdict_job(c, job):
    """After a check run opens new flags: a card to the desk, at most once in 6 hours per claim unless the flags changed."""
    case_id = job["case_id"]
    open_ = c.execute("select rule_id, severity, title from flags where case_id=%s and status='open' order by severity", (case_id,)).fetchall()
    if not open_:
        return {"sent": 0}
    sig = _h("|".join(sorted(f["rule_id"] for f in open_)))
    last = c.execute("""select created_at, payload from events where case_id=%s and name='card.sent' order by id desc limit 1""", (case_id,)).fetchone()
    if last and last["payload"].get("sig") == sig and last["created_at"] > datetime.now(timezone.utc) - timedelta(hours=6):
        return {"sent": 0, "why": "same flags within 6 hours"}
    blocks = sum(f["severity"] == "block" for f in open_)
    summary = f"{len(open_)} item(s) to fix" + (f", {blocks} blocking" if blocks else "")
    out = send_card(c, case_id, "verdict", summary)
    c.execute("insert into events (hospital_id, case_id, name, payload) values (%s,%s,'card.sent',%s)",
              (job["hospital_id"], case_id, __import__("psycopg").types.json.Jsonb({"sig": sig, "sent": len(out)})))
    return {"sent": sum(o.get("status") == "sent" for o in out)}


# ---------------------------------------------------------------- the pages
CSS = """body{font:15px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;margin:0;background:#f5f5f4;color:#1c1917}
main{max-width:560px;margin:0 auto;padding:16px}h1{font-size:20px;margin:4px 0 2px}.muted{color:#78716c;font-size:13px}
.card{background:#fff;border:1px solid #e7e5e4;border-radius:10px;padding:14px;margin:12px 0}
.flag{border-left:4px solid #d97706}.block{border-left-color:#b91c1c}button,.btn{background:#1c1917;color:#fff;border:0;border-radius:8px;
padding:10px 14px;font-size:15px;margin:6px 6px 0 0}button.ghost{background:#e7e5e4;color:#1c1917}input,textarea{width:100%;box-sizing:border-box;
font-size:16px;padding:10px;border:1px solid #d6d3d1;border-radius:8px;margin:6px 0}.ok{background:#ecfdf5;color:#065f46}.err{background:#fef2f2;color:#991b1b}
.note{padding:10px;border-radius:8px;margin:10px 0}"""


def page(title: str, body: str) -> HTMLResponse:
    return HTMLResponse(f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>{html.escape(title)}</title><style>{CSS}</style></head><body><main>{body}</main></body></html>""",
                        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY"})


def _link(c, link_id: str) -> dict:
    l = c.execute("""select l.*, s.address, s.user_id, s.name as sender_name, s.role as sender_role from card_links l
                     join registered_senders s on s.id=l.sender_id where l.id=%s""", (link_id,)).fetchone()
    if not l or l["revoked"]:
        raise HTTPException(404, "This link is not valid")
    return l


def _session(c, request: Request, link_id: str) -> dict | None:
    tok = request.cookies.get(f"axc_{link_id[:8]}")
    if not tok:
        return None
    return c.execute("select * from card_sessions where link_id=%s and session_hash=%s", (link_id, _h(tok))).fetchone()


def _user(c, l: dict) -> User:
    p = c.execute("select hospital_id, role, full_name from profiles where user_id=%s", (l["user_id"],)).fetchone()
    if not p or str(p["hospital_id"]) != str(l["hospital_id"]):
        raise HTTPException(403, "This person is not on the hospital's staff list any more")
    return User(str(l["user_id"]), str(p["hospital_id"]), p["role"], p["full_name"])


def _csrf(tok: str) -> str:
    return _b64(hmac.new(_key(), ("csrf" + tok).encode(), hashlib.sha256).digest()[:16])


@router.get("/c/{token}")
def open_card(token: str, request: Request, msg: str | None = None, ok: str | None = None):
    link_id = read_token(token)
    with tx() as c:
        l = _link(c, link_id)
        s = _session(c, request, link_id)
        if not s:
            masked = "•••• " + l["address"][-4:]
            return page("Claim card", f"""<h1>Claim card</h1><p class="muted">For security we'll send a 6-digit code to your WhatsApp
                ({html.escape(masked)}).</p>{_note(msg, ok)}<form method="post" action="/c/{token}/code"><button>Send me the code</button></form>
                <form method="post" action="/c/{token}/verify"><input name="code" inputmode="numeric" autocomplete="one-time-code" maxlength="6"
                placeholder="6-digit code"><button>Open the claim</button></form>""")
        return page("Claim card", _card_html(c, l, token, request.cookies.get(f"axc_{link_id[:8]}"), msg, ok))


def _note(msg, ok):
    if ok:
        return f'<div class="note ok">{html.escape(ok)}</div>'
    if msg:
        return f'<div class="note err">{html.escape(msg)}</div>'
    return ""


def _card_html(c, l, token, tok, msg, ok) -> str:
    cs = c.execute("""select cs.*, pt.full_name, py.name as payer from cases cs join patients pt on pt.id=cs.patient_id
                      left join payers py on py.id=cs.payer_id where cs.id=%s""", (l["case_id"],)).fetchone()
    fl = c.execute("""select id, rule_id, severity, title, detail, route from flags where case_id=%s and status='open'
                      order by case severity when 'block' then 0 when 'high' then 1 when 'medium' then 2 else 3 end""", (l["case_id"],)).fetchall()
    docs = c.execute("select count(*) n from documents where case_id=%s", (l["case_id"],)).fetchone()["n"]
    sign = resolution.latest_signoff(c, str(l["case_id"]), resolution.stage_for_case(c, str(l["case_id"])))
    csrf = _csrf(tok)
    f_html = ""
    for f in fl:
        fix = resolution.CATALOGUE.get(f["rule_id"])
        f_html += f"""<div class="card flag {'block' if f['severity'] == 'block' else ''}"><b>{html.escape(f['title'])}</b>
            <div class="muted">{html.escape(f['detail'] or '')}</div>
            {f'<form method="post" action="/c/{token}/fix"><input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="flag" value="{f["id"]}"><button>Accept fix: {html.escape(fix.label)}</button></form>' if fix else ''}
            {'' if f['severity'] == 'block' else f'<form method="post" action="/c/{token}/dismiss"><input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="flag" value="{f["id"]}"><input name="reason" placeholder="Why it is fine (at least 5 characters)" minlength="5" required><button class="ghost" name="action" value="dismiss">Not a problem</button><button class="ghost" name="action" value="accept_risk">Accept the risk</button></form>'}
            </div>"""
    if not fl:
        f_html = '<div class="card note ok">Nothing open on this claim.</div>'
    signed = f"Approved by {html.escape(sign['signed_name'])} (version {sign['version']})" if sign else "Not approved yet"
    return f"""<p class="muted">{html.escape(cs['payer'] or '')} · claim {html.escape(cs['case_number'])}</p>
        <h1>{html.escape(cs['full_name'])}</h1><p class="muted">Stage: {html.escape(str(cs['stage']))} · {docs} document(s) · {signed}</p>
        {_note(msg, ok)}<h2 style="font-size:16px;margin-top:18px">To fix ({len(fl)})</h2>{f_html}
        <div class="card"><b>Add a document</b><form method="post" action="/c/{token}/upload" enctype="multipart/form-data">
        <input type="hidden" name="csrf" value="{csrf}"><input type="file" name="file" accept="application/pdf,image/*" capture="environment" required>
        <button>Upload</button></form></div>
        <div class="card"><b>Approve and file</b><p class="muted">Approving signs off this exact version; any change after needs a new approval.</p>
        <form method="post" action="/c/{token}/approve"><input type="hidden" name="csrf" value="{csrf}">
        <input name="accept_risk" placeholder="If something is still open: why file anyway"><button>Approve</button></form>
        <form method="post" action="/c/{token}/filed"><input type="hidden" name="csrf" value="{csrf}">
        <input name="reference" placeholder="Payer portal reference (optional)"><button class="ghost">Mark as filed</button></form></div>
        <p class="muted">Signed in as {html.escape(l['sender_name'] or 'staff')} until {l['expires_at'].astimezone(timezone(timedelta(hours=5, minutes=30))):%d %b %H:%M}.</p>"""


def _back(token: str, ok: str | None = None, msg: str | None = None):
    from urllib.parse import urlencode
    q = urlencode({k: v for k, v in (("ok", ok), ("msg", msg)) if v})
    return RedirectResponse(f"/c/{token}" + (f"?{q}" if q else ""), status_code=303)


@router.post("/c/{token}/code")
def send_code(token: str):
    link_id = read_token(token)
    with tx() as c:
        l = _link(c, link_id)
        sent_recent = c.execute("""select coalesce(sum(otp_sent),0) n from card_sessions where link_id=%s and created_at > now() - interval '1 hour'""",
                                (link_id,)).fetchone()["n"]
        if sent_recent >= OTP_SENDS_PER_HOUR:
            return _back(token, msg="Too many codes sent. Try again in an hour.")
        code = f"{secrets.randbelow(10**6):06d}"
        c.execute("""insert into card_sessions (link_id, otp_hash, otp_expires, otp_sent) values (%s,%s, now() + make_interval(mins => %s), 1)""",
                  (link_id, _h(link_id + code), OTP_MINUTES))
        # a login code is not engine output: it goes in every live mode (logged), never as a verdict
        c.execute("""insert into outbound_log (hospital_id, case_id, run_mode, channel, kind, allowed, reason)
                     values (%s,%s,'assist','whatsapp','login_code',true,'claim card sign-in')""", (l["hospital_id"], l["case_id"]))
        whatsapp.send(c, hospital_id=str(l["hospital_id"]), to=l["address"], template="aeternix_login_code", params=[code],
                      kind="login_code", case_id=None, mode="assist")
    return _back(token, ok="Code sent on WhatsApp. It works for 10 minutes.")


@router.post("/c/{token}/verify")
def verify(token: str, code: str = Form("")):
    link_id = read_token(token)
    with tx() as c:
        _link(c, link_id)
        s = c.execute("""select * from card_sessions where link_id=%s and otp_hash is not null and session_hash is null
                         order by created_at desc limit 1""", (link_id,)).fetchone()
        if not s or s["otp_expires"] < datetime.now(timezone.utc):
            return _back(token, msg="No valid code. Send a new one.")
        if s["otp_attempts"] >= OTP_TRIES:
            return _back(token, msg="Too many wrong tries. Send a new code.")
        if not hmac.compare_digest(s["otp_hash"], _h(link_id + re.sub(r"\D", "", code))):
            c.execute("update card_sessions set otp_attempts=otp_attempts+1 where id=%s", (s["id"],))
            return _back(token, msg="That code is not right.")
        tok = secrets.token_urlsafe(32)
        c.execute("update card_sessions set session_hash=%s, verified_at=now(), otp_hash=null where id=%s", (_h(tok), s["id"]))
        l = _link(c, link_id)
    r = _back(token)
    r.set_cookie(f"axc_{link_id[:8]}", tok, max_age=int((l["expires_at"] - datetime.now(timezone.utc)).total_seconds()),
                 path=f"/c/", httponly=True, secure=get_settings().public_base_url.startswith("https"), samesite="strict")
    return r


def _authed(c, token: str, request: Request, csrf: str) -> tuple[dict, User]:
    link_id = read_token(token)
    l = _link(c, link_id)
    tok = request.cookies.get(f"axc_{link_id[:8]}")
    if not tok or not _session(c, request, link_id) or not hmac.compare_digest(csrf or "", _csrf(tok)):
        raise HTTPException(403, "Open the link again and enter the code")
    return l, _user(c, l)


def _event(c, l, user: User, name: str, payload: dict):
    c.execute("insert into events (hospital_id, case_id, name, payload) values (%s,%s,%s,%s)",
              (l["hospital_id"], l["case_id"], name, __import__("psycopg").types.json.Jsonb({**payload, "by": user.full_name, "via": "claim_card"})))


@router.post("/c/{token}/fix")
def fix(token: str, request: Request, flag: str = Form(...), csrf: str = Form("")):
    from . import checks
    with tx() as c:
        l, user = _authed(c, token, request, csrf)
        f = c.execute("select rule_id, stage from flags where id=%s and case_id=%s and status='open'", (flag, l["case_id"])).fetchone()
        if not f or f["rule_id"] not in resolution.CATALOGUE:
            return _back(token, msg="That item can't be fixed from here.")
        n = resolution.apply_fix(c, str(l["case_id"]), f["rule_id"], user)
        checks.run(c, str(l["case_id"]), user, f["stage"], trigger="claim_card")
        _event(c, l, user, "card.fix_accepted", {"rule_id": f["rule_id"], "rows": n})
    return _back(token, ok=f"Fixed: {resolution.CATALOGUE[f['rule_id']].label}.")


@router.post("/c/{token}/dismiss")
def dismiss(token: str, request: Request, flag: str = Form(...), action: str = Form("dismiss"), reason: str = Form(""), csrf: str = Form("")):
    with tx() as c:
        l, user = _authed(c, token, request, csrf)
        if not c.execute("select 1 from flags where id=%s and case_id=%s", (flag, l["case_id"])).fetchone():
            raise HTTPException(404, "Not on this claim")
    try:
        flags_mod.act_on_flag(flag, action, reason, user)
    except HTTPException as e:
        d = e.detail
        return _back(token, msg=d.get("message") if isinstance(d, dict) else str(d))
    except Exception:                                  # noqa: BLE001 - pydantic: reason too short
        return _back(token, msg="Give a reason of at least 5 characters.")
    with tx() as c:
        _event(c, l, user, f"card.{action}", {"flag_id": flag, "reason": reason})
    return _back(token, ok="Noted.")


@router.post("/c/{token}/upload")
async def upload(token: str, request: Request, file: UploadFile = File(...), csrf: str = Form("")):
    data = await file.read()
    mime = "application/pdf" if data[:5] == b"%PDF-" else (file.content_type or "")
    if mime not in FILE_TYPES or len(data) > 20 * 1024 * 1024:
        return _back(token, msg="Send a PDF or a photo under 20 MB.")
    with tx() as c:
        l, user = _authed(c, token, request, csrf)
        d = inbox.ingest_bytes(c, str(l["hospital_id"]), data, file.filename or "upload", mime, channel="card",
                               source_ref=f"card:{l['id']}", effective_at=datetime.now(timezone.utc))
        inbox.attach(c, [d], str(l["case_id"]), "card")
        versions.record(c, hospital_id=str(l["hospital_id"]), case_id=str(l["case_id"]), reason="document_added", actor_id=user.id, actor_role=user.role)
        _event(c, l, user, "card.upload", {"document_id": d})
        jobs.emit(c, hospital_id=str(l["hospital_id"]), name="documents.added", case_id=str(l["case_id"]), payload={"documents": [d], "channel": "card"})
    return _back(token, ok="Document added.")


@router.post("/c/{token}/approve")
def approve(token: str, request: Request, accept_risk: str = Form(""), csrf: str = Form("")):
    with tx() as c:
        l, user = _authed(c, token, request, csrf)
    try:
        s = resolution.signoff(str(l["case_id"]), user, None, accept_risk or None)
    except HTTPException as e:
        d = e.detail
        return _back(token, msg=d.get("message") if isinstance(d, dict) else str(d))
    with tx() as c:
        _event(c, l, user, "card.approved", {"version": s["version"]})
    return _back(token, ok=f"Approved version {s['version']}.")


@router.post("/c/{token}/filed")
def filed(token: str, request: Request, reference: str = Form(""), csrf: str = Form("")):
    from . import cases
    with tx() as c:
        l, user = _authed(c, token, request, csrf)
        stage = resolution.stage_for_case(c, str(l["case_id"]))
    ev = STAGE_EVENT.get(stage)
    if not ev:
        return _back(token, msg="This claim is not at a stage that is filed.")
    try:
        cases.apply(str(l["case_id"]), ev, {"via": "claim_card", "reference": reference[:80] or None}, user)
    except HTTPException as e:
        d = e.detail
        return _back(token, msg=d.get("message") if isinstance(d, dict) else str(d))
    with tx() as c:
        _event(c, l, user, "card.filed", {"event": ev, "reference": reference[:80] or None})
    return _back(token, ok="Marked as filed.")
