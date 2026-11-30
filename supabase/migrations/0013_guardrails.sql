-- Step 13: guardrails from the 29 Nov engineering architecture (Shashank).
-- Run modes, access log, gateway accounting and cache, flags and tasks as rows, fix records.
-- Run once, after 0012.

-- ---------- run modes (spec section 3, 6): replay | shadow | assist ----------
-- replay = historical claims; shadow = live claims next to the desk, nothing sent, no sign-off;
-- assist = the engine's output reaches the desk and filing needs a sign-off.
alter table cases add column run_mode text not null default 'assist' check (run_mode in ('replay','shadow','assist'));
-- a hospital's default for new claims (existing product claims stay 'assist': the desk already files from the app)
update hospitals set settings = settings || '{"runMode":"assist"}' where not (settings ? 'runMode');

-- every message the engine tries to send to the hospital, and whether it was allowed
create table outbound_log (
  id           bigint generated always as identity primary key,
  hospital_id  uuid not null references hospitals(id),
  case_id      uuid references cases(id) on delete set null,
  run_mode     text not null,
  channel      text not null,              -- whatsapp | email | in_app | nhcx
  kind         text not null,              -- verdict | draft_reply | clock_alert | digest | filing
  allowed      boolean not null,
  reason       text,
  created_at   timestamptz not null default now()
);

-- ---------- access log (spec 18): every read or change of a claim's data ----------
create table access_log (
  id           bigint generated always as identity primary key,
  hospital_id  uuid not null references hospitals(id),
  user_id      uuid references auth.users(id),
  role         user_role,
  method       text not null,
  path         text not null,             -- ids only; never names or values
  case_id      uuid,
  ui_claim_id  text,
  status       int,
  created_at   timestamptz not null default now()
);
create index access_log_case on access_log (case_id, created_at desc);
create index access_log_user on access_log (user_id, created_at desc);
create trigger access_log_append_only before update or delete on access_log for each row execute function forbid_change();

-- ---------- gateway accounting and cache (spec 14) ----------
alter table model_calls add column prompt_id text;
alter table model_calls add column prompt_version text;
alter table model_calls add column region text;
alter table model_calls add column cost_inr numeric(10,4);
alter table model_calls add column schema_valid boolean;
alter table model_calls add column checks_passed boolean;
alter table model_calls add column cache_hit boolean not null default false;
alter table model_calls add column repaired boolean not null default false;
alter table model_calls add column run_mode text;

create table ai_cache (
  request_sha256 text primary key,         -- purpose + prompt version + model + inputs (page hashes, text)
  hospital_id    uuid references hospitals(id),
  purpose        text not null,
  model          text not null,
  prompt_version text not null,
  response       text not null,
  created_at     timestamptz not null default now()
);

-- ---------- flags as rows (spec 9): status and the desk's action are the adoption signal ----------
create table flags (
  id             uuid primary key default gen_random_uuid(),
  hospital_id    uuid not null references hospitals(id),
  case_id        uuid not null references cases(id) on delete cascade,
  stage          text not null,            -- preauth | discharge | claim
  claim_version  int,
  rule_id        text not null,
  rule_version   text not null,            -- rulebook fingerprint the flag was raised under
  kind           text not null,            -- rule | clinical | completeness | arithmetic
  severity       text not null check (severity in ('block','high','medium','low')),
  family         text,
  title          text not null,
  detail         text,
  evidence       jsonb not null default '[]',
  rupee_impact   numeric(12,2),
  likelihood     numeric(4,3),
  route          text,                     -- desk | doctor
  status         text not null default 'open'
                 check (status in ('open','auto_fixed','fixed','accepted_risk','dismissed','superseded')),
  desk_action    text,                     -- fix | accept_risk | dismiss | doctor_note
  desk_reason    text,
  desk_action_by uuid references auth.users(id),
  desk_action_at timestamptz,
  first_seen_at  timestamptz not null default now(),
  last_seen_at   timestamptz not null default now(),
  resolved_at    timestamptz
);
create unique index flags_open_one on flags (case_id, stage, rule_id) where status = 'open';
create index flags_case on flags (case_id, stage, status);

-- fixes (spec 10): every fix stores before, after and the source it relied on
create table fixes (
  id           bigint generated always as identity primary key,
  hospital_id  uuid not null references hospitals(id),
  case_id      uuid not null references cases(id) on delete cascade,
  flag_id      uuid references flags(id),
  rule_id      text not null,
  fix_type     text not null,              -- recompute | fill_form_field | normalise_format | attach_existing | bill_correction
  before       jsonb not null,
  after        jsonb not null,
  citation     jsonb not null,             -- rule source and evidence the fix relied on
  applied_by   uuid references auth.users(id),
  created_at   timestamptz not null default now()
);
create trigger fixes_append_only before update or delete on fixes for each row execute function forbid_change();

-- tasks (spec 10): what a named role must do, with a due time from the claim's clocks
create table tasks (
  id           uuid primary key default gen_random_uuid(),
  hospital_id  uuid not null references hospitals(id),
  case_id      uuid not null references cases(id) on delete cascade,
  flag_id      uuid references flags(id),
  kind         text not null,              -- missing_document | clinical_clarification | doctor_signature | enhancement | billing | query_input | other
  role         text not null,              -- desk | doctor | billing | accounts
  title        text not null,
  due_at       timestamptz,
  status       text not null default 'open' check (status in ('open','done','cancelled')),
  done_by      uuid references auth.users(id),
  done_at      timestamptz,
  created_at   timestamptz not null default now()
);
create unique index tasks_open_per_flag on tasks (flag_id) where status = 'open' and flag_id is not null;
create index tasks_role on tasks (hospital_id, role, status, due_at);

do $$
declare t text;
begin
  foreach t in array array['outbound_log','access_log','flags','fixes','tasks'] loop
    execute format('alter table %I enable row level security', t);
    execute format('create policy %I on %I for select to authenticated using (hospital_id = current_hospital_id())',
                   t || '_read_own', t);
  end loop;
end $$;
alter table ai_cache enable row level security;   -- engine-only (service role); no policy for users

-- ---------- ingestion (spec 7): review decided by code per field class ----------
alter table extracted_fields add column needs_review boolean;
alter table extracted_fields add column reader text;            -- text_layer | ocr | llm_t1 | llm_t2 | human, or a+b when two agreed
