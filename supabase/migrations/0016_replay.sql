-- Step 16: Replay (29 Nov architecture, sections 4, 11 and 15). Historical claims go through the same engines
-- as live ones, with a time cursor that hides every outcome until the moment it would have arrived, and a scorer
-- that compares the engine with what the payer actually did. Run once, after 0015.

-- ---------- imports ----------
create table imports (
  id            uuid primary key default gen_random_uuid(),
  hospital_id   uuid not null references hospitals(id),
  status        text not null default 'uploaded'
                check (status in ('uploaded','unpacked','needs_mapping','registered','ingesting','ingested','linked','built','failed')),
  storage_path  text not null,               -- the bundle as handed over (ZIP), kept unchanged
  filename      text not null,
  sha256        text not null,
  mapping_profile_id uuid,
  present       jsonb not null default '{}', -- which kinds of item the bundle had (packets, register, bank, letters)
  report        jsonb,                       -- the import report (section 4, step 6)
  created_by    uuid references auth.users(id),
  created_at    timestamptz not null default now(),
  unique (hospital_id, sha256)
);

create table import_files (
  id            uuid primary key default gen_random_uuid(),
  hospital_id   uuid not null references hospitals(id),
  import_id     uuid not null references imports(id) on delete cascade,
  path          text not null,               -- path inside the bundle
  sha256        text not null,
  kind          text not null check (kind in ('document','register','bank_statement','other')),
  mime          text,
  size_bytes    int,
  file_date     timestamptz,                 -- the file's own date inside the bundle (last resort for effective_at)
  duplicate_of  uuid references import_files(id),
  document_id   uuid,                        -- once ingested
  status        text not null default 'new' check (status in ('new','ingested','skipped','failed')),
  error         text,
  unique (import_id, path)
);

-- the operator maps a register's columns once per hospital; the profile is reused for its next exports
create table mapping_profiles (
  id            uuid primary key default gen_random_uuid(),
  hospital_id   uuid not null references hospitals(id),
  name          text not null,
  signature     text not null,               -- the source header row, normalised, to recognise the same export again
  columns       jsonb not null,              -- {canonical_field: source_column}
  created_by    uuid references auth.users(id),
  created_at    timestamptz not null default now(),
  unique (hospital_id, signature)
);
alter table imports add constraint imports_profile_fk foreign key (mapping_profile_id) references mapping_profiles(id);

create table register_rows (
  id            uuid primary key default gen_random_uuid(),
  hospital_id   uuid not null references hospitals(id),
  import_id     uuid not null references imports(id) on delete cascade,
  row_no        int not null,
  raw           jsonb not null,              -- the row as exported (unmapped columns kept here)
  mapped        jsonb not null,              -- canonical fields
  case_id       uuid references cases(id),
  unique (import_id, row_no)
);

-- ---------- documents can arrive before they are linked to a claim ----------
alter table documents alter column case_id drop not null;
alter table extracted_fields alter column case_id drop not null;
alter table documents add column import_id uuid references imports(id);
alter table documents add column channel text;            -- upload | import | email | whatsapp | scanner | ui
alter table documents add column source_ref text;         -- import path, Message-ID, WhatsApp message id
alter table documents add column link_method text;        -- claim_no | preauth_no | policy_doa | uhid_doa | ip_doa | name_doa | manual
alter table documents add column link_confidence text check (link_confidence in ('high','medium','low'));
alter table documents add column effective_at timestamptz; -- date printed on it, else email date, else file date
alter table documents add column effective_source text;    -- printed | email | file | import

alter table cases add column import_id uuid references imports(id);
alter table cases add column claim_no text;
alter table cases add column preauth_no text;
alter table cases add column ip_no text;
create index cases_import on cases (import_id);

alter table bill_lines add column document_id uuid references documents(id);   -- the bill it was read from (for the time cursor)

-- ---------- what the payer did (section 11) ----------
create table payer_events (
  id            uuid primary key default gen_random_uuid(),
  hospital_id   uuid not null references hospitals(id),
  case_id       uuid not null references cases(id) on delete cascade,
  kind          text not null check (kind in ('preauth_approved','preauth_query','preauth_denied','enhancement_approved',
                                                'final_approved','final_query','query','rejection','settlement_advice')),
  amount        numeric(12,2),
  reference     text,
  document_id   uuid references documents(id),
  received_at   timestamptz not null,         -- effective date: when it would have arrived
  details       jsonb not null default '{}',
  source        text not null,                -- letter | register | bank
  created_at    timestamptz not null default now()
);
create index payer_events_case on payer_events (case_id, received_at);

create table deductions (
  id            uuid primary key default gen_random_uuid(),
  hospital_id   uuid not null references hospitals(id),
  case_id       uuid not null references cases(id) on delete cascade,
  payer_event_id uuid references payer_events(id) on delete cascade,
  amount        numeric(12,2) not null,
  reason_text   text not null,
  reason_code   text not null check (reason_code in ('ROOM_RENT_EXCESS','PROPORTIONATE','NON_PAYABLE','TARIFF_OR_PACKAGE_DIFF',
                  'SUBLIMIT','COPAY','AGREED_DISCOUNT','DOCUMENT_MISSING','NOT_MEDICALLY_JUSTIFIED','EXCESS_LOS',
                  'POLICY_EXCLUSION','WAITING_PERIOD','DUPLICATE','TDS','OTHER')),
  reason_method text not null default 'rules', -- rules | model | reviewer
  cause         text not null check (cause in ('preventable','policy','tariff','unknown')),
  document_id   uuid references documents(id),
  page          int
);

create table bank_transactions (
  id            uuid primary key default gen_random_uuid(),
  hospital_id   uuid not null references hospitals(id),
  import_id     uuid references imports(id) on delete cascade,
  txn_date      date not null,
  narration     text not null,
  reference     text,
  amount        numeric(12,2) not null,       -- credits only
  utr           text,
  raw           jsonb not null default '{}',
  unique nulls not distinct (hospital_id, txn_date, narration, reference, amount)
);

create table payments (
  id            uuid primary key default gen_random_uuid(),
  hospital_id   uuid not null references hospitals(id),
  case_id       uuid references cases(id) on delete cascade,
  bank_txn_id   uuid references bank_transactions(id),
  amount        numeric(12,2),
  tds           numeric(12,2),
  utr           text,
  match_method  text,                         -- utr | exact_amount | batch_subset
  match_score   numeric(4,3),
  status        text not null check (status in ('matched','partial','unmatched','disputed')),
  created_at    timestamptz not null default now()
);

-- the reconstructed outcome per claim, with where each number came from, and conflicts between sources
create table claim_outcomes (
  case_id        uuid primary key references cases(id) on delete cascade,
  hospital_id    uuid not null references hospitals(id),
  claimed        numeric(12,2),
  approved       numeric(12,2),
  settled        numeric(12,2),
  deducted       numeric(12,2),
  tds            numeric(12,2),
  received       numeric(12,2),
  utr            text,
  settled_on     date,
  queried        boolean not null default false,
  rejected       boolean not null default false,
  sources        jsonb not null default '{}',   -- {field: letter | register | bank}
  conflicts      jsonb not null default '[]',
  complete       boolean not null default false,
  updated_at     timestamptz not null default now()
);

-- ---------- replay runs, frozen predictions, labels ----------
create table replay_runs (
  id            uuid primary key default gen_random_uuid(),
  hospital_id   uuid not null references hospitals(id),
  import_id     uuid not null references imports(id),
  status        text not null default 'running' check (status in ('running','done','failed')),
  frozen        boolean not null default false,
  frozen_at     timestamptz,
  commit_sha    text,
  rulebook      text,
  prompt_versions jsonb,
  split         jsonb not null,               -- {dev: [case ids], holdout: [case ids], cutoff_doa}
  metrics       jsonb,
  metrics_sha256 text,
  created_by    uuid references auth.users(id),
  created_at    timestamptz not null default now()
);

create table replay_predictions (
  id            bigint generated always as identity primary key,
  run_id        uuid not null references replay_runs(id) on delete cascade,
  hospital_id   uuid not null references hospitals(id),
  case_id       uuid not null references cases(id) on delete cascade,
  checkpoint    text not null check (checkpoint in ('preauth_filed','query_received','final_filed','after_settlement')),
  cursor_at     timestamptz not null,
  flags         jsonb not null,               -- [{rule_id, family, severity, rupees_at_risk, level}]
  query_risk    numeric(4,3),
  rupees_at_risk numeric(12,2),
  seen          jsonb not null default '{}',  -- what the engine could see at the cursor (documents, events): the leakage audit
  created_at    timestamptz not null default now(),
  unique (run_id, case_id, checkpoint, cursor_at)
);
create trigger replay_predictions_append_only before update or delete on replay_predictions
  for each row execute function forbid_change();

-- ground truth labelled by people. Engines never read this table; only the scorer does (a test checks it).
create table labels (
  id            uuid primary key default gen_random_uuid(),
  hospital_id   uuid not null references hospitals(id),
  labeller_id   uuid not null references auth.users(id),
  schema_version text not null default 'v1',
  target_type   text not null,               -- field | deduction | link | bank_match | flag
  target_ref    text not null,
  value         jsonb not null,
  created_at    timestamptz not null default now(),
  unique (labeller_id, target_type, target_ref)
);

do $$
declare t text;
begin
  foreach t in array array['imports','import_files','mapping_profiles','register_rows','payer_events','deductions',
                           'bank_transactions','payments','claim_outcomes','replay_runs','replay_predictions','labels'] loop
    execute format('alter table %I enable row level security', t);
    execute format('create policy %I on %I for select to authenticated using (hospital_id = current_hospital_id())',
                   t || '_read_own', t);
  end loop;
end $$;

-- work that belongs to an import rather than a claim (map the register, link a stray document)
alter table tasks alter column case_id drop not null;
alter table tasks add column import_id uuid references imports(id) on delete cascade;

-- a reviewer's decision on a conflicting outcome field survives rebuilding the outcomes
alter table claim_outcomes add column overrides jsonb not null default '{}';
