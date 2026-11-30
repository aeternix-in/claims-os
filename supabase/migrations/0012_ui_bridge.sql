-- Step 12: bridge the product UI's claims (ui_claims, one JSON document per claim) into the engine's case model,
-- so every engine (reading, pre-flight, clinical defence, sign-off, versions, NHCX) runs on the claims people
-- actually work in. The UI document stays the input; the engine's rows are derived from it on every save.
-- Run once, after 0011.

alter table cases add column ui_claim_id text;
create unique index cases_ui_claim on cases (hospital_id, ui_claim_id) where ui_claim_id is not null;

alter table payers add column ui_insurer_id text;
create unique index payers_ui_insurer on payers (hospital_id, ui_insurer_id) where ui_insurer_id is not null;

alter table documents add column ui_file_id uuid references ui_files(id);
alter table documents add column ui_doc_id text;         -- the UI checklist item (e.g. L-00012-admission-note)
create unique index documents_ui_file on documents (ui_file_id) where ui_file_id is not null;

-- the UI's own document checklist for the claim, as the pre-flight should judge it
alter table cases add column ui_checklist jsonb;

-- where the bridge stands for each UI claim
alter table ui_claims add column bridged_version int;
alter table ui_claims add column bridge_error text;
alter table ui_claims add column bridged_at timestamptz;

-- AI reading results for files uploaded in the UI (same shape as extracted_fields after step 10)
alter table ui_files add column ai_status text;
