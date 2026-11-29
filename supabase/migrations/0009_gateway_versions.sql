-- Step 9: model gateway log + versioned claim record (engines 2 and "foundation").
-- Run once, after 0008. Safe on Supabase and on local Postgres (with local_test_stub.sql).

-- ---------- model gateway: one row per model call, never the prompt itself ----------
create table model_calls (
  id             bigint generated always as identity primary key,
  hospital_id    uuid references hospitals(id),          -- null for calls with no hospital (tests, setup)
  case_id        uuid references cases(id) on delete set null,
  purpose        text not null,                          -- must be in the gateway's purpose registry
  engine         text not null,                          -- '1 Ingestion', '3 Scrubber', ...
  provider       text not null,                          -- 'gemini' | 'fake'
  model          text not null,
  status         text not null check (status in ('ok','error','refused')),
  error          text,
  prompt_sha256  text,                                   -- fingerprint of what was sent (after masking)
  masked_items   int not null default 0,                 -- identifiers masked before sending
  input_tokens   int,
  output_tokens  int,
  latency_ms     int,
  actor_id       uuid references auth.users(id),
  created_at     timestamptz not null default now()
);
create index model_calls_hospital on model_calls (hospital_id, created_at desc);
create index model_calls_purpose on model_calls (purpose, created_at desc);

-- ---------- claim record: one immutable version per change ----------
create table claim_versions (
  id           bigint generated always as identity primary key,
  hospital_id  uuid not null references hospitals(id),
  case_id      uuid not null references cases(id) on delete cascade,
  version      int not null,                             -- 1, 2, 3 ... per case
  stage        claim_stage not null,
  reason       text not null,                            -- the event or change that made this version
  snapshot     jsonb not null,                           -- the whole claim as it stood
  changed      jsonb not null default '[]',              -- [{path, from, to}] against the previous version
  hash         text not null,                            -- sha256(prev_hash || canonical snapshot)
  prev_hash    text,
  locked       boolean not null default false,           -- true = this exact version went to a payer
  filing       text,                                     -- 'preauth' | 'final_auth' | 'claim' when locked
  actor_id     uuid references auth.users(id),
  actor_role   user_role,
  created_at   timestamptz not null default now(),
  unique (case_id, version)
);
create index claim_versions_case on claim_versions (case_id, version desc);

create trigger claim_versions_append_only before update or delete on claim_versions
  for each row execute function forbid_change();

do $$
declare t text;
begin
  foreach t in array array['model_calls','claim_versions'] loop
    execute format('alter table %I enable row level security', t);
    execute format('create policy %I on %I for select to authenticated using (hospital_id = current_hospital_id())',
                   t || '_read_own', t);
  end loop;
end $$;
