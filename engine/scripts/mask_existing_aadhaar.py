"""One-off: mask Aadhaar numbers already stored as text (before step 13). Safe to run more than once.
Usage, from engine/ with DATABASE_URL in .env or the environment:
    python scripts/mask_existing_aadhaar.py            # dry run: counts only
    python scripts/mask_existing_aadhaar.py --apply    # writes"""
import os, sys
from pathlib import Path
ENGINE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ENGINE)); os.chdir(ENGINE)
os.environ.setdefault("SUPABASE_URL", "http://x")
import psycopg
from psycopg.rows import dict_row
from app.config import get_settings
from app.privacy import mask_aadhaar

apply = "--apply" in sys.argv
db = psycopg.connect(get_settings().database_url, row_factory=dict_row)
total = 0
jobs = [
    ("document_pages", "document_id, page", ["text"], "select p.document_id, p.page, p.text, d.doc_type from document_pages p join documents d on d.id=p.document_id"),
    ("ui_files", "id", ["text"], "select id, text, doc_type from ui_files"),
    ("extracted_fields", "id", ["value", "original_value", "snippet", "quote"],
     "select f.id, f.value, f.original_value, f.snippet, f.quote, d.doc_type from extracted_fields f join documents d on d.id=f.document_id"),
]
for table, key, cols, q in jobs:
    n_rows = 0
    for r in db.execute(q).fetchall():
        idp = r.get("doc_type") == "id_proof"
        new = {c: mask_aadhaar(r[c], id_proof=idp)[0] if r.get(c) else r.get(c) for c in cols}
        if any(new[c] != r[c] for c in cols):
            n_rows += 1
            if apply:
                where = " and ".join(f"{k.strip()}=%({k.strip()})s" for k in key.split(","))
                db.execute(f"update {table} set {', '.join(f'{c}=%({c})s' for c in cols)} where {where}",
                           {**new, **{k.strip(): r[k.strip()] for k in key.split(",")}})
    print(f"{table:18} rows with an Aadhaar number: {n_rows}")
    total += n_rows
if apply:
    db.commit()
print("applied" if apply else "dry run (add --apply to write)", "| total rows:", total)
