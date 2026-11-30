-- Step 14: Engine 6 (Query), per the 29 Nov architecture section 12.
-- A payer query is split into asks; each ask gets evidence by code; one reply is drafted in which every
-- factual sentence cites a page; unsupported sentences are removed and their ask is marked needs_input.
-- Run once, after 0013.

create table query_asks (
  id            uuid primary key default gen_random_uuid(),
  hospital_id   uuid not null references hospitals(id),
  case_id       uuid not null references cases(id) on delete cascade,
  query_ref     text not null,             -- the product's query id (e.g. L-00012-q1) or queries.id
  round_no      int not null default 1,
  ask_no        int not null,
  text          text not null,
  label         text not null check (label in ('missing_document','clinical_clarification','billing_justification',
                                               'policy_question','identity_kyc','other')),
  evidence_needed text,
  status        text not null default 'open' check (status in ('open','answered','needs_input')),
  created_at    timestamptz not null default now(),
  unique (case_id, query_ref, round_no, ask_no)
);

create table query_replies (
  id               uuid primary key default gen_random_uuid(),
  hospital_id      uuid not null references hospitals(id),
  case_id          uuid not null references cases(id) on delete cascade,
  query_ref        text not null,
  round_no         int not null default 1,
  draft_version    int not null,
  payer_id         uuid references payers(id),
  labels           text[] not null default '{}',
  subject          text,
  body             text not null,             -- the letter, with [D<n> p<page>] markers
  answers          jsonb not null,            -- [{ask_no, label, sentences:[{s, cites:[{ref, page, quote, verified, supported}]}], needs_input}]
  evidence         jsonb not null,            -- [{ref, kind, document_id, page, label}] what D1..Dn point to
  attachments      jsonb not null default '[]',
  removed          jsonb not null default '[]',  -- sentences removed as unsupported, with why
  signoff_role     text not null check (signoff_role in ('doctor','desk')),
  author           text not null default 'engine',  -- engine | person (an edited draft)
  model            text,
  prompt_version   text,
  signed_off_by    uuid references auth.users(id),
  signed_name      text,
  signed_at        timestamptz,
  sent_at          timestamptz,
  sent_body_sha256 text,
  edit_ratio       numeric(4,3),              -- share of the draft changed before sending
  outcome          text check (outcome in ('accepted','failed')),
  embedding        jsonb,                     -- for precedent retrieval (pgvector later)
  created_by       uuid references auth.users(id),
  created_at       timestamptz not null default now(),
  unique (case_id, query_ref, round_no, draft_version)
);
create index query_replies_case on query_replies (case_id, query_ref, draft_version desc);
create index query_replies_library on query_replies (hospital_id, payer_id, outcome) where sent_at is not null;

do $$
declare t text;
begin
  foreach t in array array['query_asks','query_replies'] loop
    execute format('alter table %I enable row level security', t);
    execute format('create policy %I on %I for select to authenticated using (hospital_id = current_hospital_id())',
                   t || '_read_own', t);
  end loop;
end $$;
