"""A synthetic historical bundle, shaped like what a hospital hands over for Replay (29 Nov architecture, section 4):
one folder of PDFs per claim as filed, a TPA MIS register export with its own column names, and the bank statement
for the period. Deterministic for a seed. No real patient data.

The payer behaviour is chosen so the scorer has something to measure: some deductions the Scrubber can see in the
packet (non-payables billed, room above eligibility, a missing report, a long stay), some it can't (co-pay, agreed
discount, an unexplained cut). The bank statement has a batch credit, two identical amounts in one window, credits
without a UTR and an unrelated credit. Two claims have a register that disagrees with the settlement letter; three
discharge summaries can only be linked by patient name and date; one file is an exact duplicate.

`make(n, seed)` returns (zip_bytes, answer_key)."""
from __future__ import annotations

import csv
import hashlib
import io
import random
import zipfile
from datetime import date, datetime, timedelta, timezone

from fpdf import FPDF

PAYERS = [("Insurer A", "TPA One", "IA", 5.0), ("Insurer B", "", "IB", 0.0), ("Insurer C", "TPA Two", "IC", 0.0)]
PROCS = {
    "lapchole": dict(name="Laparoscopic cholecystectomy", dx="Cholelithiasis", icd="K80.2", los=2, surgical=True,
                     inv=["ULTRASOUND ABDOMEN", "Findings: Gall bladder distended, multiple calculi seen.", "Impression: Cholelithiasis."]),
    "appendix": dict(name="Appendicectomy", dx="Acute appendicitis", icd="K35.8", los=2, surgical=True,
                     inv=["ULTRASOUND ABDOMEN", "Findings: inflamed appendix, non-compressible, 9 mm.",
                          "Impression: Acute appendicitis.", "CBC: WBC 14,200 /cumm (TLC raised)"]),
}
FIRST = ["Ravi", "Anita", "Suresh", "Meena", "Arjun", "Kavita", "Rohit", "Pooja", "Vikram", "Sunita", "Manoj", "Divya",
         "Rajesh", "Neha", "Amit", "Lata", "Sanjay", "Ritu", "Deepak", "Asha"]
LAST = ["Kumar", "Sharma", "Verma", "Gupta", "Singh", "Iyer", "Nair", "Reddy", "Das", "Mehta", "Joshi", "Patel"]
# Verhoeff-valid Aadhaar-shaped numbers (synthetic) so the masking is exercised
AADHAAR = ["4991 8802 3710", "2345 6789 0124", "3141 5926 5358"]


def _pdf(lines: list[str]) -> bytes:
    p = FPDF()
    p.set_creation_date(datetime(2026, 1, 1, tzinfo=timezone.utc))
    p.add_page()
    p.set_font("Helvetica", size=11)
    for ln in lines:
        p.multi_cell(0, 7, ln.encode("latin-1", "replace").decode("latin-1"), new_x="LMARGIN", new_y="NEXT")
    return bytes(p.output())


def d(x: date) -> str:
    return x.strftime("%d/%m/%Y")


def rs(x: float) -> str:
    return f"Rs {x:,.0f}"


def make(n: int = 50, seed: int = 7, tag: str = ""):
    rnd = random.Random(seed)
    z = io.BytesIO()
    zf = zipfile.ZipFile(z, "w", zipfile.ZIP_DEFLATED)
    key = {"claims": {}, "bank": {}, "links": {}, "conflicts": [], "duplicates": []}
    reg_rows, credits = [], []
    start = date(2026, 5, 4)
    settled_dates: dict[int, date] = {}
    utr_off = int(hashlib.sha256(tag.encode()).hexdigest(), 16) % 3_000_000 if tag else 0
    sfx = f"-{utr_off}" if tag else ""
    for i in range(n):
        payer, tpa, code, disc = PAYERS[i % 3]
        proc_id = "lapchole" if i % 2 == 0 else "appendix"
        P = PROCS[proc_id]
        name = f"{FIRST[i % len(FIRST)]} {LAST[(i * 7) % len(LAST)]}"
        uhid, ip = f"UH{300100 + i}", f"IP/26/{10400 + i}"
        claim_no, pa_no, pol = f"CL-{code}-{26100 + i}", f"PA-{code}-{55200 + i}", f"{code}-POL-{880000 + i * 17}"
        doa = start + timedelta(days=int(i * 3.5))
        long_stay = rnd.random() < 0.12
        los = P["los"] + (3 if long_stay else rnd.choice([0, 0, 1]))
        dod = doa + timedelta(days=los)
        si = rnd.choice([300000, 500000])
        room_limit = si * 0.01
        single = rnd.random() < 0.28
        room_rate = 6500 if single else 2500
        nonpay = rnd.random() < 0.4
        reg_fee = payer == "Insurer C" and rnd.random() < 0.85          # Insurer C never pays registration (not in IRDAI list wording we check)
        ecg_cut = payer == "Insurer A" and proc_id == "lapchole" and rnd.random() < 0.9   # Insurer A wants a pre-op ECG for lap chole
        no_report = rnd.random() < 0.14
        copay = rnd.random() < 0.2
        unexplained = rnd.random() < 0.06
        queried = rnd.random() < 0.25
        name_only = i in (5, 17, 29)
        if i == 19:                              # claims 19 and 22 (both Insurer B) end up paid the same amount
            twin = (los, dod, si, room_limit, single, room_rate, nonpay, no_report, copay, unexplained, long_stay)
        if i == 22:
            los, _, si, room_limit, single, room_rate, nonpay, no_report, copay, unexplained, long_stay = twin
            dod = doa + timedelta(days=los)
        folder = f"claims/{claim_no}" if i % 5 else f"claims/{name.replace(' ', '_')}_{doa:%b}"
        base = [("room", "Single room" if single else "General ward", los, room_rate),
                ("consult", "Consultant visits", los, 1200), ("ot", "OT charges", 1, 22000),
                ("surgeon", "Surgeon fees", 1, 30000), ("anaesthesia", "Anaesthetist fees", 1, 9000),
                ("investigations", "Ultrasound and labs", 1, 4200), ("pharmacy", "Medicines", 1, 7800),
                ("consumables", "Surgical consumables", 1, 5400)]
        if nonpay:
            base.append(("nonpayable", "Admission kit and toiletries", 1, 1300))
        if reg_fee:
            base.append(("misc", "Registration charges", 1, 500))
        lines = [(c, de, q, r, q * r) for c, de, q, r in base]
        billed = sum(x[4] for x in lines)
        # --- what the payer cut (the ground truth) ---
        cuts = []
        if nonpay:
            cuts.append((1300, "Non-payable items: admission kit and toiletries (IRDAI list)", "NON_PAYABLE", "preventable"))
        if single:
            excess = los * (room_rate - room_limit)
            cuts.append((round(excess), f"Room rent above eligibility of {rs(room_limit)} per day", "ROOM_RENT_EXCESS", "preventable"))
            assoc = los * 1200 + 22000 + 30000 + 9000
            cuts.append((round(assoc * (1 - room_limit / room_rate)), "Proportionate deduction on associated charges", "PROPORTIONATE", "preventable"))
        if reg_fee:
            cuts.append((500, "Registration charges not payable", "NON_PAYABLE", "preventable"))
        if ecg_cut:
            cuts.append((1500, "Pre-operative ECG report not submitted; anaesthesia fitness not established", "DOCUMENT_MISSING", "preventable"))
        if no_report:
            cuts.append((4200, "Investigation report not submitted; diagnostics not payable", "DOCUMENT_MISSING", "preventable"))
        if long_stay:
            cuts.append((2 * (room_rate + 1200), "Excess length of stay not justified", "EXCESS_LOS", "preventable"))
        if disc:
            cuts.append((round((billed - (7800 + 5400)) * disc / 100), f"Agreed discount {disc:g}% as per MoU", "AGREED_DISCOUNT", "tariff"))
        if copay:
            cuts.append((round(billed * 0.10), "Co-payment 10% as per policy", "COPAY", "policy"))
        if unexplained:
            cuts.append((2500, "Deduction as per norms", "OTHER", "unknown"))
        settled = billed - sum(c[0] for c in cuts)
        tds = round(settled * 0.10)
        net = settled - tds
        settle_on = dod + timedelta(days=rnd.randint(12, 40))
        if i == 10:                              # paid in one batch with claim 7: the payer settles them together
            settle_on = max(settled_dates[7] + timedelta(days=3), dod + timedelta(days=1))
        settled_dates[i] = settle_on
        utr = f"{'SBIN' if i % 2 else 'HDFC'}N{6362013 + i * 37 + utr_off:07d}{i:02d}"
        files = {}
        files["preauth_form.pdf"] = (["REQUEST FOR CASHLESS HOSPITALISATION (PRE-AUTHORISATION)", f"Date: {d(doa)}",
                                      f"Patient Name: {name}", f"UHID: {uhid}", f"IP No: {ip}", f"Policy No: {pol}",
                                      f"Insurer: {payer}" + (f"   TPA: {tpa}" if tpa else ""), f"Date of Admission: {d(doa)}",
                                      f"Provisional Diagnosis: {P['dx']}", f"ICD-10: {P['icd']}", f"Proposed procedure: {P['name']}",
                                      f"Estimated cost: {rs(billed * 0.9)}", "Treating Doctor: Dr. A. Mehta"], doa)
        files["ecard.pdf"] = (["HEALTH INSURANCE E-CARD", f"Date: {d(doa - timedelta(days=400))}", f"Member Name: {name}",
                               f"Policy No: {pol}", f"Member ID: M{900100 + i}", f"Sum Insured: {rs(si)}",
                               "Room rent eligibility: 1% of sum insured per day", "Co-pay: 10%" if copay else "Co-pay: nil"],
                              doa - timedelta(days=400))
        files["id_proof.pdf"] = (["GOVERNMENT OF INDIA", "Unique Identification Authority of India", "Aadhaar",
                                  f"Name: {name}", AADHAAR[i % 3]], doa - timedelta(days=400))
        files["admission_note.pdf"] = (["ADMISSION NOTE", f"Date: {d(doa)}", f"Patient Name: {name}", f"UHID: {uhid}",
                                        f"Date of Admission: {d(doa)}", "Chief complaints: abdominal pain",
                                        f"Provisional Diagnosis: {P['dx']}", f"ICD-10: {P['icd']}", f"Plan: {P['name']}",
                                        "Treating Doctor: Dr. A. Mehta"], doa)
        if not no_report:
            files["investigation.pdf"] = (["DEPARTMENT OF RADIOLOGY AND LABORATORY", f"Date: {d(doa)}", f"Patient Name: {name}",
                                           f"UHID: {uhid}", *P["inv"]], doa)
        files["ot_notes.pdf"] = (["OPERATION NOTES", f"Date: {d(doa + timedelta(days=1))}", f"Patient Name: {name}",
                                  f"UHID: {uhid}", f"Procedure: {P['name']}", "Surgeon: Dr. A. Mehta"], doa + timedelta(days=1))
        ds = ["DISCHARGE SUMMARY", f"Date: {d(dod)}", f"Patient Name: {name}"]
        if not name_only:
            ds += [f"UHID: {uhid}", f"IP No: {ip}"]
        ds += [f"Date of Admission: {d(doa)}", f"Date of Discharge: {d(dod)}", f"Final Diagnosis: {P['dx']}",
               f"ICD-10: {P['icd']}", f"Course in hospital: underwent {P['name'].lower()}; recovery uneventful.",
               "Condition at discharge: stable", "Treating Doctor: Dr. A. Mehta"]
        files["discharge_summary.pdf"] = (ds, dod)
        files["final_bill.pdf"] = (["FINAL BILL", f"Bill No: B/26/{7100 + i}", f"Date: {d(dod)}", f"Patient Name: {name}",
                                    f"UHID: {uhid}", f"IP No: {ip}", f"Date of Admission: {d(doa)}", f"Date of Discharge: {d(dod)}",
                                    "Category | Description | Qty | Rate | Amount",
                                    *[f"{c} | {de} | {q} | {r} | {a}" for c, de, q, r, a in lines], f"Grand Total: {rs(billed)}"], dod)
        if queried:
            qd = dod + timedelta(days=3)
            files["query_letter.pdf"] = (["QUERY LETTER", f"Date: {d(qd)}", f"From: {tpa or payer}", f"Claim No: {claim_no}",
                                          f"Patient Name: {name}", "Please submit the investigation reports and the indoor case papers "
                                          "to process this claim."], qd)
        sl = ["SETTLEMENT ADVICE", f"Date: {d(settle_on)}", f"From: {tpa or payer}", f"Claim No: {claim_no}",
              f"Pre-auth No: {pa_no}", f"Patient Name: {name}", f"Policy No: {pol}", f"Amount claimed: {rs(billed)}",
              "Deductions:"] + [f"{rs(a)} - {t}" for a, t, _, _ in cuts] + [
              f"Amount settled: {rs(settled)}", f"TDS deducted: {rs(tds)}", f"Net amount paid: {rs(net)}", f"UTR: {utr}"]
        files["settlement_letter.pdf"] = (sl, settle_on)
        blobs = {}
        for fn, (txt, when) in files.items():
            info = zipfile.ZipInfo(f"{folder}/{fn}", date_time=(when.year, when.month, when.day, 12, 0, 0))
            blobs[fn] = _pdf(txt + [f"Printed by HIS ref {seed}{tag}-{i}"])
            zf.writestr(info, blobs[fn])
            key["links"][f"{folder}/{fn}"] = claim_no
        if i == 3:                              # one exact duplicate somewhere else in the bundle
            dup = f"misc/copy_of_{claim_no}_bill.pdf"
            zf.writestr(dup, blobs["final_bill.pdf"])
            key["duplicates"].append(dup)
        reg_settled = settled + (500 if i in (8, 21) else 0)
        if i in (8, 21):
            key["conflicts"].append(claim_no)
        reg_rows.append({"Claim Ref": claim_no, "Pre-Auth No": pa_no, "IP Number": ip, "Patient": name, "Policy Number": pol,
                         "Insurer": payer, "TPA": tpa, "Date of Admission": d(doa), "Date of Discharge": d(dod),
                         "Claimed Amt": billed, "Approved Amt": settled, "Settled Amt": reg_settled,
                         "Deduction Amt": billed - settled, "TDS": tds, "UTR No": utr if i % 4 else "",
                         "Settlement Date": d(settle_on), "Status": "Settled", "Remarks": "query raised" if queried else ""})
        key["claims"][claim_no] = {"deductions": [{"amount": a, "code": c, "cause": cause} for a, _, c, cause in cuts],
                                   "billed": billed, "settled": settled, "tds": tds, "net": net, "utr": utr, "queried": queried,
                                   "doa": doa.isoformat(), "dod": dod.isoformat(), "payer": payer, "name_only": name_only}
        credits.append({"claim": claim_no, "payer": payer, "net": net, "utr": utr, "on": settle_on + timedelta(days=rnd.randint(1, 6)), "i": i})

    # --- bank statement: mostly one credit per claim with the UTR in the narration ---
    bank, by_payer = [], {}
    key_dates = {c["claim"]: settled_dates[c["i"]] for c in credits}
    for c in credits:
        by_payer.setdefault(c["payer"], []).append(c)
    special = set()
    b = by_payer["Insurer B"]
    batch = [b[2], b[3]]                       # one credit paying two claims, no UTR
    special |= {x["claim"] for x in batch}
    same = [b[6], b[7]]                         # two identical credits in one window, no UTR: must not be auto-matched
    assert same[0]["net"] == same[1]["net"]
    special |= {x["claim"] for x in same}
    no_utr = [by_payer["Insurer C"][4]]         # matched by exact amount within 10 days
    special |= {x["claim"] for x in no_utr}
    for c in credits:
        if c["claim"] in special:
            continue
        bank.append((c["on"], f"NEFT CR-{c['utr']}-{c['payer'].upper()}", c["utr"], c["net"]))
        key["bank"][c["utr"]] = [c["claim"]]
    on = max(key_dates[x["claim"]] for x in batch) + timedelta(days=2)
    bank.append((on, f"NEFT CR-BATCH SETTLEMENT-{batch[0]['payer'].upper()}", "BATCH01" + sfx, batch[0]["net"] + batch[1]["net"]))
    key["bank"]["BATCH01" + sfx] = sorted(x["claim"] for x in batch)
    for k, c in enumerate(same):
        ref = f"SAME0{k}{sfx}"
        bank.append((same[0]["on"], f"NEFT CR-CLAIM SETTLEMENT-{c['payer'].upper()}", ref, c["net"]))
        key["bank"][ref] = None                 # ambiguous: a person decides
    for c in no_utr:
        bank.append((c["on"], f"NEFT CR-HEALTH CLAIM-{c['payer'].upper()}", "NOUTR01" + sfx, c["net"]))
        key["bank"]["NOUTR01" + sfx] = [c["claim"]]
    bank.append((date(2026, 9, 30), "INTEREST CREDIT SB ACCOUNT", "INT0930" + sfx, 1843.5))
    key["bank"]["INT0930" + sfx] = None
    bank.sort()
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["Txn Date", "Narration", "Chq/Ref No", "Withdrawal", "Deposit", "Balance"])
    bal = 1_000_000.0
    for on, narr, ref, amt in bank:
        bal += amt
        w.writerow([d(on), narr, ref, "", f"{amt:.2f}", f"{bal:.2f}"])
    zf.writestr("bank/statement_may_nov_2026.csv", out.getvalue())
    out = io.StringIO()
    w = csv.DictWriter(out, fieldnames=list(reg_rows[0]))
    w.writeheader()
    w.writerows(reg_rows)
    zf.writestr("register/tpa_mis_export.csv", out.getvalue())
    zf.close()
    return z.getvalue(), key


if __name__ == "__main__":
    import json
    import sys
    data, key = make()
    open(sys.argv[1] if len(sys.argv) > 1 else "bundle.zip", "wb").write(data)
    print(json.dumps({k: (len(v) if hasattr(v, "__len__") else v) for k, v in key.items()}))
