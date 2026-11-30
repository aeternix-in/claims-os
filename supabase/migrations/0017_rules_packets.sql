-- Phase A remainder: rules in layers, packets with a manifest hash, page quality, per-payer clocks.

-- waiting periods run from the first policy with this insurer (portability keeps it), not from this year's renewal
alter table policies add column if not exists inception_date date;

-- a packet is what went (or would go) to the payer: an index, the documents in order, and a manifest whose hash
-- is recorded so anyone can check later that the packet wasn't changed
create table packets (
  id            uuid primary key default gen_random_uuid(),
  hospital_id   uuid not null references hospitals(id),
  case_id       uuid not null references cases(id) on delete cascade,
  stage         text not null,
  claim_version int,
  manifest      jsonb not null,               -- [{order, document_id, filename, doc_type, sha256, pages}]
  manifest_sha256 text not null,
  storage_path  text not null,                -- the ZIP (index.pdf + documents + manifest.json)
  created_by    uuid references auth.users(id),
  created_at    timestamptz not null default now()
);
create index packets_case on packets (case_id, created_at desc);
alter table packets enable row level security;
create policy packets_read_own on packets for select to authenticated using (hospital_id = current_hospital_id());

-- how readable each page is (0..1) and why; low scores ask for a better scan before filing
alter table document_pages add column if not exists quality numeric(4,3);
alter table document_pages add column if not exists quality_notes jsonb not null default '[]';

-- FHIR export per claim version, validated, so the exact bundle for any version can be produced again
create table fhir_exports (
  id            bigint generated always as identity primary key,
  hospital_id   uuid not null references hospitals(id),
  case_id       uuid not null references cases(id) on delete cascade,
  claim_version int not null,
  bundle        jsonb not null,
  bundle_sha256 text not null,
  valid         boolean not null,
  errors        jsonb not null default '[]',
  ig_version    text,
  created_at    timestamptz not null default now(),
  unique (case_id, claim_version)
);
alter table fhir_exports enable row level security;
create policy fhir_exports_read_own on fhir_exports for select to authenticated using (hospital_id = current_hospital_id());
