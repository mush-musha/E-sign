#!/usr/bin/env bash
# Restore CATICS-SIGN from a backup made by the backup service.
#   bash scripts/restore.sh backups/db-YYYYmmdd-HHMMSS.sql.gz [backups/documents-YYYYmmdd-HHMMSS.tar.gz]
# The application is stopped while restoring. The current database is replaced.
set -euo pipefail
cd "$(dirname "$0")/.."
DB_FILE="${1:?Give the db-….sql.gz file}"
DOCS_FILE="${2:-}"
[ -f "$DB_FILE" ] || { echo "Not found: $DB_FILE"; exit 1; }
COMPOSE="docker compose -f docker-compose.yml -f docker-compose.prod.yml"
$COMPOSE ps >/dev/null 2>&1 || COMPOSE="docker compose"
set -a; [ -f .env ] && . ./.env; set +a
DB="${POSTGRES_DB:-catics_sign}"; USER="${POSTGRES_USER:-catics}"

read -r -p "This replaces the current database with $DB_FILE. Type RESTORE to continue: " ok
[ "$ok" = "RESTORE" ] || { echo "Cancelled."; exit 1; }

$COMPOSE stop app worker
$COMPOSE up -d db
sleep 5
$COMPOSE exec -T db psql -U "$USER" -d postgres -c "DROP DATABASE IF EXISTS \"$DB\" WITH (FORCE);"
$COMPOSE exec -T db psql -U "$USER" -d postgres -c "CREATE DATABASE \"$DB\" OWNER \"$USER\";"
gunzip -c "$DB_FILE" | $COMPOSE exec -T db psql -q -U "$USER" -d "$DB"
if [ -n "$DOCS_FILE" ]; then
  [ -f "$DOCS_FILE" ] || { echo "Not found: $DOCS_FILE"; exit 1; }
  $COMPOSE run --rm --no-deps -T --entrypoint sh -v "$(pwd)/$DOCS_FILE:/tmp/docs.tar.gz:ro" app \
    -c "cd /data && tar -xzf /tmp/docs.tar.gz"
fi
$COMPOSE up -d app worker
echo "Restored. Check Settings › System health."
