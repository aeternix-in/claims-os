"""WhatsApp (Meta Cloud API direct, one shared Aeternix number; Phase C go 2).

In. Meta calls POST /whatsapp/webhook. The body is checked against X-Hub-Signature-256 (HMAC with the app secret)
before anything else; then each message is kept as it arrived and queued.
  - The sender's number must be registered for a hospital (staff only; payers don't use this channel). A number
    registered with several hospitals starts its message with the hospital code (#slug), or is asked to.
  - Unknown numbers: the message and any photo are stored, never read, and the operator is told.
  - Photos and PDFs are read like any upload. The claim: a reply to one of our messages about a claim goes to that
    claim; else identifiers in the caption; else the sender is asked which claim, and their next message naming it
    (within 30 minutes) links everything they sent.
  - Delivery receipts (sent / delivered / read / failed) update our outbound record.

Out. send() goes through the run-mode guard (nothing leaves in replay or shadow), uses an approved template outside
the 24-hour window and may reply in free text inside it, and records every message with Meta's id and status.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import yaml
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import PlainTextResponse
from psycopg.types.json import Jsonb

from . import inbox, jobs, run_mode, storage
from .config import get_settings
from .db import tx

log = logging.getLogger(__name__)
router = APIRouter(tags=["whatsapp"])
TEMPLATES = yaml.safe_load((Path(__file__).resolve().parent.parent / "rules" / "whatsapp_templates.yaml").read_text())["templates"]
PENDING_MINUTES = 30
MEDIA = {"image", "document"}


# ---------------------------------------------------------------- the HTTP side (replaced in tests)
def http(method: str, url: str, **kw) -> httpx.Response:
    s = get_settings()
    headers = {"Authorization": f"Bearer {s.whatsapp_token}", **kw.pop("headers", {})}
    with httpx.Client(timeout=30) as cl:
        return cl.request(method, url, headers=headers, **kw)


def download_media(media_id: str) -> tuple[bytes, str]:
    s = get_settings()
    meta = http("GET", f"{s.whatsapp_api_base}/{media_id}")
    meta.raise_for_status()
    info = meta.json()
    blob = http("GET", info["url"])
    blob.raise_for_status()
    return blob.content, info.get("mime_type") or "application/octet-stream"


# ---------------------------------------------------------------- webhook
def signature_ok(raw: bytes, header: str | None) -> bool:
    secret = get_settings().whatsapp_app_secret
    if not secret or not header or not header.startswith("sha256="):
        return False
    want = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(want, header[7:])


@router.get("/whatsapp/webhook")
def verify(request: Request):
    q = request.query_params
    if q.get("hub.mode") == "subscribe" and get_settings().whatsapp_verify_token and \
            hmac.compare_digest(q.get("hub.verify_token") or "", get_settings().whatsapp_verify_token):
        return PlainTextResponse(q.get("hub.challenge") or "")
    raise HTTPException(403, "verification failed")


@router.post("/whatsapp/webhook")
async def webhook(request: Request):
    raw = await request.body()
    if not signature_ok(raw, request.headers.get("x-hub-signature-256")):
        raise HTTPException(401, "bad signature")
    body = json.loads(raw or b"{}")
    for entry in body.get("entry", []):
        for ch in entry.get("changes", []):
            v = ch.get("value") or {}
            for st in v.get("statuses", []):
                _status(st)
            for m in v.get("messages", []):
                receive(m)
    return {"ok": True}                         # Meta retries anything but a 200


def _status(st: dict) -> None:
    status = st.get("status")
    if status not in ("sent", "delivered", "read", "failed"):
        return
    order = ["queued", "sent", "delivered", "read"]
    with tx() as c:
        cur = c.execute("select status from outbound_messages where external_id=%s", (st.get("id"),)).fetchone()
        if not cur:
            return
        if status == "failed" or (cur["status"] in order and order.index(status) > order.index(cur["status"])):
            err = "; ".join(f"{e.get('code')}: {e.get('title')}" for e in st.get("errors", [])) or None
            c.execute("update outbound_messages set status=%s, error=coalesce(%s, error), updated_at=now() where external_id=%s",
                      (status, err, st.get("id")))


def _e164(n: str) -> str:
    n = re.sub(r"\D", "", n or "")
    return "+" + n


def hospitals_for(c, phone: str) -> list[dict]:
    return c.execute("""select s.*, h.slug from registered_senders s join hospitals h on h.id=s.hospital_id
                        where s.channel='whatsapp' and s.active and s.address=%s""", (phone,)).fetchall()


def receive(m: dict) -> dict:
    """Keep one incoming message and queue it. Media from unknown numbers is stored but never read."""
    phone = _e164(m.get("from"))
    kind = m.get("type") if m.get("type") in ("text", "image", "document") else "other"
    text = (m.get("text") or {}).get("body") or (m.get(kind) or {}).get("caption") if kind != "other" else None
    raw = json.dumps(m, sort_keys=True).encode()
    sha = hashlib.sha256(raw).hexdigest()
    with tx() as c:
        cands = hospitals_for(c, phone)
        code = re.match(r"\s*#([a-z0-9-]+)", text or "", re.I)
        if len(cands) > 1 and code:
            cands = [x for x in cands if x["slug"] == code.group(1).lower()]
        hid = str(cands[0]["hospital_id"]) if len(cands) == 1 else None
        sent = datetime.fromtimestamp(int(m.get("timestamp", "0")), tz=timezone.utc) if m.get("timestamp") else None
        path = f"{hid or 'unknown'}/whatsapp/{sha[:2]}/{sha}.json"
        storage.put(path, raw, "application/json")
        row = c.execute("""insert into inbound_messages (hospital_id, channel, external_id, thread_key, from_address, sent_at, raw_path, sha256,
                           kind, body, context_id, status, sender_id, sender_kind)
                           values (%s,'whatsapp',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) on conflict (channel, external_id) do nothing returning id""",
                        (hid, m.get("id"), phone, phone, sent, path, sha, kind, text, (m.get("context") or {}).get("id"),
                         "received" if hid else "unknown_sender", cands[0]["id"] if len(cands) == 1 else None,
                         cands[0]["kind"] if len(cands) == 1 else "unknown")).fetchone()
        if not row:
            return {"status": "duplicate"}
        if not hid:
            ambiguous = len(hospitals_for(c, phone)) > 1
            c.execute("update inbound_messages set reason=%s where id=%s",
                      ("number registered with several hospitals; no #code" if ambiguous else "number not registered", row["id"]))
            if kind in MEDIA:                      # keep the photo itself, unread
                jobs.enqueue(c, hospital_id=None, engine="ingestion", kind="whatsapp.keep_media",
                             payload={"message_id": str(row["id"]), "media_id": (m.get(kind) or {}).get("id")}, run_mode="assist",
                             key=f"wa-keep:{row['id']}")
            if ambiguous:
                jobs.enqueue(c, hospital_id=str(hospitals_for(c, phone)[0]["hospital_id"]), engine="ingestion", kind="whatsapp.ask_code", payload={"to": phone}, run_mode="assist",
                             key=f"wa-ask:{row['id']}")
            return {"status": "unknown_sender"}
        jobs.enqueue(c, hospital_id=hid, engine="ingestion", kind="whatsapp.process", payload={"message_id": str(row["id"]),
                     "media_id": (m.get(kind) or {}).get("id") if kind in MEDIA else None, "filename": (m.get(kind) or {}).get("filename")},
                     run_mode="assist", key=f"wa:{row['id']}")
    return {"id": str(row["id"]), "status": "received"}


# ---------------------------------------------------------------- processing
@jobs.handler("whatsapp.keep_media")
def keep_media(c, job):
    m = c.execute("select * from inbound_messages where id=%s", (job["payload"]["message_id"],)).fetchone()
    data, mime = download_media(job["payload"]["media_id"])
    path = f"unknown/whatsapp/media/{hashlib.sha256(data).hexdigest()}"
    storage.put(path, data, mime)
    c.execute("update inbound_messages set reason = reason || %s where id=%s", (f"; media kept at {path} (unread)", m["id"]))
    log.info("whatsapp media from an unknown number kept unread")
    return {"kept": path}


@jobs.handler("whatsapp.ask_code")
def ask_code(c, job):
    """A number registered with several hospitals must say which one; free reply inside the window they just opened."""
    hs = c.execute("""select h.slug from registered_senders s join hospitals h on h.id=s.hospital_id
                      where s.channel='whatsapp' and s.active and s.address=%s order by h.slug""", (job["payload"]["to"],)).fetchall()
    any_h = c.execute("""select hospital_id from registered_senders where channel='whatsapp' and address=%s limit 1""",
                      (job["payload"]["to"],)).fetchone()
    reply(c, str(any_h["hospital_id"]), job["payload"]["to"], "You work with more than one hospital on Aeternix. Start your message "
          "with the hospital code, for example " + ", ".join("#" + h["slug"] for h in hs) + ", and send it again.", case_id=None)
    return {}


@jobs.handler("whatsapp.process")
def process(c, job):
    p = job["payload"]
    m = c.execute("select * from inbound_messages where id=%s", (p["message_id"],)).fetchone()
    hid = str(m["hospital_id"])
    docs = []
    if p.get("media_id"):
        data, mime = download_media(p["media_id"])
        if data[:5] == b"%PDF-":
            mime = "application/pdf"
        if mime in inbox.DOC_MIME:
            d = inbox.ingest_bytes(c, hid, data, p.get("filename") or f"whatsapp.{mime.split('/')[-1]}", mime, channel="whatsapp",
                                   source_ref=m["external_id"], effective_at=m["sent_at"] or m["received_at"], message_id=str(m["id"]))
            docs.append(d)
    text = re.sub(r"^\s*#[a-z0-9-]+\s*", "", m["body"] or "", flags=re.I)
    case_id, method = None, None
    if m["context_id"]:                            # a reply to one of our messages about a claim
        r = c.execute("select case_id from outbound_messages where external_id=%s", (m["context_id"],)).fetchone()
        if r and r["case_id"]:
            case_id, method = str(r["case_id"]), "reply"
    if not case_id:
        texts = [text] + [r["t"] or "" for r in c.execute(
            "select string_agg(text, E'\\n' order by page) t from document_pages where document_id = any(%s::uuid[]) group by document_id",
            (docs,)).fetchall()]
        case_id, method = inbox.find_case(c, hid, texts)
    pending = c.execute("""select id from inbound_messages where hospital_id=%s and channel='whatsapp' and from_address=%s and status='processed'
                           and case_id is null and documents > 0 and received_at > now() - make_interval(mins => %s) and id <> %s""",
                        (hid, m["from_address"], PENDING_MINUTES, m["id"])).fetchall()
    if case_id:
        all_docs = docs + [str(r["id"]) for r in c.execute("select id from documents where message_id = any(%s::uuid[])",
                                                         ([str(x["id"]) for x in pending],)).fetchall()]
        inbox.attach(c, all_docs, case_id, method)
        for x in pending:
            c.execute("update inbound_messages set case_id=%s, link_method='followup' where id=%s", (case_id, x["id"]))
        num = c.execute("select case_number from cases where id=%s", (case_id,)).fetchone()["case_number"]
        if all_docs:
            jobs.emit(c, hospital_id=hid, name="documents.added", case_id=case_id, payload={"documents": all_docs, "channel": "whatsapp"})
            reply(c, hid, m["from_address"], f"Added {len(all_docs)} document(s) to claim {num}.", case_id=case_id)
    elif docs:
        reply(c, hid, m["from_address"], "Got it. Which claim is this for? Reply with the claim number, pre-auth number or UHID.", case_id=None)
    c.execute("update inbound_messages set status='processed', case_id=%s, link_method=%s, documents=%s where id=%s",
              (case_id, method if case_id else None, len(docs), m["id"]))
    return {"documents": len(docs), "case_id": case_id, "method": method, "pending_linked": len(pending) if case_id else 0}


# ---------------------------------------------------------------- sending
def _window_open(c, hospital_id: str, to: str) -> bool:
    """Free replies are allowed within 24 hours of the person's last message to us."""
    r = c.execute("""select max(received_at) t from inbound_messages where channel='whatsapp' and from_address=%s""", (to,)).fetchone()
    return bool(r and r["t"] and r["t"] > datetime.now(timezone.utc) - timedelta(hours=24))


def _post(payload: dict) -> tuple[str | None, str | None]:
    s = get_settings()
    if not (s.whatsapp_token and s.whatsapp_phone_number_id):
        return None, "WhatsApp is not configured"
    r = http("POST", f"{s.whatsapp_api_base}/{s.whatsapp_phone_number_id}/messages", json=payload)
    if r.status_code >= 300:
        try:
            e = r.json().get("error", {})
            return None, f"{e.get('code')}: {e.get('message')}"[:300]
        except ValueError:
            return None, f"HTTP {r.status_code}"
    return r.json()["messages"][0]["id"], None


def render(template: str, params: list[str]) -> str:
    body = TEMPLATES[template]["body"]
    for i, v in enumerate(params, start=1):
        body = body.replace("{{" + str(i) + "}}", str(v))
    return body


def send(c, *, hospital_id: str, to: str, template: str, params: list[str], kind: str, case_id: str | None = None,
         mode: str | None = None) -> dict:
    """An approved template message. Raises run_mode.OutboundRefused in replay / shadow (recorded, not sent)."""
    t = TEMPLATES[template]
    if len(params) != t["params"]:
        raise ValueError(f"{template} takes {t['params']} parameters")
    try:
        run_mode.guard(c, hospital_id=hospital_id, case_id=case_id, channel="whatsapp", kind=kind, mode=mode)
    except run_mode.OutboundRefused:
        c.execute("""insert into outbound_messages (hospital_id, case_id, channel, to_address, kind, template, params, body, status, error)
                     values (%s,%s,'whatsapp',%s,%s,%s,%s,%s,'refused','run mode')""",
                  (hospital_id, case_id, to, kind, template, Jsonb(params), render(template, params)))
        raise
    payload = {"messaging_product": "whatsapp", "to": to.lstrip("+"), "type": "template",
               "template": {"name": template, "language": {"code": t.get("language", "en")},
                            "components": [{"type": "body", "parameters": [{"type": "text", "text": str(p)} for p in params]}]
                            + ([{"type": "button", "sub_type": "url", "index": "0", "parameters": [{"type": "text", "text": str(params[0])}]}]
                               if t.get("otp_button") else [])}}
    ext, err = _post(payload)
    row = c.execute("""insert into outbound_messages (hospital_id, case_id, channel, to_address, kind, template, params, body, external_id, status, error)
                       values (%s,%s,'whatsapp',%s,%s,%s,%s,%s,%s,%s,%s) returning id, external_id, status""",
                    (hospital_id, case_id, to, kind, template, Jsonb(params), render(template, params), ext, "sent" if ext else "failed", err)).fetchone()
    return dict(row)


def reply(c, hospital_id: str, to: str, text: str, *, case_id: str | None) -> dict | None:
    """A free-text receipt or question to the person who just wrote to us, only inside the 24-hour window they opened
    (Meta's rule). Receipts are operational, not engine output, so they go in shadow too (logged); never in replay."""
    if not _window_open(c, hospital_id, to):
        return None
    if case_id and run_mode.mode_of(c, case_id) == "replay":
        return None
    c.execute("""insert into outbound_log (hospital_id, case_id, run_mode, channel, kind, allowed, reason)
                 values (%s,%s,%s,'whatsapp','receipt',true,'reply to the sender')""",
              (hospital_id, case_id, run_mode.mode_of(c, case_id) if case_id else run_mode.default_mode(c, hospital_id)))
    ext, err = _post({"messaging_product": "whatsapp", "to": to.lstrip("+"), "type": "text", "text": {"body": text[:4000]}})
    return dict(c.execute("""insert into outbound_messages (hospital_id, case_id, channel, to_address, kind, body, external_id, status, error)
                             values (%s,%s,'whatsapp',%s,'reply',%s,%s,%s,%s) returning id, external_id, status""",
                          (hospital_id, case_id, to, text, ext, "sent" if ext else "failed", err)).fetchone())


# ---------------------------------------------------------------- operator view of numbers nobody registered
from fastapi import Depends  # noqa: E402

from .auth import User, current_user  # noqa: E402


@router.get("/whatsapp/unknown")
def unknown(user: User = Depends(current_user)):
    """Messages from numbers no hospital registered (kept, unread). Aeternix operators only: they belong to no hospital."""
    if user.staff_role != "operator":
        raise HTTPException(403, "Aeternix operators only")
    with tx() as c:
        return c.execute("""select id, from_address, kind, received_at, reason from inbound_messages
                            where channel='whatsapp' and hospital_id is null order by received_at desc limit 200""").fetchall()
