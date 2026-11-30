-- Phase C, go 2: WhatsApp (Meta Cloud API, one shared Aeternix number). Inbound like the mail inbox; outbound
-- through the run-mode guard, every message recorded with Meta's delivery status.

alter table inbound_messages add column if not exists kind text;          -- text | image | document | other
alter table inbound_messages add column if not exists body text;          -- text or caption (WhatsApp)
alter table inbound_messages add column if not exists context_id text;    -- the message this one replies to

create table outbound_messages (
  id            uuid primary key default gen_random_uuid(),
  hospital_id   uuid not null references hospitals(id),
  case_id       uuid references cases(id) on delete set null,
  channel       text not null check (channel in ('whatsapp')),
  to_address    text not null,
  kind          text not null,                 -- verdict | clock_alert | digest | login_code | reply
  template      text,                          -- approved template name; null for a free reply inside the 24 h window
  params        jsonb not null default '[]',
  body          text,                          -- what the person sees (rendered), for the record
  external_id   text unique,                   -- Meta's message id
  status        text not null default 'queued' check (status in ('queued','sent','delivered','read','failed','refused')),
  error         text,
  created_at    timestamptz not null default now(),
  updated_at    timestamptz not null default now()
);
create index outbound_messages_case on outbound_messages (case_id, created_at desc);
alter table outbound_messages enable row level security;
create policy outbound_messages_read_own on outbound_messages for select to authenticated using (hospital_id = current_hospital_id());

-- platform jobs that belong to no hospital yet (a photo from an unknown number is kept before anyone knows whose it is)
alter table jobs alter column hospital_id drop not null;
