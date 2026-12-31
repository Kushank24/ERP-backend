#!/usr/bin/env bash
# Local performance/equivalence harness.
#
# Starts a throwaway Postgres, loads the schema and synthetic data, and runs the
# equivalence checks. It never touches the production database: every check
# refuses to run unless DATABASE_URL points at the local container.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BACKEND="$(cd "$HERE/.." && pwd)"
CONTAINER=erp-perf-db
PORT=55432
export DATABASE_URL="postgresql+psycopg://perf:perf@127.0.0.1:${PORT}/erp"

psql_run() {
  docker exec -i -e PGOPTIONS='-c client_min_messages=warning' \
    "$CONTAINER" psql -U perf -d erp -q "$@"
}

start() {
  if ! docker info >/dev/null 2>&1; then
    echo "Docker is not running (start OrbStack/Docker Desktop first)." >&2
    exit 1
  fi
  if ! docker ps --filter "name=^${CONTAINER}$" --format '{{.Names}}' | grep -q .; then
    if docker ps -a --filter "name=^${CONTAINER}$" --format '{{.Names}}' | grep -q .; then
      docker start "$CONTAINER" >/dev/null
    else
      docker run -d --name "$CONTAINER" \
        -e POSTGRES_PASSWORD=perf -e POSTGRES_USER=perf -e POSTGRES_DB=erp \
        -p "${PORT}:5432" postgres:17 >/dev/null  # production is 17.6
    fi
  fi
  for _ in $(seq 1 40); do
    docker exec "$CONTAINER" pg_isready -U perf -d erp >/dev/null 2>&1 && return 0
    sleep 2
  done
  echo "Postgres did not become ready." >&2
  exit 1
}

# Prefer the newest real production schema dump over the hand-reconstructed one.
# The reconstruction is missing tables, all 75 indexes, the work_orders trigger
# and several NOT NULL / UNIQUE constraints, so checks that pass against it can
# still fail against production.
pick_schema() {
  local newest
  newest="$(ls -1d "$BACKEND"/../backups/*/ 2>/dev/null | sort | tail -1)"
  if [ -n "$newest" ] && [ -f "${newest}schema.sql" ]; then
    echo "${newest}schema.sql"
  else
    echo "$HERE/schema-local.sql"
  fi
}

load() {
  local schema; schema="$(pick_schema)"
  # Rebuild from scratch so re-running is clean rather than replaying a schema
  # over itself and reporting "already exists" for every constraint.
  psql_run -c 'DROP SCHEMA public CASCADE; CREATE SCHEMA public;' >/dev/null
  # \restrict is pg_dump 18 syntax that psql 17 does not understand; the Supabase
  # extension/schema errors it emits are expected and touch no app table.
  grep -vE '^\\(restrict|unrestrict)' "$schema" | psql_run >/dev/null 2>&1 || true
  psql_run < "$HERE/seed.sql" >/dev/null
  echo "schema loaded from: $schema"
}

checks() {
  local failed=0
  for f in "$HERE"/checks/verify_*.py; do
    printf '%-26s ' "$(basename "$f" .py)"
    # Reload the seed first: the checks truncate the tables they touch, so each
    # one must start from the same known state regardless of what ran before.
    psql_run < "$HERE/seed.sql" >/dev/null
    if out="$("$BACKEND/.venv/bin/python" "$f" 2>&1)"; then
      if printf '%s' "$out" | grep -qE 'MISMATCH|match=FAIL|rows=FAIL|warns=FAIL|FAIL:'; then
        echo FAILED; printf '%s\n' "$out" | tail -5; failed=1
      else
        echo pass
      fi
    else
      echo ERROR; printf '%s\n' "$out" | tail -5; failed=1
    fi
  done
  return $failed
}

case "${1:-all}" in
  start) start ;;
  load)  start; load ;;
  check) start; checks ;;
  all)   start; load; checks ;;
  stop)  docker stop "$CONTAINER" >/dev/null && echo "stopped" ;;
  clean) docker rm -f "$CONTAINER" >/dev/null 2>&1 && echo "removed" ;;
  *) echo "usage: $0 [all|start|load|check|stop|clean]" >&2; exit 2 ;;
esac
