"""Engine 6, Query (29 Nov architecture, section 12).

A payer query is answered from the claim's own record:
  1. split into asks, each with one label (model, small tier, schema-checked);
  2. evidence gathered by code per label: documents by type, the pages clinical defence cited, the bill
     arithmetic and policy facts (D0, computed by code);
  3. precedent: up to 5 accepted replies to the same payer and label (tone and structure only, never facts);
  4. one reply drafted (model, mid tier) with a citation on every factual sentence: [D<n> p<page>];
  5. verified: every quote must be on the cited page (code), and every cited sentence must be supported by
     its quote (model, small tier, yes/no). Unsupported sentences are removed; their ask becomes needs_input,
     and a task goes to whoever holds the missing piece;
  6. routed: a clinical ask needs the treating doctor's sign-off, else the desk's;
  7. learned: the reply actually sent is diffed against the draft (edit_ratio); the payer's next event marks
     it accepted or failed; accepted replies become precedent.
The engine never invents a test result, a date or a clinical finding. Shadow claims: drafts are stored for
comparison; nothing is signed off.
"""
from __future__ import annotations

import hashlib
import json
import re
from difflib import SequenceMatcher

from fastapi import APIRouter, Depends, HTTPException
from psycopg.types.json import Jsonb
from pydantic import BaseModel

from . import gateway as gw
from .auth import User, current_user
from .db import tx
from .reader import quote_on_page

LABELS = ["missing_document", "clinical_clarification", "billing_justification", "policy_question", "identity_kyc", "other"]
QUOTE_MIN = 0.9
MAX_EVIDENCE_CHARS = 30000

# words in an ask -> the document types that answer it
DOC_HINTS = [
    (r"discharge summary|dis\.? summary", ["discharge_summary"]), (r"final bill|itemi[sz]ed bill|hospital bill|bill break", ["bill"]),
    (r"pharmacy|medicine bill|consumable", ["bill"]), (r"usg|ultrasound|sonograph|x-?ray|ct\b|mri|report|investigation|lab|biopsy|histopath",
                                                        ["investigation"]),
    (r"ot notes?|operation notes?|operative|surgery notes?", ["ot_notes"]), (r"implant|sticker|invoice|stent|lens", ["implant_invoice"]),
    (r"icu|vitals|chart", ["icu_chart"]), (r"admission|case sheet|history|chief complaint", ["admission_note"]),
    (r"consent", ["consent"]), (r"referral", ["referral"]), (r"id proof|aadhaa?r|pan|kyc|photo id", ["id_proof"]),
    (r"policy|e-?card|member", ["policy_card"]), (r"prescription", ["prescription"]),
]
LABEL_DOCS = {
    "clinical_clarification": ["discharge_summary", "admission_note", "investigation", "ot_notes", "icu_chart", "prescription"],
    "billing_justification": ["bill", "implant_invoice"],
    "policy_question": ["policy_card"],
    "identity_kyc": ["id_proof", "policy_card"],
    "missing_document": [],
    "other": ["discharge_summary", "admission_note"],
}

SPLIT_SCHEMA = {"type": "object", "properties": {"asks": {"type": "array", "items": {"type": "object", "properties": {
    "text": {"type": "string"}, "label": {"type": "string", "enum": LABELS}, "evidence_needed": {"type": "string"}},
    "required": ["text", "label", "evidence_needed"]}}}, "required": ["asks"]}
DRAFT_SCHEMA = {"type": "object", "properties": {
    "subject": {"type": "string"},
    "answers": {"type": "array", "items": {"type": "object", "properties": {
        "ask_no": {"type": "integer"},
        "sentences": {"type": "array", "items": {"type": "object", "properties": {
            "s": {"type": "string"}, "courtesy": {"type": "boolean"},
            "cites": {"type": "array", "items": {"type": "object", "properties": {
                "ref": {"type": "string"}, "page": {"type": "integer"}, "quote": {"type": "string"}},
                "required": ["ref", "page", "quote"]}}},
            "required": ["s", "courtesy", "cites"]}},
        "attachments": {"type": "array", "items": {"type": "string"}},
        "needs_input": {"type": "boolean"}},
        "required": ["ask_no", "sentences", "attachments", "needs_input"]}}},
    "required": ["subject", "answers"]}
CHECK_SCHEMA = {"type": "object", "properties": {"results": {"type": "array", "items": {"type": "object", "properties": {
    "i": {"type": "integer"}, "supported": {"type": "boolean"}}, "required": ["i", "supported"]}}}, "required": ["results"]}

MARKER = re.compile(r"\[D(\d+) p(\d+)\]")


# ---------------------------------------------------------------- evidence (code)
def doc_types_for(ask: dict) -> list[str]:
    t = ask["text"].lower() + " " + (ask.get("evidence_needed") or "").lower()
    want = [dt for rx, types in DOC_HINTS if re.search(rx, t) for dt in types]
    return list(dict.fromkeys(want + LABEL_DOCS.get(ask["label"], [])))


def facts_d0(c, case_id: str) -> str:
    """Facts computed by code from the claim record: the only numbers a reply may use without a page."""
    from .billing import _audit, _context
    row, policy, rules, hospital = _context(c, case_id, c.execute("select hospital_id from cases where id=%s", (case_id,)).fetchone()["hospital_id"])
    lines = c.execute("select * from bill_lines where case_id=%s order by position", (case_id,)).fetchall()
    out = [f"Admitted on {row['admitted_at']:%d/%m/%Y}." if row["admitted_at"] else "",
           f"Discharged on {row['discharged_at']:%d/%m/%Y}." if row["discharged_at"] else "Not yet discharged.",
           f"Provisional diagnosis: {row['provisional_dx']}." if row["provisional_dx"] else "",
           f"ICD-10: {row['icd10']}." if row["icd10"] else ""]
    if row["admitted_at"] and row["discharged_at"]:
        out.append(f"Length of stay: {max(1, (row['discharged_at'] - row['admitted_at']).days)} days.")
    if policy.sum_insured:
        out.append(f"Sum insured: Rs {policy.sum_insured:,.0f}. Balance available: Rs {policy.balance:,.0f}.")
    if lines:
        a = _audit(row, lines, policy, rules, hospital)
        by: dict[str, float] = {}
        for l in lines:
            if l["to_payer"]:
                by[l["category"]] = by.get(l["category"], 0) + float(l["qty"]) * float(l["rate"])
        out.append(f"Gross bill: Rs {a['gross']:,.0f}. Claimed from the payer: Rs {a['claimed_gross']:,.0f}.")
        out += [f"Billed for {k}: Rs {v:,.0f}." for k, v in sorted(by.items())]
        if a.get("room_days"):
            out.append(f"Room days billed: {a['room_days']:g}.")
    if row["approved_amount"]:
        out.append(f"Approved so far: Rs {float(row['approved_amount']):,.0f}.")
    return " ".join(x for x in out if x)


def gather(c, case_id: str, asks: list[dict]) -> tuple[list[dict], dict[int, list[str]]]:
    """Evidence list (D0 computed facts, then D1..Dn documents, pages with text) and which refs each ask may use."""
    docs = c.execute("""select d.id, d.doc_type, d.filename, json_agg(json_build_object('page', p.page, 'text', p.text) order by p.page) as pages
                        from documents d join document_pages p on p.document_id = d.id where d.case_id=%s
                        group by d.id order by min(d.created_at)""", (case_id,)).fetchall()
    cited = set()
    cd = c.execute("select answers from clinical_defence_runs where case_id=%s and status <> 'error' order by id desc limit 1",
                   (case_id,)).fetchone()
    for a in (cd or {}).get("answers") or []:
        cited |= {e.get("document_id") for e in a.get("evidence") or [] if e.get("document_id")}
    ev = [{"ref": "D0", "kind": "computed", "label": "Facts computed from the claim record",
           "pages": [{"page": 1, "text": facts_d0(c, case_id)}]}]
    per_ask: dict[int, list[str]] = {}
    used = len(ev[0]["pages"][0]["text"])
    for i, ask in enumerate(asks, start=1):
        want = doc_types_for(ask)
        refs = ["D0"]
        for d in docs:
            if d["doc_type"] not in want and not (ask["label"] == "clinical_clarification" and str(d["id"]) in cited):
                continue
            existing = next((e for e in ev if e.get("document_id") == str(d["id"])), None)
            if not existing:
                pages = [{"page": p["page"], "text": (p["text"] or "")[:4000]} for p in d["pages"] if (p["text"] or "").strip()]
                size = sum(len(p["text"]) for p in pages)
                if not pages or used + size > MAX_EVIDENCE_CHARS:
                    continue
                used += size
                existing = {"ref": f"D{len(ev)}", "kind": "document", "document_id": str(d["id"]), "doc_type": d["doc_type"],
                            "label": f"{d['doc_type'].replace('_', ' ')} ({d['filename']})", "pages": pages}
                ev.append(existing)
            refs.append(existing["ref"])
        per_ask[i] = refs
    return ev, per_ask


# ---------------------------------------------------------------- verification (code, then model yes/no)
def is_courtesy(sentence: dict) -> bool:
    """A courtesy sentence ("Please find the documents attached.") needs no citation, and may carry no facts."""
    return bool(sentence.get("courtesy")) and not re.search(r"\d", sentence.get("s", "")) and len(sentence.get("s", "").split()) <= 25


def verify(draft: dict, ev: list[dict], per_ask: dict[int, list[str]], *, hospital_id, case_id, actor_id) -> tuple[list[dict], list[dict]]:
    """Returns (answers with verified cites, removed sentences). Unsupported facts never survive."""
    by_ref = {e["ref"]: e for e in ev}
    removed, to_check = [], []
    answers = []
    for a in draft.get("answers") or []:
        n = a.get("ask_no")
        allowed = set(per_ask.get(n, ["D0"]))
        kept = []
        for s in a.get("sentences") or []:
            if is_courtesy(s):
                kept.append({"s": s["s"], "courtesy": True, "cites": []})
                continue
            good = []
            for ct in s.get("cites") or []:
                e = by_ref.get(ct.get("ref"))
                if not e or ct.get("ref") not in allowed and ct.get("ref") != "D0":
                    continue
                pg = next((p for p in e["pages"] if p["page"] == ct.get("page")), None)
                score = quote_on_page(ct.get("quote", ""), pg["text"]) if pg else 0.0
                if score < QUOTE_MIN:                       # wrong page number: look on the document's other pages
                    alt = max(((quote_on_page(ct.get("quote", ""), p["text"]), p["page"]) for p in e["pages"]), default=(0.0, 0))
                    if alt[0] >= QUOTE_MIN:
                        score, ct = alt[0], {**ct, "page": alt[1]}
                if score >= QUOTE_MIN:
                    good.append({**ct, "verified": True})
            if not good:
                removed.append({"ask_no": n, "s": s.get("s", ""), "why": "no citation found in the record" if s.get("cites") else "no citation"})
                continue
            kept.append({"s": s["s"], "courtesy": False, "cites": good})
            to_check.append((n, len(kept) - 1, s["s"], [g["quote"] for g in good]))
        answers.append({"ask_no": n, "sentences": kept, "attachments": [r for r in a.get("attachments") or [] if r in by_ref and r != "D0"],
                        "needs_input": bool(a.get("needs_input"))})
    # model yes/no: is each cited sentence supported by its quotes?
    if to_check:
        items = [{"i": i, "sentence": s, "quotes": q} for i, (_, _, s, q) in enumerate(to_check)]
        try:
            r = gw.call("check_draft", json.dumps(items, ensure_ascii=False), schema=CHECK_SCHEMA,
                        hospital_id=hospital_id, case_id=case_id, actor_id=actor_id)
            verdict = {x["i"]: x["supported"] for x in (r.data or {}).get("results") or []}
        except gw.GatewayError:
            verdict = {}                                   # no check possible: nothing passes unchecked
        drop: dict[int, set[int]] = {}
        for i, (n, k, s, _) in enumerate(to_check):
            if verdict.get(i) is not True:
                drop.setdefault(n, set()).add(k)
                removed.append({"ask_no": n, "s": s, "why": "the quote does not support it" if i in verdict else "support check unavailable"})
        for a in answers:
            if a["ask_no"] in drop:
                a["sentences"] = [x for j, x in enumerate(a["sentences"]) if j not in drop[a["ask_no"]]]
    for a in answers:
        if not any(not x["courtesy"] for x in a["sentences"]):
            a["needs_input"] = True
    return answers, removed


def compose(subject: str, answers: list[dict], asks: list[dict], ev: list[dict], ctx: dict) -> str:
    by_ref = {e["ref"]: e for e in ev}
    lines = [f"Subject: {subject}", "", "Dear Sir/Madam,", "",
             f"Ref: Claim {ctx['case_number']}, policy {ctx.get('policy_number') or '-'}.", ""]
    for a in answers:
        ask = asks[a["ask_no"] - 1] if 0 < a["ask_no"] <= len(asks) else {"evidence_needed": "the requested information"}
        parts = [x["s"].rstrip() + "".join(f" [{ct['ref']} p{ct['page']}]" for ct in x["cites"]) for x in a["sentences"]]
        if a["needs_input"]:
            parts.append(f"We will send {ask.get('evidence_needed') or 'the requested information'} separately.")
        lines.append(f"{a['ask_no']}. " + " ".join(parts))
    att = sorted({r for a in answers for r in a["attachments"]}, key=lambda r: int(r[1:]))
    if att:
        lines += ["", "Attachments:"] + [f"- [{r}] {by_ref[r]['label']}" for r in att]
    lines += ["", "Yours faithfully,", ctx.get("signatory") or "Insurance desk", ctx.get("hospital") or ""]
    return "\n".join(lines).strip()


ANSWER_LINE = re.compile(r"^\d+\.\s")
SENT_SPLIT = re.compile(r"(?<=[.!?])\s+(?=[A-Z])")
COURTESY_OK = re.compile(r"^(we will send|please find|kindly|thank you|we request|we confirm receipt)", re.I)


def uncited_sentences(body: str) -> list[str]:
    """Spec gate 3: a draft with one uncited factual sentence cannot be signed off."""
    bad = []
    for line in body.splitlines():
        if not ANSWER_LINE.match(line):
            continue
        for s in SENT_SPLIT.split(ANSWER_LINE.sub("", line)):
            s = s.strip()
            if not s or MARKER.search(s):
                continue
            if COURTESY_OK.match(s) and not re.search(r"\d", s.replace("[", "")):
                continue
            bad.append(s)
    return bad


# ---------------------------------------------------------------- the pipeline
def _ctx(c, case_id: str) -> dict:
    r = c.execute("""select cs.case_number, cs.payer_id, cs.run_mode, p.policy_number, h.name as hospital, h.letter_signatory as signatory
                     from cases cs left join policies p on p.id = cs.policy_id join hospitals h on h.id = cs.hospital_id
                     where cs.id=%s""", (case_id,)).fetchone()
    return dict(r)


def _precedent(c, hospital_id: str, payer_id, labels: list[str], text: str, *, case_id, actor_id) -> list[str]:
    rows = c.execute("""select body, embedding, labels from query_replies where hospital_id=%s and payer_id is not distinct from %s
                        and outcome='accepted' and sent_at is not null and embedding is not null and labels && %s
                        order by sent_at desc limit 200""", (hospital_id, payer_id, labels)).fetchall()
    if not rows:
        return []
    try:
        q = gw.call("index_reply", text, hospital_id=hospital_id, case_id=case_id, actor_id=actor_id).embedding
    except gw.GatewayError:
        return []

    def cos(a, b):
        n = min(len(a), len(b))
        dot = sum(a[i] * b[i] for i in range(n))
        na, nb = sum(x * x for x in a[:n]) ** 0.5, sum(x * x for x in b[:n]) ** 0.5
        return dot / (na * nb) if na and nb else 0.0
    ranked = sorted(rows, key=lambda r: -cos(q, r["embedding"]))[:5]
    return [MARKER.sub("", r["body"])[:700] for r in ranked]


def draft(*, case_id: str, query_ref: str, query_text: str, user: User) -> dict:
    with tx() as c:
        ctx = _ctx(c, case_id)
        prior = c.execute("select distinct query_ref from query_asks where case_id=%s and query_ref <> %s", (case_id, query_ref)).fetchall()
        round_no = len(prior) + 1
        earlier_asks = c.execute("select text, label, query_ref from query_asks where case_id=%s and query_ref <> %s",
                                 (case_id, query_ref)).fetchall()
    if not query_text.strip():
        raise HTTPException(422, "The query has no text to answer")

    # 1. split and label
    try:
        sp = gw.call("split_query", query_text, schema=SPLIT_SCHEMA, hospital_id=user.hospital_id, case_id=case_id, actor_id=user.id)
        asks = [a for a in (sp.data or {}).get("asks") or [] if a.get("text", "").strip()]
    except gw.GatewayError as e:
        raise HTTPException(502, {"code": "model_unavailable", "message": f"Could not read the query ({e.code}); a person drafts this one"})
    if not asks:
        asks = [{"text": query_text.strip()[:500], "label": "other", "evidence_needed": "the requested information"}]

    with tx() as c:
        # 2. evidence by code; 3. precedent
        ev, per_ask = gather(c, case_id, asks)
        precedent = _precedent(c, user.hospital_id, ctx["payer_id"], sorted({a["label"] for a in asks}), query_text,
                               case_id=case_id, actor_id=user.id)
    ev_text = "\n\n".join(f"=== {e['ref']}: {e['label']} ===\n" + "\n".join(f"--- page {p['page']} ---\n{p['text']}" for p in e["pages"]) for e in ev)
    ask_text = "\n".join(f"{i}. [{a['label']}] {a['text']} (evidence that would answer it: {a.get('evidence_needed') or '-'}; "
                         f"you may cite only {', '.join(per_ask[i])})" for i, a in enumerate(asks, start=1))
    prompt = (f"PAYER QUERY\n{query_text}\n\nASKS\n{ask_text}\n\nEVIDENCE (cite as ref + page + exact quote)\n{ev_text}"
              + ("\n\nPAST REPLIES TO THIS PAYER THAT WERE ACCEPTED (tone and structure only; never copy facts from them)\n"
                 + "\n---\n".join(precedent) if precedent else ""))
    # 4. draft
    try:
        d = gw.call("draft_reply", prompt, schema=DRAFT_SCHEMA, hospital_id=user.hospital_id, case_id=case_id, actor_id=user.id)
    except gw.GatewayError as e:
        raise HTTPException(502, {"code": "model_unavailable", "message": f"Could not draft ({e.code}); a person drafts this one"})
    # 5. verify
    answers, removed = verify(d.data or {}, ev, per_ask, hospital_id=user.hospital_id, case_id=case_id, actor_id=user.id)
    have = {a["ask_no"] for a in answers}
    answers += [{"ask_no": i, "sentences": [], "attachments": [], "needs_input": True} for i in range(1, len(asks) + 1) if i not in have]
    answers.sort(key=lambda a: a["ask_no"])
    for a in answers:
        a["label"] = asks[a["ask_no"] - 1]["label"] if 0 < a["ask_no"] <= len(asks) else "other"
    subject = (d.data or {}).get("subject") or f"Reply to query on claim {ctx['case_number']}"
    body = compose(subject, answers, asks, ev, ctx)
    # 6. route
    labels = sorted({a["label"] for a in asks})
    role = "doctor" if "clinical_clarification" in labels else "desk"

    with tx() as c:
        for i, a in enumerate(asks, start=1):
            status = "needs_input" if next((x for x in answers if x["ask_no"] == i), {}).get("needs_input") else "answered"
            c.execute("""insert into query_asks (hospital_id, case_id, query_ref, round_no, ask_no, text, label, evidence_needed, status)
                         values (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                         on conflict (case_id, query_ref, round_no, ask_no) do update set text=excluded.text, label=excluded.label,
                           evidence_needed=excluded.evidence_needed, status=excluded.status""",
                      (user.hospital_id, case_id, query_ref, round_no, i, a["text"][:2000], a["label"], a.get("evidence_needed"), status))
            if status == "needs_input":
                kind, trole = ("missing_document", "desk") if a["label"] == "missing_document" else \
                    ("clinical_clarification", "doctor") if a["label"] == "clinical_clarification" else ("query_input", "desk")
                c.execute("""insert into tasks (hospital_id, case_id, kind, role, title, due_at)
                             select %s,%s,%s,%s,%s, now() + interval '1 day'
                             where not exists (select 1 from tasks where case_id=%s and title=%s and status='open')""",
                          (user.hospital_id, case_id, kind, trole, f"Query {query_ref}, ask {i}: {a.get('evidence_needed') or a['text']}"[:200],
                           case_id, f"Query {query_ref}, ask {i}: {a.get('evidence_needed') or a['text']}"[:200]))
            # a second query on the same ask escalates to the desk head with the history (spec 12)
            again = [e for e in earlier_asks if e["label"] == a["label"] and SequenceMatcher(None, e["text"].lower(), a["text"].lower()).ratio() > 0.6]
            if again:
                c.execute("""insert into tasks (hospital_id, case_id, kind, role, title, due_at) values (%s,%s,'payer_escalation','desk',%s, now() + interval '4 hours')""",
                          (user.hospital_id, case_id, f"Asked again ({', '.join(sorted({e['query_ref'] for e in again}))} then {query_ref}): {a['text']}"[:200]))
        v = c.execute("select coalesce(max(draft_version), 0) + 1 as v from query_replies where case_id=%s and query_ref=%s and round_no=%s",
                      (case_id, query_ref, round_no)).fetchone()["v"]
        row = c.execute("""insert into query_replies (hospital_id, case_id, query_ref, round_no, draft_version, payer_id, labels, subject, body,
                           answers, evidence, attachments, removed, signoff_role, author, model, prompt_version, created_by)
                           values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'engine',%s,%s,%s) returning *""",
                        (user.hospital_id, case_id, query_ref, round_no, v, ctx["payer_id"], labels, subject, body, Jsonb(answers),
                         Jsonb([{k: e[k] for k in ("ref", "kind", "label") if k in e} | {"document_id": e.get("document_id"),
                                 "pages": [p["page"] for p in e["pages"]]} for e in ev]),
                         Jsonb(sorted({r for a in answers for r in a["attachments"]})), Jsonb(removed), role, d.model,
                         gw.load_prompt("draft_reply")["version"], user.id)).fetchone()
    return {**row, "asks": asks, "run_mode": ctx["run_mode"]}


# ---------------------------------------------------------------- routes
router = APIRouter(tags=["query engine"])


def _reply(c, reply_id: str, user: User) -> dict:
    r = c.execute("select * from query_replies where id=%s and hospital_id=%s", (reply_id, user.hospital_id)).fetchone()
    if not r:
        raise HTTPException(404, "Draft not found")
    return r


@router.post("/ui/engine/{claim_id}/queries/{query_id}/draft", status_code=201)
def draft_for_product(claim_id: str, query_id: str, user: User = Depends(current_user)):
    """Draft a reply to a query on a product claim. The query text is read from the saved claim, not from the browser."""
    from .ui_bridge import case_for
    with tx() as c:
        u = c.execute("select doc from ui_claims where hospital_id=%s and id=%s", (user.hospital_id, claim_id)).fetchone()
        case_id = case_for(c, user.hospital_id, claim_id)
    if not u or not case_id:
        raise HTTPException(404, "Claim not found or not yet in the engine")
    q = next((x for x in u["doc"].get("queries") or [] if x.get("id") == query_id), None)
    if not q:
        raise HTTPException(404, "Query not found on this claim")
    return draft(case_id=case_id, query_ref=query_id, query_text=q.get("text") or "", user=user)


@router.post("/cases/{case_id}/queries/{query_id}/draft", status_code=201)
def draft_for_case(case_id: str, query_id: str, user: User = Depends(current_user)):
    with tx() as c:
        q = c.execute("select query_text from queries where id=%s and case_id=%s and hospital_id=%s",
                      (query_id, case_id, user.hospital_id)).fetchone()
    if not q:
        raise HTTPException(404, "Query not found")
    return draft(case_id=case_id, query_ref=query_id, query_text=q["query_text"], user=user)


@router.get("/cases/{case_id}/query-replies")
def list_replies(case_id: str, query_ref: str | None = None, user: User = Depends(current_user)):
    with tx() as c:
        if not c.execute("select 1 from cases where id=%s and hospital_id=%s", (case_id, user.hospital_id)).fetchone():
            raise HTTPException(404, "Case not found")
        q = "select * from query_replies where case_id=%s" + (" and query_ref=%s" if query_ref else "") + " order by created_at desc"
        rows = c.execute(q, (case_id, query_ref) if query_ref else (case_id,)).fetchall()
        asks = c.execute("select * from query_asks where case_id=%s" + (" and query_ref=%s" if query_ref else "") + " order by round_no, ask_no",
                         (case_id, query_ref) if query_ref else (case_id,)).fetchall()
    return {"replies": rows, "asks": asks}


class EditIn(BaseModel):
    body: str


@router.post("/query-replies/{reply_id}/edit", status_code=201)
def edit(reply_id: str, body: EditIn, user: User = Depends(current_user)):
    """A person's edit is a new draft version. Its uncited sentences are listed; it can't be signed off until fixed."""
    with tx() as c:
        r = _reply(c, reply_id, user)
        v = c.execute("select max(draft_version) + 1 as v from query_replies where case_id=%s and query_ref=%s and round_no=%s",
                      (r["case_id"], r["query_ref"], r["round_no"])).fetchone()["v"]
        row = c.execute("""insert into query_replies (hospital_id, case_id, query_ref, round_no, draft_version, payer_id, labels, subject,
                           body, answers, evidence, attachments, removed, signoff_role, author, model, prompt_version, created_by)
                           select hospital_id, case_id, query_ref, round_no, %s, payer_id, labels, subject, %s, answers, evidence,
                                  attachments, '[]', signoff_role, 'person', model, prompt_version, %s
                           from query_replies where id=%s returning *""", (v, body.body, user.id, reply_id)).fetchone()
    return {**row, "uncited": uncited_sentences(body.body)}


@router.post("/query-replies/{reply_id}/signoff")
def signoff(reply_id: str, user: User = Depends(current_user)):
    from .run_mode import needs_signoff
    with tx() as c:
        r = _reply(c, reply_id, user)
        if not needs_signoff(c, str(r["case_id"])):
            raise HTTPException(409, {"code": "no_signoff_in_mode", "message": "Shadow and replay drafts are kept for comparison; nothing is signed off"})
        if r["signoff_role"] == "doctor" and user.role not in ("doctor", "admin"):
            raise HTTPException(403, {"code": "clinician_gate", "message": "This reply answers a clinical ask: the treating doctor signs it off"})
        if r["signoff_role"] == "desk" and user.role not in ("desk", "admin", "owner"):
            raise HTTPException(403, {"code": "role", "message": "The insurance desk signs this reply off"})
        bad = uncited_sentences(r["body"])
        if bad:
            raise HTTPException(422, {"code": "uncited_sentence", "message": f"{len(bad)} sentence(s) have no citation", "sentences": bad[:5]})
        latest = c.execute("select max(draft_version) v from query_replies where case_id=%s and query_ref=%s and round_no=%s",
                           (r["case_id"], r["query_ref"], r["round_no"])).fetchone()["v"]
        if r["draft_version"] != latest:
            raise HTTPException(409, {"code": "not_latest", "message": "A newer draft exists; sign off that one"})
        return c.execute("""update query_replies set signed_off_by=%s, signed_name=%s, signed_at=now() where id=%s returning *""",
                         (user.id, user.full_name, reply_id)).fetchone()


class SentIn(BaseModel):
    body: str | None = None      # what actually went to the payer (defaults to the signed draft)


@router.post("/query-replies/{reply_id}/sent")
def mark_sent(reply_id: str, body: SentIn, user: User = Depends(current_user)):
    """Record the reply the desk sent. edit_ratio compares it with the engine's own first draft (spec 12, step 8)."""
    from .run_mode import needs_signoff
    with tx() as c:
        r = _reply(c, reply_id, user)
        if needs_signoff(c, str(r["case_id"])) and not r["signed_at"]:
            raise HTTPException(409, {"code": "not_signed", "message": "Sign off the reply before recording it as sent"})
        sent = body.body or r["body"]
        engine_draft = c.execute("""select body from query_replies where case_id=%s and query_ref=%s and round_no=%s and author='engine'
                                    order by draft_version limit 1""", (r["case_id"], r["query_ref"], r["round_no"])).fetchone()
        ratio = round(1 - SequenceMatcher(None, (engine_draft or r)["body"], sent).ratio(), 3)
        row = c.execute("""update query_replies set sent_at=now(), sent_body_sha256=%s, edit_ratio=%s where id=%s returning *""",
                        (hashlib.sha256(sent.encode()).hexdigest(), ratio, reply_id)).fetchone()
    try:
        emb = gw.call("index_reply", MARKER.sub("", sent), hospital_id=user.hospital_id, case_id=str(r["case_id"]), actor_id=user.id).embedding
        with tx() as c:
            c.execute("update query_replies set embedding=%s where id=%s", (Jsonb(emb), reply_id))
    except gw.GatewayError:
        pass
    return row


class OutcomeIn(BaseModel):
    outcome: str


@router.post("/query-replies/{reply_id}/outcome")
def outcome(reply_id: str, body: OutcomeIn, user: User = Depends(current_user)):
    """accepted: the payer's next event was an approval; failed: another query on the same ask."""
    if body.outcome not in ("accepted", "failed"):
        raise HTTPException(422, "outcome must be accepted or failed")
    with tx() as c:
        _reply(c, reply_id, user)
        return c.execute("update query_replies set outcome=%s where id=%s returning *", (body.outcome, reply_id)).fetchone()
