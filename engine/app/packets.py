"""Packets and FHIR exports (29 Nov architecture, sections 10 and 7).

A packet is what goes to the payer for one stage: an index page, the documents in the payer pack's order, and a
manifest. The manifest lists every file with its sha256; the manifest's own sha256 is stored, so anyone can later
prove the packet that was filed is the one on record (GET /packets/{id}/verify).

A FHIR ClaimBundle (ABDM FHIR IG 6.5.0, NRCeS profiles) is exported per claim version and kept, so the bundle for
any version can be produced again exactly. The check here is structural against the pinned IG: every entry
carries a pinned profile, every reference resolves inside the bundle, and the Claim has its required elements.
Full HL7 validation (the validator jar with the IG package) runs in CI where the IG package is available.
"""
from __future__ import annotations

import hashlib
import io
import json
import zipfile

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from psycopg.types.json import Jsonb

from . import scrubber, storage
from .auth import User, current_user
from .db import tx

router = APIRouter(tags=["packets"])
IG_VERSION = "ABDM FHIR IG 6.5.0"
PROFILE = "https://nrces.in/ndhm/fhir/r4/StructureDefinition/"
NOT_SENT = {"payer_letter", "bank_advice"}            # the payer's own letters never go back in a packet
STAGE_PACK = {"preauth": ["preauth"], "discharge": ["preauth", "discharge"], "claim": ["claim", "claim_if_surgical", "claim_if_implants"]}


def canonical(o) -> str:
    return json.dumps(o, sort_keys=True, separators=(",", ":"), default=str)


def order_documents(docs: list[dict], payer_kind: str, stage: str) -> list[dict]:
    """The pack's order for this stage first (as a payer reviewer reads them), then anything else, oldest first."""
    pack = scrubber.pack(payer_kind)["required_documents"]
    want: list[str] = []
    for key in STAGE_PACK.get(stage, ["claim"]):
        for d in pack.get(key, []):
            if d["type"] not in want:
                want.append(d["type"])
    rank = {t: i for i, t in enumerate(want)}
    keep = [d for d in docs if d["doc_type"] not in NOT_SENT]
    return sorted(keep, key=lambda d: (rank.get(d["doc_type"], len(rank)), d["created_at"]))


def _index_pdf(case: dict, items: list[dict], manifest_sha: str) -> bytes:
    from fpdf import FPDF
    p = FPDF()
    p.add_page()
    w = lambda s, size=10, style="": (p.set_font("Helvetica", style, size),
                                      p.multi_cell(0, 6, str(s).encode("latin-1", "replace").decode("latin-1"), new_x="LMARGIN", new_y="NEXT"))
    w("Claim packet: index", 15, "B")
    w(f"{case['hospital']} - case {case['case_number']} - {case['payer'] or 'payer'}")
    w(f"Patient: {case['patient']}   Admitted: {case['admitted_at']:%d %b %Y}" +
      (f"   Discharged: {case['discharged_at']:%d %b %Y}" if case["discharged_at"] else ""))
    p.ln(3)
    for it in items:
        w(f"{it['order']:>2}. {it['label']}  ({it['pages']} page{'s' if it['pages'] != 1 else ''})  {it['filename']}")
    p.ln(3)
    w(f"Manifest sha256: {manifest_sha}", 8)
    return bytes(p.output())


def build(c, case_id: str, hospital_id: str, stage: str, actor_id: str | None = None) -> dict:
    case = c.execute("""select cs.case_number, cs.admitted_at, cs.discharged_at, pt.full_name as patient, py.name as payer,
                        coalesce(py.kind::text, 'insurer') as payer_kind, h.name as hospital
                        from cases cs join patients pt on pt.id=cs.patient_id left join payers py on py.id=cs.payer_id
                        join hospitals h on h.id=cs.hospital_id where cs.id=%s and cs.hospital_id=%s""", (case_id, hospital_id)).fetchone()
    if not case:
        raise HTTPException(404, "Case not found")
    docs = c.execute("""select id, doc_type, filename, sha256, storage_path, mime, pages, created_at from documents
                        where case_id=%s and hospital_id=%s""", (case_id, hospital_id)).fetchall()
    ordered = order_documents(docs, case["payer_kind"], stage)
    if not ordered:
        raise HTTPException(409, "No documents to put in a packet")
    labels = {d["type"]: d["label"] for k in scrubber.pack(case["payer_kind"])["required_documents"].values() for d in k}
    ver = c.execute("select max(version) v from claim_versions where case_id=%s", (case_id,)).fetchone()["v"]
    manifest = []
    for i, d in enumerate(ordered, start=2):          # 1 is the index
        ext = ".pdf" if d["mime"] == "application/pdf" else "." + (d["mime"] or "bin").split("/")[-1]
        manifest.append({"order": i, "document_id": str(d["id"]), "doc_type": d["doc_type"], "sha256": d["sha256"],
                         "pages": d["pages"] or 1, "label": labels.get(d["doc_type"], (d["doc_type"] or "document").replace("_", " ").title()),
                         "filename": f"{i:02d}_{d['doc_type'] or 'document'}{ext}", "_path": d["storage_path"]})
    body = {"case_id": case_id, "stage": stage, "claim_version": ver, "files": [{k: v for k, v in m.items() if k != "_path"} for m in manifest]}
    msha = hashlib.sha256(canonical(body).encode()).hexdigest()
    z = io.BytesIO()
    with zipfile.ZipFile(z, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("01_index.pdf", _index_pdf(case, manifest, msha))
        for m in manifest:
            data = storage.get_bytes(m["_path"])
            if hashlib.sha256(data).hexdigest() != m["sha256"]:
                raise HTTPException(500, f"Stored file for {m['filename']} does not match its hash")
            zf.writestr(m["filename"], data)
        zf.writestr("manifest.json", json.dumps({**body, "manifest_sha256": msha}, indent=2, default=str))
    path = f"{hospital_id}/packets/{case_id}/{msha}.zip"
    storage.put(path, z.getvalue(), "application/zip")
    row = c.execute("""insert into packets (hospital_id, case_id, stage, claim_version, manifest, manifest_sha256, storage_path, created_by)
                       values (%s,%s,%s,%s,%s,%s,%s,%s) returning id, manifest_sha256, created_at""",
                    (hospital_id, case_id, stage, ver, Jsonb(body["files"]), msha, path,
                     actor_id if actor_id and c.execute("select 1 from auth.users where id=%s", (actor_id,)).fetchone() else None)).fetchone()
    return {**row, "files": body["files"], "claim_version": ver}


@router.post("/cases/{case_id}/packets")
def make_packet(case_id: str, stage: str = "claim", user: User = Depends(current_user)):
    if stage not in STAGE_PACK:
        raise HTTPException(422, "stage is preauth, discharge or claim")
    with tx() as c:
        return build(c, case_id, user.hospital_id, stage, user.id)


@router.get("/cases/{case_id}/packets")
def list_packets(case_id: str, user: User = Depends(current_user)):
    with tx() as c:
        return c.execute("""select id, stage, claim_version, manifest_sha256, jsonb_array_length(manifest) as files, created_at
                            from packets where case_id=%s and hospital_id=%s order by created_at desc""", (case_id, user.hospital_id)).fetchall()


def _packet(c, packet_id, user):
    p = c.execute("select * from packets where id=%s and hospital_id=%s", (packet_id, user.hospital_id)).fetchone()
    if not p:
        raise HTTPException(404, "Packet not found")
    return p


@router.get("/packets/{packet_id}/download")
def download(packet_id: str, user: User = Depends(current_user)):
    with tx() as c:
        p = _packet(c, packet_id, user)
    return Response(storage.get_bytes(p["storage_path"]), media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="packet-{p["stage"]}-{str(p["id"])[:8]}.zip"'})


@router.get("/packets/{packet_id}/verify")
def verify(packet_id: str, user: User = Depends(current_user)):
    """Recompute every hash from the stored ZIP: the files, the manifest, and the manifest hash on record."""
    with tx() as c:
        p = _packet(c, packet_id, user)
    zf = zipfile.ZipFile(io.BytesIO(storage.get_bytes(p["storage_path"])))
    man = json.loads(zf.read("manifest.json"))
    problems = []
    for f in man["files"]:
        if hashlib.sha256(zf.read(f["filename"])).hexdigest() != f["sha256"]:
            problems.append(f"{f['filename']} changed")
    body = {k: man[k] for k in ("case_id", "stage", "claim_version", "files")}
    got = hashlib.sha256(canonical(body).encode()).hexdigest()
    if got != p["manifest_sha256"] or man.get("manifest_sha256") != p["manifest_sha256"]:
        problems.append("manifest does not match the hash on record")
    return {"ok": not problems, "problems": problems, "manifest_sha256": p["manifest_sha256"]}


# ---------------------------------------------------------------- FHIR per claim version
def check_bundle(b: dict) -> list[str]:
    """Structural check against the pinned IG (profiles, references, required Claim elements)."""
    errs = []
    if b.get("resourceType") != "Bundle" or b.get("type") != "collection":
        errs.append("not a collection Bundle")
    if not str((b.get("meta") or {}).get("profile", [""])[0]).startswith(PROFILE):
        errs.append("Bundle profile is not an NRCeS profile")
    full = {e.get("fullUrl") for e in b.get("entry", [])}
    ids = {f"{(e.get('resource') or {}).get('resourceType')}/{(e.get('resource') or {}).get('id')}" for e in b.get("entry", [])}
    claims = []
    for e in b.get("entry", []):
        r = e.get("resource") or {}
        prof = ((r.get("meta") or {}).get("profile") or [""])[0]
        if not prof.startswith(PROFILE):
            errs.append(f"{r.get('resourceType')} has no NRCeS profile")
        if r.get("resourceType") == "Claim":
            claims.append(r)

        def refs(o):
            if isinstance(o, dict):
                for k, v in o.items():
                    if k == "reference" and isinstance(v, str):
                        yield v
                    else:
                        yield from refs(v)
            elif isinstance(o, list):
                for x in o:
                    yield from refs(x)
        for ref in refs(r):
            if ref not in full and ref not in ids:
                errs.append(f"{r.get('resourceType')} refers to {ref}, which is not in the bundle")
    if len(claims) != 1:
        errs.append("exactly one Claim expected")
    for c_ in claims:
        for k in ("status", "type", "use", "patient", "created", "insurer", "provider", "priority", "insurance", "total"):
            if k not in c_:
                errs.append(f"Claim.{k} missing")
    return errs


def export_fhir(c, case_id: str, hospital_id: str, workflow: str = "claim") -> dict:
    from . import nhcx
    ver = c.execute("select max(version) v from claim_versions where case_id=%s", (case_id,)).fetchone()["v"] or 0
    have = c.execute("select * from fhir_exports where case_id=%s and claim_version=%s", (case_id, ver)).fetchone()
    if have:
        return have
    case, problems = nhcx.build_claim_case(c, case_id, hospital_id, workflow)
    if case is None:
        bundle, errs = {}, problems
    else:
        from aeternix_core.nhcx.fhir_claim import to_claim_bundle
        bundle = json.loads(json.dumps(to_claim_bundle(case, submission_id=f"{case_id}:v{ver}"), default=str))
        errs = check_bundle(bundle)
    sha = hashlib.sha256(canonical(bundle).encode()).hexdigest()
    return c.execute("""insert into fhir_exports (hospital_id, case_id, claim_version, bundle, bundle_sha256, valid, errors, ig_version)
                        values (%s,%s,%s,%s,%s,%s,%s,%s) returning *""",
                     (hospital_id, case_id, ver, Jsonb(bundle), sha, not errs, Jsonb(errs), IG_VERSION)).fetchone()


@router.post("/cases/{case_id}/fhir")
def make_fhir(case_id: str, user: User = Depends(current_user)):
    with tx() as c:
        if not c.execute("select 1 from cases where id=%s and hospital_id=%s", (case_id, user.hospital_id)).fetchone():
            raise HTTPException(404, "Case not found")
        r = export_fhir(c, case_id, user.hospital_id)
    return {k: r[k] for k in ("claim_version", "bundle_sha256", "valid", "errors", "ig_version")}


@router.get("/cases/{case_id}/fhir/{version}")
def get_fhir(case_id: str, version: int, user: User = Depends(current_user)):
    with tx() as c:
        r = c.execute("select * from fhir_exports where case_id=%s and claim_version=%s and hospital_id=%s",
                      (case_id, version, user.hospital_id)).fetchone()
    if not r:
        raise HTTPException(404, "No export for that version")
    return r
