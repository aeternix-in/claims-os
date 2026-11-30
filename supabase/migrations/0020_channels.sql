-- Phase C, go 1: channels in. The claims inbox (own mail server, Mumbai) feeds documents and payer messages
-- into claims. Only registered senders are processed; everything received is kept as it arrived.

alter table hospitals add column if not exists slug text unique;           -- claims+<slug>@in.aeternix.in
create or replace function hospital_slug() returns trigger language plpgsql as $$
declare base text; n int := 1;
begin
  if new.slug is null then
    base := trim(both '-' from lower(regexp_replace(new.name, '[^A-Za-z0-9]+', '-', 'g')));
    new.slug := base;
    while exists (select 1 from hospitals where slug = new.slug and id <> new.id) loop
      n := n + 1; new.slug := base || '-' || n;
    end loop;
  end if;
  return new;
end $$;
create trigger hospitals_slug before insert or update of name, slug on hospitals for each row execute function hospital_slug();
update hospitals set slug = null where slug is null;     -- fires the trigger for existing hospitals
alter table payers add column if not exists email_domains text[] not null default '{}';   -- e.g. {tpaone.in}

-- who may send to a hospital's inbox (and later its WhatsApp): staff addresses, a scanner, payer domains
create table registered_senders (
  id            uuid primary key default gen_random_uuid(),
  hospital_id   uuid not null references hospitals(id) on delete cascade,
  channel       text not null check (channel in ('email','whatsapp')),
  address       text not null,                 -- 'desk@hospital.in', '@hospital.in' (whole domain), '+919812345678'
  kind          text not null check (kind in ('staff','scanner','payer')),
  name          text,
  role          text,                          -- desk | doctor | billing | accounts | admin (staff only)
  user_id       uuid references auth.users(id),
  require_dkim  boolean not null default true, -- email: the sending domain must sign the message
  active        boolean not null default true,
  created_at    timestamptz not null default now(),
  unique (hospital_id, channel, address)
);

-- every message received, kept as it arrived (raw .eml / WhatsApp payload in storage)
create table inbound_messages (
  id            uuid primary key default gen_random_uuid(),
  hospital_id   uuid references hospitals(id),        -- null: no tenant matched the address
  channel       text not null check (channel in ('email','whatsapp')),
  external_id   text not null,                          -- Message-ID / WhatsApp message id
  thread_key    text,                                   -- first Message-ID of the conversation
  from_address  text not null,
  to_address    text,
  subject       text,
  sent_at       timestamptz,                            -- the message's own Date: the effective date of what it carries
  received_at   timestamptz not null default now(),
  raw_path      text not null,
  sha256        text not null,
  sender_id     uuid references registered_senders(id),
  sender_kind   text,                                   -- staff | scanner | payer | unknown
  dkim          text,                                   -- pass | fail | none | not_required
  status        text not null default 'received'
                check (status in ('received','processed','unknown_sender','rejected','failed')),
  reason        text,
  case_id       uuid references cases(id),
  link_method   text,
  documents     int not null default 0,
  created_at    timestamptz not null default now(),
  unique (channel, external_id)
);
create index inbound_messages_thread on inbound_messages (hospital_id, thread_key);
create index inbound_messages_status on inbound_messages (hospital_id, status, received_at desc);
alter table inbound_messages enable row level security;
create policy inbound_messages_read_own on inbound_messages for select to authenticated using (hospital_id = current_hospital_id());
alter table registered_senders enable row level security;
create policy registered_senders_read_own on registered_senders for select to authenticated using (hospital_id = current_hospital_id());

alter table documents add column if not exists message_id uuid references inbound_messages(id);
