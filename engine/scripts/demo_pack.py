"""Demo packs: made-up claim papers for showing "Drop a claim". Text PDFs, as hospital software prints them.

    python scripts/demo_pack.py ~/axtest/demo 5        # 5 packs, each a new made-up patient

Each pack is a folder of three PDFs (discharge summary, itemised bill, policy e-card) for a new patient, so a pack
never collides with an earlier demo. Every pack carries things the engine should catch: non-medical items on the bill,
a room above what the policy allows, and a bill whose lines don't add up to its printed total. Pack 3 also holds a lab
report for a different patient, to show the red conflict. All names, numbers and policies are invented.
"""
from __future__ import annotations

import random
import sys
from datetime import date, timedelta
from pathlib import Path

from fpdf import FPDF

FIRST = {"Male": ["Ravi", "Suresh", "Arjun", "Imran", "Deepak", "Farhan"], "Female": ["Anita", "Meena", "Kavita", "Lakshmi", "Pooja", "Sunita"]}
LAST = ["Kumar", "Sharma", "Iyer", "Patel", "Reddy", "Khan", "Nair", "Das", "Gupta", "Menon", "Joshi", "Singh"]
CASES = [  # diagnosis, ICD-10, procedure, surgeon fee, OT, days
    ("Symptomatic cholelithiasis", "K80.2", "Laparoscopic cholecystectomy", 32000, 22000, 3),
    ("Acute appendicitis", "K35.8", "Laparoscopic appendicectomy", 28000, 18000, 2),
    ("Right inguinal hernia", "K40.9", "Laparoscopic hernioplasty with mesh", 30000, 20000, 2),
    ("Senile cataract, left eye", "H25.9", "Phacoemulsification with IOL", 18000, 9000, 1),
    ("Benign prostatic hyperplasia", "N40", "TURP", 35000, 24000, 4),
]
PAYERS = [("Insurer C Health Insurance", "TPA Two", "IC"), ("Insurer A General Insurance", None, "IA"), ("Insurer B Health", None, "IB")]


def _pdf(lines: list[str]) -> bytes:
    p = FPDF()
    p.add_page()
    p.set_font("Helvetica", "B", 14)
    p.cell(0, 10, lines[0], new_x="LMARGIN", new_y="NEXT")
    p.set_font("Helvetica", size=11)
    for ln in lines[1:]:
        p.cell(0, 7, ln, new_x="LMARGIN", new_y="NEXT")
    return bytes(p.output())


def pack(n: int, rng: random.Random, out: Path, wrong_patient: bool = False) -> Path:
    sex, age = rng.choice(["Male", "Female"]), rng.randint(28, 72)
    name = f"{rng.choice(FIRST[sex])} {rng.choice(LAST)}"
    dx, icd, proc, surgeon, ot, days = rng.choice(CASES)
    insurer, tpa, code = rng.choice(PAYERS)
    policy = f"{code}-2026-{rng.randint(100000, 999999)}"
    adm = date.today() - timedelta(days=days)
    dis = date.today()
    uhid = f"UH{rng.randint(100000, 999999)}"
    doctor = rng.choice(["Dr. A. Mehta", "Dr. S. Rao", "Dr. P. Kulkarni"])
    d = out / f"pack{n}_{name.replace(' ', '_')}"
    d.mkdir(parents=True, exist_ok=True)
    f = lambda x: x.strftime("%d/%m/%Y")

    (d / "discharge_summary.pdf").write_bytes(_pdf([
        "DISCHARGE SUMMARY", f"Patient Name: {name}", f"Age: {age} years   Sex: {sex}", f"UHID: {uhid}",
        f"Date of Admission: {f(adm)}", f"Date of Discharge: {f(dis)}", f"Final Diagnosis: {dx}", f"ICD-10: {icd}",
        f"Procedure: {proc}", "Course in hospital: Procedure done under anaesthesia. Uneventful recovery.",
        "Condition at discharge: stable", f"Treating Doctor: {doctor}"]))

    room_rate = 6500                         # single room; the policy caps room rent at 1% of sum insured
    items = [("Room charges (single room)", days, room_rate), ("Nursing charges", days, 800), ("OT charges", 1, ot),
             ("Surgeon fees", 1, surgeon), ("Anaesthetist fees", 1, surgeon // 4), ("Pharmacy", 1, rng.randint(6, 14) * 1000),
             ("Laboratory investigations", 1, rng.randint(3, 7) * 1000), ("Consumables", 1, rng.randint(3, 8) * 1000),
             ("Admission kit", 1, 450), ("Toiletries", 1, 300), ("Diet charges for attendant", days, 250)]
    total = sum(q * r for _, q, r in items)
    printed = total + 1500                   # one line missing from the itemised list
    (d / "itemised_bill.pdf").write_bytes(_pdf(
        ["FINAL BILL (ITEMISED)", f"Bill No: B/{date.today():%y}/{rng.randint(1000, 9999)}", f"Patient Name: {name}", f"UHID: {uhid}", ""] +
        [f"{desc}  {q} x {r}  {q * r}" if q > 1 else f"{desc}  {r}" for desc, q, r in items] +
        ["", f"Grand Total: Rs {printed:,}"]))

    si = rng.choice([300000, 500000])
    (d / "policy_ecard.pdf").write_bytes(_pdf([
        "HEALTH E-CARD", f"{insurer}" + (f" | {tpa}" if tpa else ""), f"Member Name: {name}", f"Policy No: {policy}",
        f"Member ID: M{rng.randint(10000, 99999)}", f"Sum Insured: Rs {si:,}", "Room rent: 1% of sum insured per day",
        f"Valid till: {f(date.today() + timedelta(days=200))}"]))

    if wrong_patient:
        other = f"{rng.choice(FIRST['Female'] + FIRST['Male'])} {rng.choice(LAST)}"
        (d / "lab_report_other_patient.pdf").write_bytes(_pdf([
            "LABORATORY REPORT", f"Patient Name: {other}", "UHID: UH000417", "Haemoglobin: 13.2 g/dL", "Impression: within normal limits"]))
    return d


if __name__ == "__main__":
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "demo_packs").expanduser()
    n = int(sys.argv[2]) if len(sys.argv) > 2 else 5
    rng = random.Random()
    for i in range(1, n + 1):
        print(pack(i, rng, out, wrong_patient=(i == 3)))
