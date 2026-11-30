"""Channels in: the claims inbox (29 Nov architecture, sections 3 and 5; Phase C).

Each hospital has an address, claims+<slug>@in.aeternix.in. The desk points an auto-forward rule and the scanner's
scan-to-email at it; payers' mails can be forwarded there too. Our own mail server (app/mail_server.py, in Mumbai)
accepts mail only for known hospitals, keeps every message exactly as it arrived (.eml in storage), and queues it.

Processing a message:
  1. Sender. Only registered senders are processed (an address, or a whole domain, per hospital: staff, the
     scanner, payers). The sending domain must sign the mail (DKIM) unless that sender is marked otherwise.
     Anything else is kept, not opened, and the operator is told.
  2. Thread. Messages are threaded by Message-ID (References / In-Reply-To). A reply in a thread already tied to
     a claim goes to that claim.
  3. Documents. PDF and image attachments are read like any upload; their effective date is the mail's Date.
     A payer's mail body is kept as a document too, and read as a payer letter.
  4. Claim. Thread first, then the identifiers in the subject, body and attachments (claim no, pre-auth no, policy
     + admission date, UHID, IP no, name + admission date) against the hospital's open claims. No unique match:
     a desk task to link it. Never a guess.
"""
from __future__ import annotations

import email
import email.policy
import email.utils
import hashlib
import logging
import re
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from psycopg.types.json import Jsonb
from pydantic import BaseModel

from . import intake, jobs, storage, tracking
from .auth import User, current_user
from .db import tx

log = logging.getLogger(__name__)
router = APIRouter(tags=["inbox"])
DOMAIN = "in.aeternix.in"
MAX_BYTES = 25 * 1024 * 1024
DOC_MIME = {"application/pdf", "image/png", "image/jpeg", "image/tiff"}
MIN_IMAGE = 15 * 1024                 # smaller inline images are signatures and logos, not documents
DNS_FUNC = None                       # tests inject a resolver for DKIM; None = real DNS
OPEN_STAGES_EXCLUDED = ("closed", "settled", "paid", "rejected")


# ---------------------------------------------------------------- receiving (called by the mail server)
def hospital_for(rcpt: str) -> str | None:
    m = re.fullmatch(r"claims\+([a-z0-9-]+)@" + re.escape(DOMAIN), rcpt.strip().lower())
    if not m:
        return None
    with tx() as c:
        r = c.execute("select id from hospitals where slug=%s", (m.group(1),)).fetchone()
    return str(r["id"]) if r else None


def receive(raw: bytes, rcpt: str, peer: str | None = None) -> dict:
    """Keep the message exactly as received and queue it. Returns {id, status}."""
    if len(raw) > MAX_BYTES:
        return {"status": "rejected", "reason": "too large"}
    hid = hospital_for(rcpt)
    if not hid:
        return {"status": "rejected", "reason": "unknown address"}
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    sha = hashlib.sha256(raw).hexdigest()
    ext = (msg.get("Message-ID") or f"<no-id-{sha[:24]}@{DOMAIN}>").strip()
    path = f"{hid}/inbox/{sha[:2]}/{sha}.eml"
    storage.put(path, raw, "message/rfc822")
    refs = (msg.get("References") or "").split()
    thread = (refs[0] if refs else None) or (msg.get("In-Reply-To") or "").strip() or ext
    try:
        sent = email.utils.parsedate_to_datetime(msg.get("Date")) if msg.get("Date") else None
    except (TypeError, ValueError):
        sent = None
    frm = email.utils.parseaddr(msg.get("From") or "")[1].lower()
    with tx() as c:
        row = c.execute("""insert into inbound_messages (hospital_id, channel, external_id, thread_key, from_address, to_address, subject,
                           sent_at, raw_path, sha256) values (%s,'email',%s,%s,%s,%s,%s,%s,%s,%s)
                           on conflict (channel, external_id) do nothing returning id""",
                        (hid, ext, thread, frm, rcpt.lower(), (msg.get("Subject") or "")[:300], sent, path, sha)).fetchone()
        if not row:
            return {"status": "duplicate"}
        jobs.enqueue(c, hospital_id=hid, engine="ingestion", kind="inbox.process_email", payload={"message_id": str(row["id"])},
                     run_mode="assist", key=f"inbox:{row['id']}")
    return {"id": str(row["id"]), "status": "received"}


# ---------------------------------------------------------------- senders
def match_sender(c, hospital_id: str, channel: str, address: str) -> dict | None:
    addr = address.lower().strip()
    dom = "@" + addr.split("@", 1)[1] if "@" in addr else None
    rows = c.execute("""select * from registered_senders where hospital_id=%s and channel=%s and active and address = any(%s)
                        order by length(address) desc""", (hospital_id, channel, [addr] + ([dom] if dom else []))).fetchall()
    return rows[0] if rows else None


def dkim_result(raw: bytes, from_addr: str) -> str:
    """pass when a valid DKIM signature's domain matches (or is a parent of) the From domain."""
    import dkim
    dom = from_addr.split("@")[-1].lower()
    msg = email.message_from_bytes(raw)
    sigs = msg.get_all("DKIM-Signature") or []
    if not sigs:
        return "none"
    for i, sig in enumerate(sigs):
        d = re.search(r"\bd=([^;\s]+)", str(sig))
        if not d:
            continue
        sd = d.group(1).lower()
        if not (dom == sd or dom.endswith("." + sd)):
            continue
        try:
            ok = dkim.verify(raw, dnsfunc=DNS_FUNC) if DNS_FUNC else dkim.verify(raw)
        except Exception:                                    # noqa: BLE001 - a malformed signature is a fail
            ok = False
        if ok:
            return "pass"
    return "fail"


# ---------------------------------------------------------------- documents and linking
def ingest_bytes(c, hospital_id: str, data: bytes, filename: str, mime: str, *, channel: str, source_ref: str,
                 effective_at, message_id: str | None = None) -> str | None:
    """Read and store one file as a document with no claim yet. Returns its id, or the existing id for a duplicate."""
    from . import boxes
    sha = hashlib.sha256(data).hexdigest()
    have = c.execute("select id from documents where hospital_id=%s and sha256=%s", (hospital_id, sha)).fetchone()
    if have:
        return str(have["id"])
    res = intake.read_document(data, mime)
    path = f"{hospital_id}/{sha[:2]}/{sha}"
    storage.put(path, data, mime)
    doc = c.execute("""insert into documents (hospital_id, case_id, sha256, storage_path, filename, mime, doc_type, pages, read_method,
                       page_types, type_scores, size_bytes, channel, source_ref, effective_at, effective_source, message_id)
                       values (%s,null,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) returning id""",
                    (hospital_id, sha, path, filename, mime, res.doc_type, len(res.pages), res.method, Jsonb(res.page_types),
                     Jsonb(res.scores), len(data), channel, source_ref, effective_at, channel, message_id)).fetchone()
    for i, (text, pt, q, wd) in enumerate(zip(res.pages, res.page_types, res.quality, res.words), start=1):
        c.execute("""insert into document_pages (document_id, hospital_id, page, text, page_type, quality, quality_notes, words)
                     values (%s,%s,%s,%s,%s,%s,%s,%s)""", (doc["id"], hospital_id, i, text, pt, q[0], Jsonb(q[1]), Jsonb(wd)))
    for f in res.fields:
        c.execute("""insert into extracted_fields (hospital_id, case_id, document_id, name, value, original_value, page, start_pos, end_pos,
                     snippet, method, needs_review, reader, bbox) values (%s,null,%s,%s,%s,%s,%s,%s,%s,%s,%s,true,'rules',%s)""",
                  (hospital_id, doc["id"], f.name, f.value, f.value, f.page, f.start, f.end, f.snippet, f.method,
                   Jsonb(f.bbox) if f.bbox else None))
    return str(doc["id"])


def open_cases(c, hospital_id: str) -> list[dict]:
    return c.execute("""select cs.id, cs.claim_no, cs.preauth_no, cs.ip_no, pt.uhid, pt.full_name as name, po.policy_number as policy_no,
                        (cs.admitted_at at time zone 'Asia/Kolkata')::date as doa
                        from cases cs join patients pt on pt.id=cs.patient_id left join policies po on po.id=cs.policy_id
                        where cs.hospital_id=%s and cs.import_id is null and cs.stage::text <> all(%s)
                        and cs.admitted_at > now() - interval '180 days'""", (hospital_id, list(OPEN_STAGES_EXCLUDED))).fetchall()


def find_case(c, hospital_id: str, texts: list[str]) -> tuple[str | None, str | None]:
    """The single open claim these texts name, by the spec's key order; None when nothing or more than one fits."""
    from .replay import identifiers, link_document
    cases = open_cases(c, hospital_id)
    found: dict[str, str] = {}
    for t in texts:
        cid, method, _ = link_document(identifiers(t or ""), cases)
        if cid:
            found[str(cid)] = method
    if len(found) == 1:
        (cid, method), = found.items()
        return cid, method
    return None, ("ambiguous" if found else None)


def attach(c, doc_ids: list[str], case_id: str, method: str) -> None:
    for d in doc_ids:
        c.execute("""update documents set case_id=%s, link_method=%s, link_confidence=%s where id=%s and case_id is null""",
                  (case_id, method, "low" if method == "name_doa" else "high", d))
        c.execute("update extracted_fields set case_id=%s where document_id=%s and case_id is null", (case_id, d))


# ---------------------------------------------------------------- processing job
def _parts(msg) -> tuple[str, list[tuple[str, str, bytes]]]:
    body, files = "", []
    for part in msg.walk():
        if part.is_multipart():
            continue
        ctype = part.get_content_type()
        fn = part.get_filename()
        if fn or ctype in DOC_MIME:
            data = part.get_payload(decode=True) or b""
            if data[:5] == b"%PDF-":
                ctype = "application/pdf"
            if ctype in DOC_MIME and not (ctype.startswith("image/") and len(data) < MIN_IMAGE):
                files.append((fn or f"attachment.{ctype.split('/')[-1]}", ctype, data))
        elif ctype == "text/plain" and not body:
            body = part.get_content()
        elif ctype == "text/html" and not body:
            body = re.sub(r"<[^>]+>", " ", part.get_content())
    return body.strip(), files


@jobs.handler("inbox.process_email")
def process_email(c, job):
    m = c.execute("select * from inbound_messages where id=%s", (job["payload"]["message_id"],)).fetchone()
    hid = str(m["hospital_id"])
    raw = storage.get_bytes(m["raw_path"])
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    sender = match_sender(c, hid, "email", m["from_address"])
    if not sender:
        c.execute("update inbound_messages set status='unknown_sender', sender_kind='unknown', reason='sender not registered' where id=%s", (m["id"],))
        jobs.emit(c, hospital_id=hid, name="inbox.unknown_sender", payload={"message_id": str(m["id"]), "from": m["from_address"]})
        _operator_task(c, hid, f"Mail from an unregistered sender ({m['from_address']}): kept, not opened")
        return {"status": "unknown_sender"}
    dk = dkim_result(raw, m["from_address"]) if sender["require_dkim"] else "not_required"
    if sender["require_dkim"] and dk != "pass":
        c.execute("update inbound_messages set status='rejected', sender_id=%s, sender_kind=%s, dkim=%s, reason=%s where id=%s",
                  (sender["id"], sender["kind"], dk, f"DKIM {dk}: the sending domain did not sign this mail", m["id"]))
        _operator_task(c, hid, f"Mail claiming to be from {m['from_address']} failed DKIM ({dk}): kept, not opened")
        return {"status": "rejected", "dkim": dk}
    body, files = _parts(msg)
    eff = m["sent_at"] or m["received_at"]
    docs = []
    for fn, ctype, data in files:
        try:
            d = ingest_bytes(c, hid, data, fn, ctype, channel="email", source_ref=f"{m['external_id']}#{fn}", effective_at=eff, message_id=str(m["id"]))
            if d:
                docs.append(d)
        except Exception as e:                             # noqa: BLE001 - one unreadable attachment doesn't drop the mail
            log.warning("attachment %s unreadable: %s", fn, type(e).__name__)
    body_doc = None
    if sender["kind"] == "payer" and body:
        body_doc = ingest_bytes(c, hid, (m["subject"] + "\n\n" + body).encode(), "mail-body.txt", "text/plain", channel="email",
                                source_ref=f"{m['external_id']}#body", effective_at=eff, message_id=str(m["id"]))
        c.execute("update documents set doc_type='payer_letter' where id=%s and doc_type='other'", (body_doc,))
        docs.append(body_doc)
    # the claim: thread first, then identifiers
    case_id, method = None, None
    prev = c.execute("""select case_id from inbound_messages where hospital_id=%s and thread_key=%s and case_id is not null and id<>%s
                        order by received_at desc limit 1""", (hid, m["thread_key"], m["id"])).fetchone()
    if prev:
        case_id, method = str(prev["case_id"]), "thread"
    else:
        texts = [m["subject"] or "", body] + [r["t"] or "" for r in c.execute(
            "select string_agg(text, E'\\n' order by page) t from document_pages where document_id = any(%s::uuid[]) group by document_id", (docs,)).fetchall()]
        case_id, method = find_case(c, hid, texts)
    if case_id:
        attach(c, docs, case_id, method)
        if sender["kind"] == "payer" and body_doc:
            _payer_event(c, hid, case_id, body_doc, eff)
        jobs.emit(c, hospital_id=hid, name="documents.added", case_id=case_id, payload={"documents": docs, "channel": "email"})
    elif docs:
        _desk_task(c, hid, f"Mail from {sender['name'] or m['from_address']} ({m['subject'] or 'no subject'}): pick the claim"
                   + (" (it names more than one)" if method == "ambiguous" else ""))
    c.execute("""update inbound_messages set status='processed', sender_id=%s, sender_kind=%s, dkim=%s, case_id=%s, link_method=%s, documents=%s
                 where id=%s""", (sender["id"], sender["kind"], dk, case_id, method if case_id else None, len(docs), m["id"]))
    return {"documents": len(docs), "case_id": case_id, "method": method}


def _payer_event(c, hid, case_id, doc_id, eff):
    text = c.execute("select string_agg(text, E'\\n' order by page) t from document_pages where document_id=%s", (doc_id,)).fetchone()["t"] or ""
    L = tracking.read_letter(text, hospital_id=hid, case_id=case_id)
    kind = {"settlement_advice": "settlement_advice", "query": "query", "rejection": "rejection", "final_approved": "final_approved"}.get(L["kind"])
    if kind:
        c.execute("""insert into payer_events (hospital_id, case_id, kind, amount, reference, document_id, received_at, details, source)
                     values (%s,%s,%s,%s,%s,%s,%s,%s,'letter')""",
                  (hid, case_id, kind, L.get("settled"), L.get("utr") or L.get("claim_no"), doc_id, eff,
                   Jsonb({"reader": L.get("reader"), "channel": "email", **({"text": L["text"]} if L.get("text") else {})})))
        jobs.emit(c, hospital_id=hid, name=f"payer.{kind}", case_id=case_id, payload={"document_id": doc_id})


def _operator_task(c, hid, title):
    c.execute("insert into tasks (hospital_id, kind, role, title, due_at) values (%s,'other','operator',%s, now() + interval '1 day')",
              (hid, title[:200]))


def _desk_task(c, hid, title):
    c.execute("insert into tasks (hospital_id, kind, role, title, due_at) values (%s,'other','desk',%s, now() + interval '4 hours')",
              (hid, title[:200]))


# ---------------------------------------------------------------- routes
def _admin(user: User):
    if user.role not in ("owner", "admin"):
        raise HTTPException(403, "Owner or admin only")


@router.get("/channels")
def channels(user: User = Depends(current_user)):
    with tx() as c:
        h = c.execute("select slug from hospitals where id=%s", (user.hospital_id,)).fetchone()
    return {"email": f"claims+{h['slug']}@{DOMAIN}" if h and h["slug"] else None}


class SenderIn(BaseModel):
    channel: str = "email"
    address: str
    kind: str
    name: str | None = None
    role: str | None = None
    require_dkim: bool = True
    user_email: str | None = None       # staff: their Aeternix login, so claim-card actions are done in their name
    receives_digest: bool = False


@router.get("/senders")
def list_senders(user: User = Depends(current_user)):
    with tx() as c:
        return c.execute("select * from registered_senders where hospital_id=%s order by channel, kind, address", (user.hospital_id,)).fetchall()


@router.post("/senders")
def add_sender(body: SenderIn, user: User = Depends(current_user)):
    _admin(user)
    a = body.address.strip().lower()
    if body.channel == "email" and not re.fullmatch(r"([^@\s]+)?@[a-z0-9.-]+\.[a-z]{2,}", a):
        raise HTTPException(422, "An address like desk@hospital.in, or @hospital.in for the whole domain")
    if body.channel == "whatsapp" and not re.fullmatch(r"\+[1-9]\d{9,14}", a):
        raise HTTPException(422, "A phone number with country code, like +919812345678")
    if body.kind not in ("staff", "scanner", "payer"):
        raise HTTPException(422, "kind is staff, scanner or payer")
    if a.startswith("@") and body.kind == "staff" and a.split("@")[1] in ("gmail.com", "yahoo.com", "outlook.com", "hotmail.com", "rediffmail.com"):
        raise HTTPException(422, "A public mail domain can't be registered whole; add each address")
    with tx() as c:
        uid = None
        if body.user_email:
            r = c.execute("""select p.user_id, p.role from profiles p join auth.users u on u.id=p.user_id
                             where lower(u.email)=lower(%s) and p.hospital_id=%s""", (body.user_email, user.hospital_id)).fetchone()
            if not r:
                raise HTTPException(422, "No staff login with that email at this hospital")
            uid = r["user_id"]
        return c.execute("""insert into registered_senders (hospital_id, channel, address, kind, name, role, require_dkim, user_id, receives_digest)
                            values (%s,%s,%s,%s,%s,%s,%s,%s,%s) on conflict (hospital_id, channel, address) do update set active=true,
                            kind=excluded.kind, name=excluded.name, role=excluded.role, require_dkim=excluded.require_dkim,
                            user_id=excluded.user_id, receives_digest=excluded.receives_digest returning *""",
                         (user.hospital_id, body.channel, a, body.kind, body.name, body.role, body.require_dkim, uid, body.receives_digest)).fetchone()


@router.delete("/senders/{sender_id}")
def remove_sender(sender_id: str, user: User = Depends(current_user)):
    _admin(user)
    with tx() as c:
        c.execute("update registered_senders set active=false where id=%s and hospital_id=%s", (sender_id, user.hospital_id))
    return {"ok": True}


@router.get("/inbox")
def inbox(status: str | None = None, user: User = Depends(current_user)):
    with tx() as c:
        return c.execute("""select m.id, m.channel, m.from_address, m.subject, m.sent_at, m.received_at, m.status, m.reason, m.sender_kind,
                            m.dkim, m.case_id, cs.case_number, m.link_method, m.documents from inbound_messages m
                            left join cases cs on cs.id=m.case_id where m.hospital_id=%s and (%s::text is null or m.status=%s)
                            order by m.received_at desc limit 200""", (user.hospital_id, status, status)).fetchall()


class LinkIn(BaseModel):
    case_id: str


@router.post("/inbox/{message_id}/link")
def link_message(message_id: str, body: LinkIn, user: User = Depends(current_user)):
    """The desk picks the claim for a processed message that matched none (or several)."""
    with tx() as c:
        m = c.execute("select * from inbound_messages where id=%s and hospital_id=%s", (message_id, user.hospital_id)).fetchone()
        if not m or m["status"] != "processed":
            raise HTTPException(404, "No processed message to link")
        if not c.execute("select 1 from cases where id=%s and hospital_id=%s", (body.case_id, user.hospital_id)).fetchone():
            raise HTTPException(404, "Claim not found")
        docs = [str(r["id"]) for r in c.execute("select id from documents where message_id=%s", (message_id,)).fetchall()]
        attach(c, docs, body.case_id, "manual")
        c.execute("update inbound_messages set case_id=%s, link_method='manual' where id=%s", (body.case_id, message_id))
        jobs.emit(c, hospital_id=user.hospital_id, name="documents.added", case_id=body.case_id, payload={"documents": docs, "channel": "email"})
    return {"ok": True, "documents": len(docs)}


@router.post("/inbox/{message_id}/reprocess")
def reprocess(message_id: str, user: User = Depends(current_user)):
    """After registering a sender: open a message that was kept unopened."""
    _admin(user)
    with tx() as c:
        m = c.execute("select status from inbound_messages where id=%s and hospital_id=%s", (message_id, user.hospital_id)).fetchone()
        if not m or m["status"] not in ("unknown_sender", "rejected", "failed"):
            raise HTTPException(409, "Only unopened messages are reprocessed")
        c.execute("update inbound_messages set status='received', reason=null where id=%s", (message_id,))
        jobs.enqueue(c, hospital_id=user.hospital_id, engine="ingestion", kind="inbox.process_email", payload={"message_id": message_id},
                     run_mode="assist", key=f"inbox:{message_id}:{datetime.now(timezone.utc).timestamp()}")
    return {"ok": True}
