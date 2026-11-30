-- Phase B: the knowledge loop (29 Nov architecture, section 15), tariffs, prompt regression and model bake-off.

-- one row per deduction a payer made, marked predicted (a pre-filing flag pointed at it) or missed
create table outcome_rows (
  id            uuid primary key default gen_random_uuid(),
  hospital_id   uuid not null references hospitals(id),
  case_id       uuid not null references cases(id) on delete cascade,
  deduction_id  uuid not null references deductions(id) on delete cascade,
  payer_id      uuid references payers(id),
  procedure_id  text,
  reason_code   text not null,
  cause         text not null,
  amount        numeric(12,2) not null,
  reason_text   text not null,
  occurred_on   date not null,                 -- the settlement date: the 90-day window runs on this
  predicted     boolean not null,
  predicted_by  text[] not null default '{}',  -- rule ids whose flag pointed at this deduction
  source        text not null,                 -- replay:<run id> | live
  group_key     text,                          -- missed preventable rows only
  created_at    timestamptz not null default now(),
  unique (deduction_id, source)
);
create index outcome_rows_missed on outcome_rows (hospital_id, group_key, occurred_on) where not predicted;

-- missed preventable deductions that look alike: same payer, reason code, procedure and reason wording
create table missed_groups (
  id            uuid primary key default gen_random_uuid(),
  hospital_id   uuid not null references hospitals(id),
  group_key     text not null,
  payer_id      uuid references payers(id),
  reason_code   text not null,
  procedure_id  text,
  signature     text not null,                 -- the words the reasons share
  rows_90d      int not null,
  rupees_90d    numeric(12,2) not null,
  first_seen    date not null,
  last_seen     date not null,
  updated_at    timestamptz not null default now(),
  unique (hospital_id, group_key)
);

-- a proposed rule, from a group that recurred 3+ times in 90 days; a person approves it after the backtest
create table rule_candidates (
  id            uuid primary key default gen_random_uuid(),
  hospital_id   uuid not null references hospitals(id),
  group_id      uuid not null references missed_groups(id) on delete cascade,
  rule          jsonb,                          -- the rule as YAML would hold it (null: needs a person to write)
  rationale     text not null,
  status        text not null default 'proposed' check (status in ('proposed','backtested','approved','rejected','needs_author')),
  backtest      jsonb,
  decided_by    uuid references auth.users(id),
  decided_at    timestamptz,
  decision_note text,
  created_at    timestamptz not null default now()
);
create unique index rule_candidates_open on rule_candidates (group_id) where status in ('proposed','backtested','needs_author');

-- catch rate by month, frozen each month, so drift shows up
create table time_tests (
  id            bigint generated always as identity primary key,
  hospital_id   uuid not null references hospitals(id),
  month         date not null,                 -- first day of the month of settlement
  rulebook      text not null,
  metrics       jsonb not null,
  created_at    timestamptz not null default now(),
  unique (hospital_id, month, rulebook)
);

-- the hospital's agreed tariff with a payer: item rates and package rates, versioned by effective date
create table tariff_uploads (
  id            uuid primary key default gen_random_uuid(),
  hospital_id   uuid not null references hospitals(id),
  payer_id      uuid not null references payers(id) on delete cascade,
  filename      text not null,
  sha256        text not null,
  effective_from date not null,
  columns       jsonb not null,                -- canonical -> source column
  rows          int not null,
  status        text not null default 'active' check (status in ('active','superseded')),
  created_by    uuid references auth.users(id),
  created_at    timestamptz not null default now()
);
create table tariff_items (
  id            bigint generated always as identity primary key,
  hospital_id   uuid not null references hospitals(id),
  payer_id      uuid not null references payers(id) on delete cascade,
  upload_id     uuid not null references tariff_uploads(id) on delete cascade,
  kind          text not null check (kind in ('item','package')),
  code          text,
  description   text not null,
  category      text,                          -- bill category for items
  procedure_id  text,                          -- for packages
  rate          numeric(12,2) not null,
  room_category text,
  effective_from date not null
);
create index tariff_items_lookup on tariff_items (payer_id, kind, effective_from desc);

-- prompt regression runs and model bake-offs
create table prompt_regressions (
  id            bigint generated always as identity primary key,
  purpose       text not null,
  prompt_version text not null,
  prompt_sha    text not null,
  model         text not null,
  mode          text not null check (mode in ('recorded','live')),
  cases         int not null,
  passed        int not null,
  results       jsonb not null,
  commit_sha    text,
  created_at    timestamptz not null default now()
);
create table bakeoff_runs (
  id            uuid primary key default gen_random_uuid(),
  hospital_id   uuid references hospitals(id),
  purpose       text not null,
  models        text[] not null,
  packets       int not null,
  results       jsonb not null,                -- per model: accuracy by field, cost, latency, failures
  commit_sha    text,
  created_at    timestamptz not null default now()
);
