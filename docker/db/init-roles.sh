#!/bin/sh
# Creates least-privilege roles and the `hitl` schema in each database.
# Runs automatically on first start of the postgres container (docker-entrypoint-initdb.d)
# and in CI against the service container. Table-level grants live in the migrations.
#
#   hitl_owner   owns the schema, runs Alembic migrations (DDL) and loads the demo CRM
#   hitl_worker  the agent: triage and execution; column-level UPDATE grants, no DELETE
#   hitl_web     review UI + intake API: the only role that can approve or reject actions
set -eu

: "${HITL_OWNER_PASSWORD:?}" "${HITL_WORKER_PASSWORD:?}" "${HITL_WEB_PASSWORD:?}"

for db in "$POSTGRES_DB" ${HITL_EXTRA_DATABASES:-}; do
  if [ "$db" != "$POSTGRES_DB" ]; then
    psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tc \
      "SELECT 1 FROM pg_database WHERE datname = '$db'" | grep -q 1 \
      || psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "CREATE DATABASE \"$db\""
  fi
  psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$db" \
    -v owner_pw="$HITL_OWNER_PASSWORD" \
    -v worker_pw="$HITL_WORKER_PASSWORD" \
    -v web_pw="$HITL_WEB_PASSWORD" <<'SQL'
SELECT format('CREATE ROLE hitl_owner LOGIN PASSWORD %L', :'owner_pw')
  WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'hitl_owner') \gexec
SELECT format('CREATE ROLE hitl_worker LOGIN PASSWORD %L', :'worker_pw')
  WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'hitl_worker') \gexec
SELECT format('CREATE ROLE hitl_web LOGIN PASSWORD %L', :'web_pw')
  WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'hitl_web') \gexec

SELECT format('REVOKE ALL ON DATABASE %I FROM PUBLIC', current_database()) \gexec
SELECT format('GRANT CONNECT ON DATABASE %I TO hitl_owner, hitl_worker, hitl_web',
              current_database()) \gexec
REVOKE ALL ON SCHEMA public FROM PUBLIC;
CREATE SCHEMA IF NOT EXISTS hitl AUTHORIZATION hitl_owner;
GRANT USAGE ON SCHEMA hitl TO hitl_worker, hitl_web;
ALTER ROLE hitl_worker SET statement_timeout = '60s';
ALTER ROLE hitl_web SET statement_timeout = '10s';
SQL
done
