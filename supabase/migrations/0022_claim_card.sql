-- Phase C, go 3: the claim card (hospitals never log in: a signed link valid 24 hours plus a WhatsApp code),
-- clock alerts and the evening digest.

alter table registered_senders add column if not exists receives_digest boolean not null default false;

create table card_links (
  id            uuid primary key default gen_random_uuid(),
  hospital_id   uuid not null references hospitals(id),
  case_id       uuid not null references cases(id) on delete cascade,
  sender_id     uuid not null references registered_senders(id),   -- the staff member it was sent to
  reason        text not null,                                      -- verdict | clock_alert | manual
  expires_at    timestamptz not null,
  revoked       boolean not null default false,
  created_at    timestamptz not null default now()
);
create index card_links_case on card_links (case_id, created_at desc);

create table card_sessions (
  id            uuid primary key default gen_random_uuid(),
  link_id       uuid not null references card_links(id) on delete cascade,
  otp_hash      text,
  otp_expires   timestamptz,
  otp_attempts  int not null default 0,
  otp_sent      int not null default 0,
  session_hash  text,                                               -- set once the code is right
  verified_at   timestamptz,
  created_at    timestamptz not null default now()
);

create table clock_alerts (
  clock_id      uuid not null references clocks(id) on delete cascade,
  threshold     text not null check (threshold in ('due_soon','overdue')),
  sent_at       timestamptz not null default now(),
  primary key (clock_id, threshold)
);
