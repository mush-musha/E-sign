#!/bin/sh
# CATICS-SIGN backups: PostgreSQL dump + document store, kept BACKUP_KEEP_DAYS days.
#   backup.sh        run forever, one backup per day at BACKUP_HOUR (UTC)
#   backup.sh now    one backup immediately
set -eu
OUT=/backups
KEEP="${BACKUP_KEEP_DAYS:-14}"
HOUR="${BACKUP_HOUR:-1}"

run_backup() {
  stamp=$(date -u +%Y%m%d-%H%M%S)
  echo "[$(date -u)] backup $stamp starting"
  PGPASSWORD="$POSTGRES_PASSWORD" pg_dump -h db -U "$POSTGRES_USER" -d "$POSTGRES_DB" --no-owner \
    | gzip -9 > "$OUT/db-$stamp.sql.gz.part"
  mv "$OUT/db-$stamp.sql.gz.part" "$OUT/db-$stamp.sql.gz"
  tar -czf "$OUT/documents-$stamp.tar.gz.part" -C /data documents pki 2>/dev/null || tar -czf "$OUT/documents-$stamp.tar.gz.part" -C /data documents
  mv "$OUT/documents-$stamp.tar.gz.part" "$OUT/documents-$stamp.tar.gz"
  find "$OUT" -name '*.gz' -mtime +"$KEEP" -delete
  # Optional copy to another place (S3, Google Drive, another server…) with rclone: set BACKUP_RCLONE_REMOTE.
  if [ -n "${BACKUP_RCLONE_REMOTE:-}" ] && command -v rclone >/dev/null 2>&1; then
    rclone copy "$OUT" "$BACKUP_RCLONE_REMOTE" --include '*.gz' --max-age 26h || echo "rclone copy failed"
  fi
  date -u +%Y-%m-%dT%H:%M:%S+00:00 > "$OUT/last_backup.txt"
  echo "[$(date -u)] backup $stamp done"
}

if [ "${1:-}" = "now" ]; then
  run_backup
  exit 0
fi

echo "Backups every day at ${HOUR}:00 UTC into $OUT (kept $KEEP days)"
[ -f "$OUT/last_backup.txt" ] || run_backup
while true; do
  if [ "$(date -u +%H)" -eq "$HOUR" ] && [ "$(cat "$OUT/.last_day" 2>/dev/null)" != "$(date -u +%Y%m%d)" ]; then
    run_backup && date -u +%Y%m%d > "$OUT/.last_day"
  fi
  sleep 300
done
