"""Document upload, listing, re-sorting and field confirmation."""
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import Response
from psycopg.types.json import Jsonb
from . import boxes
from pydantic import BaseModel

from . import intake, storage
from .auth import User, current_user
from . import versions
from . import reader
from .db import tx

router = APIRouter(tags=["documents"])

MAX_BYTES = 20 * 1024 * 1024
ALLOWED = {"application/pdf", "image/png", "image/jpeg", "image/jpg", "image/tiff", "text/plain"}
UPLOAD_ROLES = {"desk", "doctor", "accounts", "admin"}


def _event(c, user: User, case: dict, event: str, payload: dict):
    c.execute("""insert into case_events (hospital_id, case_id, event, from_stage, to_stage, actor_id, actor_role, payload)
                 values (%s,%s,%s,%s,%s,%s,%s,%s)""",
              (user.hospital_id, case["id"], event, case["stage"], case["stage"], user.id, user.role, Jsonb(payload)))
    versions.record(c, hospital_id=user.hospital_id, case_id=case["id"], reason=event, actor_id=user.id, actor_role=user.role)


def _case(c, case_id: str, user: User) -> dict:
    case = c.execute("select id, stage from cases where id=%s and hospital_id=%s", (case_id, user.hospital_id)).fetchone()
    if not case:
        raise HTTPException(404, "Case not found")
    return case


@router.post("/cases/{case_id}/documents", status_code=201)
async def upload(case_id: str, file: UploadFile = File(...), doc_type: str | None = Form(None),
                 user: User = Depends(current_user)):
    if user.role not in UPLOAD_ROLES:
        raise HTTPException(403, "Your role cannot upload documents")
    data = await file.read()
    if len(data) > MAX_BYTES:
        raise HTTPException(413, "File is larger than 20 MB")
    mime = (file.content_type or "").lower()
    if data[:5] == b"%PDF-":
        mime = "application/pdf"
    if mime not in ALLOWED:
        raise HTTPException(415, f"Unsupported file type {mime or 'unknown'}: upload PDF, PNG, JPEG or TIFF")
    if doc_type and doc_type not in intake.DOC_TYPES:
        raise HTTPException(422, f"Unknown document type {doc_type}")

    digest = intake.sha256(data)
    with tx() as c:
        case = _case(c, case_id, user)
        dup = c.execute("select id, case_id, filename from documents where hospital_id=%s and sha256=%s",
                        (user.hospital_id, digest)).fetchone()
    if dup:
        same = str(dup["case_id"]) == case_id
        raise HTTPException(409, {"code": "duplicate", "document_id": str(dup["id"]),
                                  "message": f"Already uploaded as {dup['filename']}" + ("" if same else " on another case")})

    result = intake.read_document(data, mime)              # OCR can be slow; outside the transaction
    fields, ai_status, ai_type = reader.read_fields(result, data, mime, hospital_id=user.hospital_id,
                                                    case_id=case_id, actor_id=user.id)   # model call: also outside
    path = f"{user.hospital_id}/{digest[:2]}/{digest}"
    storage.put(path, data, mime)

    final_type = doc_type or (ai_type if result.doc_type == "other" and ai_type else result.doc_type)
    with tx() as c:
        doc = c.execute("""insert into documents (hospital_id, case_id, sha256, storage_path, filename, mime, doc_type, pages,
                           uploaded_by, read_method, page_types, type_scores, type_confirmed, size_bytes, ai_status)
                           values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) returning *""",
                        (user.hospital_id, case_id, digest, path, file.filename, mime, final_type, len(result.pages),
                         user.id, result.method, Jsonb(result.page_types), Jsonb(result.scores), bool(doc_type), len(data),
                         ai_status)).fetchone()
        for i, (text, pt, q, wd) in enumerate(zip(result.pages, result.page_types, result.quality, result.words), start=1):
            c.execute("insert into document_pages (document_id, hospital_id, page, text, page_type, quality, quality_notes, words) values (%s,%s,%s,%s,%s,%s,%s,%s)",
                      (doc["id"], user.hospital_id, i, text, pt, q[0], Jsonb(q[1]), Jsonb(wd)))
        for f in fields:
            c.execute("""insert into extracted_fields (hospital_id, case_id, document_id, name, value, original_value, page,
                         start_pos, end_pos, snippet, method, confidence, quote, sources, flags, needs_review, reader, bbox)
                         values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                      (user.hospital_id, case_id, doc["id"], f.name, f.value, f.value, f.page, f.start, f.end, f.snippet,
                       f.method, f.confidence, f.quote, Jsonb(f.sources), Jsonb(f.flags), f.needs_review, f.method,
                       Jsonb(boxes.locate(result.words[f.page - 1], f.value,
                             result.pages[f.page - 1][max(0, (f.start or 0) - 40):(f.start or 0)] if f.start is not None else None)) if f.page and 0 < f.page <= len(result.words) else None))
        review = sum(f.needs_review for f in fields)
        _event(c, user, case, "document_added", {"document_id": str(doc["id"]), "doc_type": final_type, "sha256": digest,
                                                 "fields": len(fields), "to_verify": review, "ai": ai_status})
    return {"document": doc, "read_method": result.method, "ai_status": ai_status,
            "fields": [{**{k: v for k, v in f.__dict__.items()}, "needs_review": f.needs_review} for f in fields]}


@router.get("/cases/{case_id}/documents")
def list_docs(case_id: str, user: User = Depends(current_user)):
    with tx() as c:
        _case(c, case_id, user)
        docs = c.execute("select * from documents where case_id=%s order by created_at", (case_id,)).fetchall()
        fields = c.execute("select * from extracted_fields where case_id=%s order by created_at, name", (case_id,)).fetchall()
    return {"documents": docs, "fields": fields, "types": intake.DOC_TYPES, "key_fields": intake.KEY_FIELDS}


class DocPatch(BaseModel):
    doc_type: str


@router.patch("/documents/{doc_id}")
def set_type(doc_id: str, body: DocPatch, user: User = Depends(current_user)):
    if body.doc_type not in intake.DOC_TYPES:
        raise HTTPException(422, "Unknown document type")
    with tx() as c:
        d = c.execute("""update documents set doc_type=%s, type_confirmed=true where id=%s and hospital_id=%s
                         returning *""", (body.doc_type, doc_id, user.hospital_id)).fetchone()
        if not d:
            raise HTTPException(404, "Document not found")
        _event(c, user, _case(c, str(d["case_id"]), user), "document_retyped", {"document_id": doc_id, "doc_type": body.doc_type})
    return d


@router.get("/documents/{doc_id}/file")
def get_file(doc_id: str, user: User = Depends(current_user)):
    with tx() as c:
        d = c.execute("select * from documents where id=%s and hospital_id=%s", (doc_id, user.hospital_id)).fetchone()
    if not d:
        raise HTTPException(404, "Document not found")
    url = storage.signed_url(d["storage_path"])
    if url:
        return {"url": url}
    return Response(storage.get_local(d["storage_path"]), media_type=d["mime"],
                    headers={"Content-Disposition": f'inline; filename="{d["filename"]}"'})


class Confirm(BaseModel):
    value: str | None = None     # pass to correct the value; omit to confirm as read


@router.post("/fields/{field_id}/confirm")
def confirm(field_id: str, body: Confirm, user: User = Depends(current_user)):
    if user.role not in UPLOAD_ROLES:
        raise HTTPException(403, "Your role cannot confirm fields")
    with tx() as c:
        f = c.execute("select * from extracted_fields where id=%s and hospital_id=%s for update",
                      (field_id, user.hospital_id)).fetchone()
        if not f:
            raise HTTPException(404, "Field not found")
        value = (body.value or f["value"]).strip()
        if not value:
            raise HTTPException(422, "Value cannot be empty")
        f = c.execute("""update extracted_fields set value=%s, confirmed=true, confirmed_by=%s, confirmed_at=%s
                         where id=%s returning *""", (value, user.id, datetime.now(timezone.utc), field_id)).fetchone()
        _event(c, user, _case(c, str(f["case_id"]), user), "field_confirmed",
               {"field_id": field_id, "name": f["name"], "corrected": value != f["original_value"]})
    return f


# ---------------------------------------------------------------- Engine 1: verify queue and stats
@router.get("/verify-queue")
def verify_queue(limit: int = 100, user: User = Depends(current_user)):
    """Values read below the review threshold (or flagged), not yet checked by a person. Oldest case first."""
    with tx() as c:
        rows = c.execute("""select f.id, f.name, f.value, f.page, f.confidence, f.quote, f.flags, f.sources, f.created_at,
                            d.id as document_id, d.filename, d.doc_type, c.id as case_id, c.case_number, c.stage,
                            p.full_name as patient_name
                            from extracted_fields f join documents d on d.id = f.document_id
                            join cases c on c.id = f.case_id join patients p on p.id = c.patient_id
                            where f.hospital_id=%s and not f.confirmed
                              and coalesce(f.needs_review, f.confidence < %s or jsonb_array_length(f.flags) > 0)
                              and c.stage not in ('closed', 'paid', 'rejected', 'denied')
                            order by c.admitted_at, f.confidence nulls first limit %s""",
                         (user.hospital_id, reader.REVIEW_THRESHOLD, min(limit, 500))).fetchall()
    return {"threshold": reader.REVIEW_THRESHOLD, "items": rows}


@router.get("/engines/ingestion")
def ingestion_stats(user: User = Depends(current_user)):
    with tx() as c:
        d = c.execute("""select count(*) as documents, coalesce(sum(pages),0) as pages,
                         count(*) filter (where ai_status = 'ok') as ai_read,
                         count(*) filter (where ai_status like 'error%%') as ai_failed
                         from documents where hospital_id=%s""", (user.hospital_id,)).fetchone()
        f = c.execute("""select count(*) as fields,
                         count(*) filter (where coalesce(needs_review, confidence < %s or jsonb_array_length(flags) > 0)) as sent_to_verify,
                         count(*) filter (where not confirmed and coalesce(needs_review, confidence < %s or jsonb_array_length(flags) > 0)) as waiting,
                         count(*) filter (where confirmed and value <> original_value) as corrected,
                         count(*) filter (where confirmed and value <> original_value and not coalesce(needs_review, confidence < %s)) as wrong_but_confident,
                         count(*) filter (where flags ? 'readers_disagree') as readers_disagree
                         from extracted_fields where hospital_id=%s""",
                      (reader.REVIEW_THRESHOLD,) * 3 + (user.hospital_id,)).fetchone()
        bands = c.execute("""select case when confidence is null then 'not scored'
                               when confidence < 0.6 then 'under 60%%' when confidence < 0.7 then '60-70%%'
                               when confidence < 0.8 then '70-80%%' when confidence < 0.9 then '80-90%%'
                               when confidence < 0.99 then '90-99%%' else '99%%+' end as band, count(*) as n
                             from extracted_fields where hospital_id=%s group by 1""", (user.hospital_id,)).fetchall()
        by_type = c.execute("""select d.doc_type, count(*) as n from extracted_fields f join documents d on d.id=f.document_id
                               where f.hospital_id=%s group by 1 order by 2 desc""", (user.hospital_id,)).fetchall()
    return {"threshold": reader.REVIEW_THRESHOLD, **d, **f, "confidence_bands": bands, "fields_by_doc_type": by_type}


@router.get("/documents/{doc_id}/pages/{page}.png")
def page_png(doc_id: str, page: int, user: User = Depends(current_user)):
    """One page as an image, for drawing field boxes over it."""
    with tx() as c:
        d = c.execute("select storage_path, mime, pages from documents where id=%s and hospital_id=%s", (doc_id, user.hospital_id)).fetchone()
    if not d:
        raise HTTPException(404, "Document not found")
    if not 1 <= page <= (d["pages"] or 1):
        raise HTTPException(404, "No such page")
    return Response(boxes.render_page(storage.get_bytes(d["storage_path"]), d["mime"], page), media_type="image/png",
                    headers={"Cache-Control": "private, max-age=3600"})


@router.get("/documents/{doc_id}/fields")
def doc_fields(doc_id: str, user: User = Depends(current_user)):
    """Fields read from a document, each with its page and box."""
    with tx() as c:
        return c.execute("""select f.id, f.name, f.value, f.page, f.bbox, f.confirmed from extracted_fields f join documents d on d.id=f.document_id
                            where d.id=%s and d.hospital_id=%s order by f.page, f.name""", (doc_id, user.hospital_id)).fetchall()
