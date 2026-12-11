"""Checks every AI step of the pipeline end to end, through the same functions the website uses.

    cd ~/claims-os/engine && ../.venv/bin/python scripts/check_pipeline.py          # models from engine/.env
    cd ~/claims-os/engine && ../.venv/bin/python scripts/check_pipeline.py --lite   # every tier on gemini-3.5-flash-lite
    add --fresh to make every input new, so no answer can come from the gateway's cache

Small, made-up inputs, so it costs very little. What it touches:
  - reads a made-up discharge summary picture (nothing stored),
  - runs the clinical-defence check on the newest demo claim that has papers (as the button does; a new check result),
  - drafts a reply to a made-up payer query on that claim, then deletes the draft again,
  - maps one deduction reason and reads one settlement letter (nothing stored).
Every AI call is logged by the gateway as usual, so they also show on the Model gateway screen.
"""
from __future__ import annotations

import io
import os
import sys
import time
import traceback
from pathlib import Path

if "--lite" in sys.argv:
    for k in ("MODEL_SMALL", "MODEL_MID", "MODEL_LARGE"):
        os.environ[k] = "gemini-3.5-flash-lite"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import gateway as gw, intake, reader  # noqa: E402
from app.auth import User  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.db import tx  # noqa: E402

RESULTS: list[tuple[str, str, str, str]] = []   # (engine, job, verdict, detail)
# --fresh: a unique tag in every input, so no answer can come from the gateway's cache of earlier answers
TAG = f" (check {int(time.time())})" if "--fresh" in sys.argv else ""


def check(engine: str, job: str):
    def wrap(fn):
        t = time.time()
        try:
            ok, detail = fn()
            verdict = "ok" if ok else "FAIL"
        except Exception as e:  # report and carry on with the next step
            verdict, detail = "FAIL", f"{type(e).__name__}: {getattr(e, 'detail', None) or e}"[:300]
            if "-v" in sys.argv:
                traceback.print_exc()
        RESULTS.append((engine, job, verdict, detail))
        print(f"{verdict:<5} {engine:<24} {job:<44} {time.time() - t:5.1f}s  {detail}")
        return fn
    return wrap


def calls_since(t0: float, purposes: tuple[str, ...]) -> str:
    with tx() as c:
        rows = c.execute("""select purpose, status, model from model_calls where created_at >= to_timestamp(%s) and purpose = any(%s)
                            order by created_at""", (t0, list(purposes))).fetchall()
    return ", ".join(f"{r['purpose']}={r['status']}" for r in rows) or "no AI call logged"


def picture() -> bytes:
    from PIL import Image, ImageDraw, ImageFont
    im = Image.new("RGB", (900, 430), "white")
    d = ImageDraw.Draw(im)
    try:
        f = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 22)
    except OSError:
        f = ImageFont.load_default()
    lines = ["DISCHARGE SUMMARY" + TAG, "Patient Name: Kavita Joshi", "Age: 47 years   Sex: Female", "UHID: UH559201",
             "Date of Admission: 02/12/2026", "Date of Discharge: 05/12/2026", "Final Diagnosis: Acute cholecystitis",
             "ICD-10: K81.0", "Treating Doctor: Dr. S. Rao"]
    for i, ln in enumerate(lines):
        d.text((40, 25 + i * 42), ln, fill="black", font=f)
    out = io.BytesIO()
    im.save(out, "PNG")
    return out.getvalue()


def main() -> int:
    s = get_settings()
    name = (s.model_provider or "fake").lower()
    print(f"Provider: {name}   models: small={gw.model_for('small')}  mid={gw.model_for('mid')}  large={gw.model_for('large')}"
          f"  embed={gw.model_for('embed')}\n")
    if name == "fake":
        print("MODEL_PROVIDER is fake: no AI is in use. Set it in engine/.env and run again.")
        return 1

    with tx() as c:
        who = c.execute("""select p.user_id, p.hospital_id, p.role::text role, p.full_name from profiles p
                           where p.role in ('desk','admin') order by p.role='desk' desc, p.created_at limit 1""").fetchone()
        if not who:
            print("No desk or admin user found in the database.")
            return 1
        user = User(id=str(who["user_id"]), hospital_id=str(who["hospital_id"]), role=who["role"], full_name=who["full_name"])
        case = c.execute("""select cs.id, cs.case_number from cases cs where cs.hospital_id=%s and cs.import_id is null
                            and exists (select 1 from document_pages p join documents d on d.id=p.document_id
                                        where d.case_id=cs.id and length(p.text) > 50)
                            order by cs.created_at desc limit 1""", (user.hospital_id,)).fetchone()
    if TAG:
        print("Fresh run: every input is new, so every answer comes from the model, not the cache.\n")
    print(f"Acting as {user.full_name} ({user.role}); demo claim for steps 2 and 3: "
          f"{case['case_number'] if case else 'none with readable papers'}\n")

    # 1. Ingestion: a picture with no text layer, read by the AI only (OCR switched off for this check)
    @check("1 Ingestion", "read a scanned page (extract_fields)")
    def _():
        data = picture()
        res = intake.read_document(data, "image/png", ocr=False)
        fields, status, dtype = reader.read_fields(res, data, "image/png", hospital_id=user.hospital_id)
        got = {f.name: f.value for f in fields}
        ok = status.startswith("ok") and "kavita" in (got.get("patient_name") or "").lower()
        return ok, f"{status}; type={dtype}; patient={got.get('patient_name')!r}; diagnosis={got.get('diagnosis')!r}; {len(got)} values"

    # 2. Scrubber: the clinical-defence check on a real demo claim
    @check("3 Scrubber", "clinical-defence check (clinical_defence)")
    def _():
        if not case:
            return False, "no demo claim with readable papers: drop a demo pack first"
        from app import clinical_defence
        row = clinical_defence.run(str(case["id"]), user)
        answers = row.get("answers") or []
        return row["status"] != "error", f"status={row['status']}; {len(answers)} answers; model={row.get('model')}"

    # 3. Query: split, find precedent, draft, check, on a made-up query; the draft is deleted afterwards
    @check("6 Query + 7 Knowledge", "split, draft, check a reply (+ embedding)")
    def _():
        if not case:
            return False, "no demo claim with readable papers: drop a demo pack first"
        from app import query_engine
        ref, t0 = f"AI-CHECK-{int(time.time())}", time.time()
        try:
            out = query_engine.draft(case_id=str(case["id"]), query_ref=ref,
                                     query_text="Please share the ultrasound report and explain why surgery was needed." + TAG, user=user)
            body = (out.get("body") or "") if isinstance(out, dict) else ""
            return bool(body), f"{calls_since(t0, ('split_query', 'index_reply', 'draft_reply', 'check_draft'))}; draft {len(body)} chars"
        finally:
            with tx() as c:
                c.execute("delete from query_replies where case_id=%s and query_ref=%s", (case["id"], ref))
                c.execute("delete from query_asks where case_id=%s and query_ref=%s", (case["id"], ref))

    # 3b. The two Query/Knowledge jobs that the draft only uses when it has cited sentences or past replies
    @check("6 Query", "check a draft against its source (check_draft)")
    def _():
        from app import query_engine
        items = [{"i": 1, "sentence": "The ultrasound showed gallstones." + TAG, "source": "USG ABDOMEN: Multiple calculi in the gallbladder."},
                 {"i": 2, "sentence": "The patient had a fracture.", "source": "USG ABDOMEN: Multiple calculi in the gallbladder."}]
        r = gw.call("check_draft", __import__("json").dumps(items), schema=query_engine.CHECK_SCHEMA, hospital_id=user.hospital_id)
        got = {x["i"]: x["supported"] for x in (r.data or {}).get("results") or []}
        return got.get(1) is True and got.get(2) is False, f"supported={got} (expected 1 true, 2 false)"

    @check("7 Knowledge", "index a sent reply (index_reply embedding)")
    def _():
        r = gw.call("index_reply", "The ultrasound report is enclosed; it shows gallstones." + TAG, hospital_id=user.hospital_id)
        return bool(r.embedding), f"vector of {len(r.embedding or [])}"

    # 4. Tracking: a deduction reason no rule recognises, mapped by the AI
    @check("5 Tracking", "map a deduction reason (map_deduction_reason)")
    def _():
        from app import tracking
        code, how = tracking.reason_code("Bedside assistance for night attendant disallowed by the medical officer" + TAG)
        return how == "model", f"code={code}; by {how}"

    # 5. Tracking: a settlement letter the rules can't read, read by the AI
    @check("5 Tracking", "read a settlement letter (read_settlement_letter)")
    def _():
        from app import tracking
        L = tracking.read_letter("Dear Sir/Madam, your claim CLM88213 for Kavita Joshi has been processed. Claimed Rs 54,000. "
                                 "We have approved Rs 49,500 after review. Rs 4,500 disallowed towards attendant charges. "
                                 "Payment sent by NEFT, UTR SBIN226112345." + TAG, hospital_id=user.hospital_id)
        why = ""
        if L.get("reader") != "model":   # the reader falls back to the rules quietly; ask the model directly to show why
            try:
                gw.call("read_settlement_letter", "Claim CLM1. Claimed Rs 100. Approved Rs 90.", schema=tracking.LETTER_SCHEMA)
                why = "; the model answered when asked directly, but its numbers didn't add up"
            except gw.GatewayError as e:
                why = f"; model error: {e.code}: {str(e)[:150]}"
        return L.get("reader") == "model", f"read by {L.get('reader')}; claimed={L.get('claimed')} settled={L.get('settled')} utr={L.get('utr')}{why}"

    print()
    bad = [r for r in RESULTS if r[2] != "ok"]
    print("Not wired to any step yet (listed in the gateway, unused): sort_pages (pages are sorted by keyword rules), "
          "classify_payer_message (payer mail is matched by sender and rules).")
    if bad:
        print(f"\n{len(bad)} of {len(RESULTS)} AI steps failed. Run again with -v for the full error. A ReadTimeout on the free tier "
              "usually means a slow model: try --lite.")
        return 1
    print(f"\nAll {len(RESULTS)} AI steps work end to end.")
    return 0


if __name__ == "__main__":
    code = main()
    try:
        from app.db import pool
        pool().close()
    except Exception:
        pass
    sys.exit(code)
