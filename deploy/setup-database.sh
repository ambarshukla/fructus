#!/usr/bin/env bash
# One-time, ON THE HOST: create the fructus database and its roles inside the existing Postgres
# container, then load the initial dump. Safe to re-run: roles and grants are idempotent, and the
# restore refuses to run over a database that already has tables.
#
#   ./setup-database.sh <path to fructus.dump>
#
# Roles (decision D-021):
#   fructus_owner     owns the schema; runs migrations only
#   fructus_pipeline  what the pipeline connects as: SELECT / INSERT / UPDATE, never DELETE or TRUNCATE
#   fructus_web       what the site connects as: reads, plus the writes a review decision triggers
#   fructus_reader    for people browsing the data (psql, DBeaver): SELECT only
# Neither runtime role can delete anything: "append-only" is enforced by the database, not just the code.
set -euo pipefail

DUMP="${1:?usage: setup-database.sh <fructus.dump>}"
PG_CONTAINER="${PG_CONTAINER:?set PG_CONTAINER: the existing Postgres container}"
PG_SUPERUSER="${PG_SUPERUSER:?set PG_SUPERUSER: its superuser}"
ENV_FILE="${ENV_FILE:-/opt/fructus/src/deploy/.env}"   # compose reads it from the deploy folder of the clone
psql() { docker exec -i "$PG_CONTAINER" psql -v ON_ERROR_STOP=1 -U "$PG_SUPERUSER" "$@"; }

test -d "$(dirname "$ENV_FILE")" || { echo "clone the repository to /opt/fructus/src first"; exit 1; }
if [ ! -f "$ENV_FILE" ]; then
  umask 077
  cat >"$ENV_FILE" <<EOF
OWNER_PASSWORD=$(openssl rand -hex 24)
PIPELINE_PASSWORD=$(openssl rand -hex 24)
WEB_PASSWORD=$(openssl rand -hex 24)
PG_HOST=${PG_CONTAINER}
# PROXY_NETWORK=<the reverse proxy Docker network>      (required: add it by hand)
# SEC_USER_AGENT="fructus <your contact address>"     (required: add it by hand)
EOF
fi
# read the passwords by key rather than sourcing the file: other lines (SEC_USER_AGENT) are not shell syntax
get() { sed -n "s/^$1=//p" "$ENV_FILE" | tail -1; }
grep -q '^READER_PASSWORD=' "$ENV_FILE" || echo "READER_PASSWORD=$(openssl rand -hex 24)" >>"$ENV_FILE"
OWNER_PASSWORD=$(get OWNER_PASSWORD); PIPELINE_PASSWORD=$(get PIPELINE_PASSWORD)
WEB_PASSWORD=$(get WEB_PASSWORD); READER_PASSWORD=$(get READER_PASSWORD)

echo "== roles"
psql -d postgres <<SQL
DO \$\$ BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='fructus_owner')    THEN CREATE ROLE fructus_owner LOGIN; END IF;
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='fructus_pipeline') THEN CREATE ROLE fructus_pipeline LOGIN; END IF;
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='fructus_web')      THEN CREATE ROLE fructus_web LOGIN; END IF;
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='fructus_reader')   THEN CREATE ROLE fructus_reader LOGIN; END IF;
END \$\$;
ALTER ROLE fructus_owner PASSWORD '${OWNER_PASSWORD}';
ALTER ROLE fructus_pipeline PASSWORD '${PIPELINE_PASSWORD}' CONNECTION LIMIT 4;
ALTER ROLE fructus_web PASSWORD '${WEB_PASSWORD}' CONNECTION LIMIT 10;
ALTER ROLE fructus_reader PASSWORD '${READER_PASSWORD}' CONNECTION LIMIT 3;
ALTER ROLE fructus_reader SET default_transaction_read_only = on;
SQL
if ! psql -d postgres -Atc "SELECT 1 FROM pg_database WHERE datname='fructus'" | grep -q 1; then
  psql -d postgres -c "CREATE DATABASE fructus OWNER fructus_owner"
fi
psql -d fructus <<SQL
REVOKE ALL ON DATABASE fructus FROM PUBLIC;
GRANT CONNECT ON DATABASE fructus TO fructus_pipeline, fructus_web, fructus_reader;
ALTER SCHEMA public OWNER TO fructus_owner;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO fructus_pipeline, fructus_web, fructus_reader;
SQL

echo "== initial load"
if [ "$(psql -d fructus -Atc "SELECT count(*) FROM pg_tables WHERE schemaname='public'")" != "0" ]; then
  echo "fructus already has tables: not restoring over them (this database is production; it is only ever added to)"
else
  docker exec -i "$PG_CONTAINER" pg_restore -U "$PG_SUPERUSER" -d fructus --no-owner --role=fructus_owner --exit-on-error <"$DUMP"
fi

echo "== grants"
psql -d fructus <<'SQL'
GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA public TO fructus_pipeline;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO fructus_pipeline, fructus_web;
GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA public TO fructus_pipeline, fructus_web;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO fructus_web, fructus_reader;
GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA public TO fructus_reader;
-- a review decision appends the decision, then runs the matcher and the checks for one company
GRANT INSERT ON review_decisions, review_items, review_item_statements, review_item_candidates, events, event_versions,
                match_log, policy_actions, policy_versions, runs, check_results TO fructus_web;
GRANT UPDATE ON review_decisions, events, runs TO fructus_web;
-- tables added by later migrations (created by the owner) get the same base rights
ALTER DEFAULT PRIVILEGES FOR ROLE fructus_owner IN SCHEMA public GRANT SELECT, INSERT, UPDATE ON TABLES TO fructus_pipeline;
ALTER DEFAULT PRIVILEGES FOR ROLE fructus_owner IN SCHEMA public GRANT SELECT ON TABLES TO fructus_web, fructus_reader;
ALTER DEFAULT PRIVILEGES FOR ROLE fructus_owner IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO fructus_pipeline, fructus_web;
SQL

echo "== check"
psql -d fructus -Atc "SELECT 'events: ' || count(*) FROM events"
cat <<EOF

Done. The web container reads $ENV_FILE (DATABASE_URL is built from WEB_PASSWORD by docker-compose.yml).
For browsing from the laptop (through a tunnel to 127.0.0.1:15433): user fructus_reader, password READER_PASSWORD in $ENV_FILE.
For the pipeline on your laptop, put these two lines in fructus/.env.production there:
  PRODUCTION_PIPELINE_URL=postgresql://fructus_pipeline:${PIPELINE_PASSWORD}@127.0.0.1:15432/fructus
  PRODUCTION_OWNER_URL=postgresql://fructus_owner:${OWNER_PASSWORD}@127.0.0.1:15432/fructus
EOF
