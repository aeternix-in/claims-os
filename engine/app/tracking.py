"""Engine 5, Tracking: payer letters into events and deductions, bank statements into credits, and the strict
bank match (29 Nov architecture, section 11). Used by Replay now and by live claims later.

Deduction reasons are a fixed list; each line gets one code (rules first, the model only when no rule fits) and a
cause: preventable (the packet could have avoided it), policy, tariff or unknown. Only preventable deductions count
towards the Scrubber's catch rate. Deduction lines must sum to claimed minus settled within Rs 1, or the letter goes
to review.

Bank matching, in this order, stopping at the first unique match: UTR in the narration; amount exactly equal to
settled minus TDS within 10 days after the advice; one credit equal to the sum of several settled claims of the same
payer (subset sum over at most 30 candidates, accepted only if exactly one subset fits). Anything else stays
unmatched for a person. There is no fuzzy match: a wrong match is worse than none.
"""
from __future__ import annotations

import csv
import io
import itertools
import re
from datetime import date, datetime, timedelta
from decimal import Decimal

from . import gateway as gw

REASON_CODES = ["ROOM_RENT_EXCESS", "PROPORTIONATE", "NON_PAYABLE", "TARIFF_OR_PACKAGE_DIFF", "SUBLIMIT", "COPAY",
                "AGREED_DISCOUNT", "DOCUMENT_MISSING", "NOT_MEDICALLY_JUSTIFIED", "EXCESS_LOS", "POLICY_EXCLUSION",
                "WAITING_PERIOD", "DUPLICATE", "TDS", "OTHER"]
REASON_RULES = [  # first match wins; order matters (proportionate before room rent)
    ("PROPORTIONATE", r"proportionat"),
    ("ROOM_RENT_EXCESS", r"room (rent|charges?|category).*(above|exceed|excess|eligib|limit)|excess room|room rent excess"),
    ("NON_PAYABLE", r"non[- ]?payable|non[- ]?medical|not payable as per irdai|admission kit|toiletr|registration charges"),
    ("TARIFF_OR_PACKAGE_DIFF", r"tariff|package (rate|difference|cap)|as per (mou|agreed) rate|rate difference"),
    ("SUBLIMIT", r"sub[- ]?limit|capping|capped"),
    ("COPAY", r"co[- ]?pay"),
    ("AGREED_DISCOUNT", r"discount"),
    ("DOCUMENT_MISSING", r"not (submitted|provided|enclosed)|document(s)? (missing|awaited)|report (not|missing)"),
    ("EXCESS_LOS", r"length of stay|excess (stay|days)|\blos\b|extra day"),
    ("NOT_MEDICALLY_JUSTIFIED", r"not (medically )?justified|medical necessity|not necessary|unjustified"),
    ("POLICY_EXCLUSION", r"exclu|not covered"),
    ("WAITING_PERIOD", r"waiting period"),
    ("DUPLICATE", r"duplicate"),
    ("TDS", r"\btds\b|tax deducted"),
]
CAUSE = {"NON_PAYABLE": "preventable", "DOCUMENT_MISSING": "preventable", "TARIFF_OR_PACKAGE_DIFF": "preventable",
         "EXCESS_LOS": "preventable", "NOT_MEDICALLY_JUSTIFIED": "preventable", "ROOM_RENT_EXCESS": "preventable",
         "PROPORTIONATE": "preventable", "SUBLIMIT": "policy", "COPAY": "policy", "POLICY_EXCLUSION": "policy",
         "WAITING_PERIOD": "policy", "AGREED_DISCOUNT": "tariff", "DUPLICATE": "unknown", "TDS": "unknown", "OTHER": "unknown"}

MONEY = r"(?:rs\.?|inr|₹)?\s*([\d,]+(?:\.\d{1,2})?)"
DATE_RX = r"(\d{1,2}[/\-.]\d{1,2}[/\-.]\d{2,4})"


def money(s: str | None) -> Decimal | None:
    if not s:
        return None
    try:
        return Decimal(s.replace(",", ""))
    except Exception:
        return None


def parse_date(s: str | None) -> date | None:
    if not s:
        return None
    for f in ("%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%d/%m/%y", "%Y-%m-%d"):
        try:
            return datetime.strptime(s.strip(), f).date()
        except ValueError:
            pass
    return None


REASON_SCHEMA = {"type": "object", "properties": {"code": {"type": "string", "enum": REASON_CODES}}, "required": ["code"]}


def reason_code(text: str) -> tuple[str, str]:
    """(code, method). Rules first; the model maps the rest; OTHER when neither is sure."""
    t = text.lower()
    for code, rx in REASON_RULES:
        if re.search(rx, t):
            return code, "rules"
    try:
        r = gw.call("map_deduction_reason", text, schema=REASON_SCHEMA)
        return (r.data or {}).get("code", "OTHER"), "model"
    except gw.GatewayError:
        return "OTHER", "rules"


def parse_letter(text: str) -> dict:
    """A payer letter (text layer) into {kind, claim_no, preauth_no, claimed, settled, tds, net, utr, deductions[], ok}.
    Scans without text go to the model (read_settlement_letter) by the caller."""
    t = text
    low = t.lower()
    kind = ("settlement_advice" if re.search(r"settlement advice|amount settled|net amount paid", low) else
            "rejection" if re.search(r"repudiat|rejected", low) else
            "query" if re.search(r"query|deficiency|please submit|kindly submit", low) else
            "final_approved" if re.search(r"final approval|authori[sz]ed amount", low) else "other")

    def grab(rx):
        m = re.search(rx, t, re.I | re.M)
        return m.group(1).strip() if m else None
    out = {"kind": kind, "claim_no": grab(r"claim (?:no|number)\.?\s*[:\-]\s*(\S+)"),
           "preauth_no": grab(r"pre-?auth(?:ori[sz]ation)? (?:no|number)\.?\s*[:\-]\s*(\S+)"),
           "policy_no": grab(r"policy (?:no|number)\.?\s*[:\-]\s*(\S+)"),
           "claimed": money(grab(r"amount claimed\s*[:\-]\s*" + MONEY)),
           "settled": money(grab(r"amount settled\s*[:\-]\s*" + MONEY)),
           "tds": money(grab(r"tds(?: deducted)?\s*[:\-]\s*" + MONEY)),
           "net": money(grab(r"net amount paid\s*[:\-]\s*" + MONEY)),
           "utr": grab(r"utr(?: no)?\.?\s*[:\-]\s*([A-Z0-9]+)"),
           "date": parse_date(grab(r"^date\s*[:\-]\s*" + DATE_RX)),
           "text": None}
    if kind == "query":
        m = re.search(r"(please submit|kindly submit|kindly provide|please provide|kindly justify|please justify)(.+)", t, re.I | re.S)
        out["text"] = (m.group(0) if m else t)[:1000].strip()
    ded = []
    for m in re.finditer(r"^\s*(?:rs\.?|inr|₹)\s*([\d,]+(?:\.\d{1,2})?)\s*[-:–]\s*(.+)$", t, re.I | re.M):
        amt, reason = money(m.group(1)), m.group(2).strip()
        if amt is not None and not re.match(r"(amount|tds|net)\b", reason, re.I):
            ded.append({"amount": amt, "reason_text": reason})
    out["deductions"] = ded
    if kind == "settlement_advice" and out["claimed"] is not None and out["settled"] is not None:
        out["sum_ok"] = abs(sum((x["amount"] for x in ded), Decimal(0)) - (out["claimed"] - out["settled"])) <= 1
    else:
        out["sum_ok"] = None
    return out


# ---------------------------------------------------------------- bank statements
BANK_COLS = {
    "date": ["txn date", "transaction date", "date", "value date", "posting date"],
    "narration": ["narration", "description", "particulars", "remarks", "details"],
    "ref": ["chq/ref no", "ref no", "reference", "cheque no", "utr", "ref"],
    "credit": ["deposit", "credit", "cr", "credit amount", "deposits"],
}


def _norm(h: str) -> str:
    return re.sub(r"[^a-z0-9/]", " ", h.lower()).strip()


def parse_bank_csv(data: bytes) -> list[dict]:
    """Credits only. Columns found by name (a per-bank profile can override later)."""
    rows = list(csv.reader(io.StringIO(data.decode("utf-8-sig", errors="replace"))))
    if not rows:
        return []
    head = [_norm(h) for h in rows[0]]
    col = {}
    for k, names in BANK_COLS.items():
        for n in names:
            if n in head:
                col[k] = head.index(n)
                break
    if not {"date", "narration", "credit"} <= set(col):
        raise ValueError(f"bank statement columns not recognised: {rows[0]}")
    out = []
    for r in rows[1:]:
        if len(r) <= max(col.values()):
            continue
        amt = money(r[col["credit"]]) if r[col["credit"]].strip() else None
        dt = parse_date(r[col["date"]])
        if not amt or amt <= 0 or not dt:
            continue
        narr = r[col["narration"]].strip()
        ref = r[col["ref"]].strip() if "ref" in col else ""
        m = re.search(r"\b([A-Z]{4}[A-Z0-9]{8,18})\b", narr)
        out.append({"txn_date": dt, "narration": narr, "reference": ref, "amount": amt, "utr": m.group(1) if m else None,
                    "raw": dict(zip(rows[0], r))})
    return out


GENERIC = {"insurer", "insurance", "company", "ltd", "limited", "general", "health", "tpa", "the", "india", "co", "pvt", "private"}


def _tokens(payer: str | None) -> set[str]:
    """Words that identify a payer in a bank narration. Generic words ('insurance', 'health') identify nobody."""
    words = re.findall(r"[a-z0-9]+", (payer or "").lower())
    return {w for w in words if len(w) > 2 and w not in GENERIC} | ({"".join(words)} if words else set())


def match_credits(credits: list[dict], claims: list[dict], window_days: int = 10, max_subset: int = 30) -> list[dict]:
    """credits: [{id, txn_date, narration, amount, utr}]; claims: [{case_id, payer, tpa, net, utr, settled_on}].
    Returns [{credit_id, case_ids, method}] for unique matches only."""
    open_claims = {c["case_id"]: c for c in claims if c.get("net") is not None}
    done: set = set()
    out = []

    def payer_ok(cr, cl):
        n = cr["narration"].lower().replace(" ", "")
        return any(t in n for t in _tokens(cl.get("payer")) | _tokens(cl.get("tpa")))

    def in_window(cr, cl):
        if not cl.get("settled_on"):
            return False
        delta = (cr["txn_date"] - cl["settled_on"]).days
        return 0 <= delta <= window_days

    # 1. UTR
    for cr in credits:
        hits = [c for c in open_claims.values() if c["case_id"] not in done and c.get("utr")
                and (c["utr"] == cr.get("utr") or c["utr"] in cr["narration"])]
        if len(hits) == 1:
            out.append({"credit_id": cr["id"], "case_ids": [hits[0]["case_id"]], "method": "utr"})
            done.add(hits[0]["case_id"])
    matched_credits = {m["credit_id"] for m in out}
    # 2. exact amount (settled minus TDS) within the window; unique across every open claim
    for cr in credits:
        if cr["id"] in matched_credits:
            continue
        hits = [c for c in open_claims.values() if c["case_id"] not in done and Decimal(str(c["net"])) == Decimal(str(cr["amount"]))
                and in_window(cr, c) and payer_ok(cr, c)]
        if len(hits) == 1:
            # another credit with the same amount in the window would make this a guess: refuse
            twins = [x for x in credits if x["id"] != cr["id"] and x["id"] not in matched_credits
                     and Decimal(str(x["amount"])) == Decimal(str(cr["amount"])) and abs((x["txn_date"] - cr["txn_date"]).days) <= window_days]
            if not twins:
                out.append({"credit_id": cr["id"], "case_ids": [hits[0]["case_id"]], "method": "exact_amount"})
                done.add(hits[0]["case_id"])
                matched_credits.add(cr["id"])
    # 3. one credit paying several claims of one payer: exactly one subset must fit
    for cr in credits:
        if cr["id"] in matched_credits:
            continue
        cands = [c for c in open_claims.values() if c["case_id"] not in done and in_window(cr, c) and payer_ok(cr, c)][:max_subset]
        target = Decimal(str(cr["amount"]))
        fits = []
        for k in range(2, min(len(cands), 6) + 1):
            for combo in itertools.combinations(cands, k):
                if sum(Decimal(str(c["net"])) for c in combo) == target:
                    fits.append(combo)
                    if len(fits) > 1:
                        break
            if len(fits) > 1:
                break
        if len(fits) == 1:
            ids = [c["case_id"] for c in fits[0]]
            out.append({"credit_id": cr["id"], "case_ids": ids, "method": "batch_subset"})
            done |= set(ids)
            matched_credits.add(cr["id"])
    return out


LETTER_SCHEMA = {"type": "object", "properties": {
    "kind": {"type": "string", "enum": ["settlement_advice", "query", "rejection", "final_approved", "other"]},
    "claim_no": {"type": ["string", "null"]}, "preauth_no": {"type": ["string", "null"]},
    "claimed": {"type": ["number", "null"]}, "settled": {"type": ["number", "null"]}, "tds": {"type": ["number", "null"]},
    "net": {"type": ["number", "null"]}, "utr": {"type": ["string", "null"]},
    "deductions": {"type": "array", "items": {"type": "object", "properties": {
        "amount": {"type": "number"}, "reason_text": {"type": "string"}}, "required": ["amount", "reason_text"]}}},
    "required": ["kind", "deductions"]}


def needs_model(L: dict) -> bool:
    """The rules reader didn't get a usable letter: unknown kind, a settlement without amounts, or lines that don't add up."""
    return L["kind"] == "other" or (L["kind"] == "settlement_advice" and (L["settled"] is None or L["claimed"] is None or L["sum_ok"] is False))


def read_letter(text: str, *, hospital_id=None, case_id=None) -> dict:
    """Rules first; the model only when the rules can't read it (scans, unusual layouts). A model answer is accepted
    only if its own numbers are consistent (deductions sum to claimed - settled within Rs 1); otherwise the rules
    answer stands and the letter goes to review."""
    L = parse_letter(text)
    L["reader"] = "rules"
    if not needs_model(L):
        return L
    try:
        r = gw.call("read_settlement_letter", text, schema=LETTER_SCHEMA, hospital_id=hospital_id, case_id=case_id, run_mode="replay")
    except gw.GatewayError:
        return L
    d = r.data or {}
    M = {"kind": d.get("kind") or "other", "claim_no": d.get("claim_no"), "preauth_no": d.get("preauth_no"),
         "policy_no": L.get("policy_no"), "utr": d.get("utr"), "date": L.get("date"), "text": L.get("text"),
         **{k: (Decimal(str(d[k])) if d.get(k) is not None else None) for k in ("claimed", "settled", "tds", "net")},
         "deductions": [{"amount": Decimal(str(x["amount"])), "reason_text": x["reason_text"]} for x in d.get("deductions") or []],
         "reader": "model"}
    if M["kind"] == "settlement_advice" and M["claimed"] is not None and M["settled"] is not None:
        M["sum_ok"] = abs(sum((x["amount"] for x in M["deductions"]), Decimal(0)) - (M["claimed"] - M["settled"])) <= 1
        if not M["sum_ok"]:
            L["model_disagreed"] = True
            return L
    else:
        M["sum_ok"] = None
    if M["kind"] == "query" and not M["text"]:
        M["text"] = text[:1000]
    return M
