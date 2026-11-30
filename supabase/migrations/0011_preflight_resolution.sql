-- Step 11: Engine 3 (clinical defence) and Engine 4 (Resolution: named sign-off on an exact version).
-- Run once, after 0010.

-- the four clinical-defence questions, answered by the model with quotes checked against the record
create table clinical_defence_runs (
  id            bigint generated always as identity primary key,
  hospital_id   uuid not null references hospitals(id),
  case_id       uuid not null references cases(id) on delete cascade,
  version       int,                         -- claim version the answers were given on
  version_hash  text,
  model         text not null,
  questions_ver text not null,               -- which wording of the four questions
  answers       jsonb not null,              -- [{id, question, verdict, evidence:[{quote, document_id, verified}], gap}]
  status        text not null,               -- supported | weak | not_supported | error
  error         text,
  run_by        uuid references auth.users(id),
  created_at    timestamptz not null default now()
);
create index clinical_defence_case on clinical_defence_runs (case_id, id desc);

-- a named person signs off the exact claim version that will be filed
create table signoffs (
  id            bigint generated always as identity primary key,
  hospital_id   uuid not null references hospitals(id),
  case_id       uuid not null references cases(id) on delete cascade,
  stage         text not null check (stage in ('preauth','discharge','claim')),
  version       int not null,
  version_hash  text not null,
  checks_status text not null,               -- red | amber | green at sign-off
  query_risk    numeric(4,3),
  rulebook      text not null,               -- rulebook fingerprint the checks ran under
  accepted_risk text,                        -- reason, when signing off above the payer's query-risk threshold
  signed_by     uuid not null references auth.users(id),
  signed_name   text not null,
  signed_role   user_role not null,
  created_at    timestamptz not null default now()
);
create index signoffs_case on signoffs (case_id, stage, id desc);

create trigger signoffs_append_only before update or delete on signoffs
  for each row execute function forbid_change();
create trigger clinical_defence_append_only before update or delete on clinical_defence_runs
  for each row execute function forbid_change();

do $$
declare t text;
begin
  foreach t in array array['clinical_defence_runs','signoffs'] loop
    execute format('alter table %I enable row level security', t);
    execute format('create policy %I on %I for select to authenticated using (hospital_id = current_hospital_id())',
                   t || '_read_own', t);
  end loop;
end $$;
