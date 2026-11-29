#!/usr/bin/env bash
# Rebuild the local test database from scratch: stub + every migration + local seed.
# Usage: scripts/local_db_reset.sh [dbname]   (needs a local Postgres; PGHOST etc. respected)
set -euo pipefail
DB=${1:-ax}
cd "$(dirname "$0")/.."
dropdb --if-exists "$DB" && createdb "$DB"
# roles are cluster-wide: create once, then run the stub without its create-role line
psql -q -d "$DB" -c "do \$\$ begin
  if not exists (select from pg_roles where rolname='authenticated') then create role authenticated nologin; end if;
  if not exists (select from pg_roles where rolname='anon') then create role anon nologin; end if; end \$\$;"
grep -v '^create role' supabase/local_test_stub.sql | psql -q -v ON_ERROR_STOP=1 -d "$DB" >/dev/null
for f in supabase/migrations/0*.sql supabase/local_seed.sql; do
  psql -q -v ON_ERROR_STOP=1 -d "$DB" -f "$f" >/dev/null
done
echo "local database '$DB' ready: $(ls supabase/migrations | wc -l) migrations"
