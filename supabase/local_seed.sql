-- ONLY for local Postgres (after local_test_stub.sql + migrations). Never run on Supabase.
-- Demo hospital, 7 payers, and users desk/doc/accounts/owner@demo.in plus other@x.in in a second hospital.
insert into auth.users (email) values ('desk@demo.in'),('doc@demo.in'),('acc@demo.in'),('owner@demo.in'),('other@x.in');
with h as (insert into hospitals (name, city, beds) values ('Demo Hospital', 'New Delhi', 180) returning id),
p as (insert into payers (hospital_id, name, kind, via_tpa)
  select h.id, x.name, x.kind::payer_kind, x.tpa from h, (values
    ('Insurer A','insurer','TPA One'),('Insurer B','insurer',null),('Insurer C','insurer','TPA Two'),
    ('CGHS','scheme',null),('PM-JAY','scheme',null),('ECHS','scheme',null),('DGEHS','scheme',null)) as x(name,kind,tpa) returning 1)
insert into profiles (user_id, hospital_id, full_name, role)
select u.id, h.id, x.n, x.r::user_role from h, auth.users u join (values
  ('desk@demo.in','Desk Lead','desk'),('doc@demo.in','Dr A. Menon','doctor'),
  ('acc@demo.in','Accounts','accounts'),('owner@demo.in','Owner','owner')) as x(e,n,r) on u.email = x.e;
with h as (insert into hospitals (name) values ('Other Hospital') returning id)
insert into profiles (user_id, hospital_id, full_name, role) select u.id, h.id, 'Other Desk', 'desk' from h, auth.users u where u.email='other@x.in';

-- Aeternix staff (internal console): an operator and a reviewer with a grant to the demo hospital only
insert into auth.users (email) values ('ops@aeternix.in'), ('rev@aeternix.in');
insert into aeternix_staff (user_id, full_name, role)
  select id, case email when 'ops@aeternix.in' then 'Operator' else 'Reviewer' end,
         case email when 'ops@aeternix.in' then 'operator' else 'reviewer' end
  from auth.users where email in ('ops@aeternix.in', 'rev@aeternix.in');
insert into staff_grants (user_id, hospital_id)
  select u.id, h.id from auth.users u, hospitals h where u.email in ('ops@aeternix.in', 'rev@aeternix.in') and h.name = 'Demo Hospital';
