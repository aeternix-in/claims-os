-- Step 15: the job queue and event log (29 Nov architecture, sections 3 and 6), and Aeternix staff access
-- for the internal console (section 16, 17). Run once, after 0014.

-- ---------- events: append-only; every engine step writes one, and the catalogue decides what runs next ----------
create table events (
  id           bigint generated always as identity primary key,
  hospital_id  uuid not null references hospitals(id),
  case_id      uuid references cases(id) on delete set null,
  name         text not null,              -- document.received, page.classified, record.version_created, scrub.completed ...
  run_mode     text,
  payload      jsonb not null default '{}',
  created_at   timestamptz not null default now()
);
create index events_case on events (case_id, id);
create trigger events_append_only before update or delete on events for each row execute function forbid_change();

-- ---------- jobs: a Postgres table polled with FOR UPDATE SKIP LOCKED ----------
create table jobs (
  id               bigint generated always as identity primary key,
  hospital_id      uuid not null references hospitals(id),
  case_id          uuid,
  engine           text not null,          -- ingestion | record | scrubber | resolution | tracking | query | knowledge | replay
  kind             text not null,          -- e.g. replay.unpack, ingestion.read, scrubber.run
  run_mode         text not null default 'assist',
  priority         int not null default 100, -- lower runs first; replay imports run at 500 so live claims never wait behind them
  payload          jsonb not null default '{}',
  status           text not null default 'queued' check (status in ('queued','running','done','failed','dead')),
  attempts         int not null default 0,
  run_after        timestamptz not null default now(),
  locked_by        text,
  locked_at        timestamptz,
  error            text,
  result           jsonb,
  idempotency_key  text not null unique,   -- engine + kind + claim + input hash + rule and prompt versions
  event_id         bigint references events(id),
  created_at       timestamptz not null default now(),
  finished_at      timestamptz
);
create index jobs_ready on jobs (priority, id) where status = 'queued';
create index jobs_case on jobs (case_id, engine, status);

-- ---------- Aeternix staff: no hospital of their own; explicit grants per hospital ----------
create table aeternix_staff (
  user_id     uuid primary key references auth.users(id),
  full_name   text not null,
  role        text not null check (role in ('operator','reviewer','clinical_admin')),
  active      boolean not null default true,
  created_at  timestamptz not null default now()
);
create table staff_grants (
  user_id      uuid not null references aeternix_staff(user_id),
  hospital_id  uuid not null references hospitals(id),
  granted_by   uuid references auth.users(id),
  created_at   timestamptz not null default now(),
  primary key (user_id, hospital_id)
);

alter table events enable row level security;
create policy events_read_own on events for select to authenticated using (hospital_id = current_hospital_id());
alter table jobs enable row level security;
create policy jobs_read_own on jobs for select to authenticated using (hospital_id = current_hospital_id());
alter table aeternix_staff enable row level security;     -- engine only
alter table staff_grants enable row level security;       -- engine only
