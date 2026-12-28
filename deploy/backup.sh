#!/usr/bin/env bash
# Consistent online backup of the SQLite database (safe while the service is running).
#   sudo ./deploy/backup.sh                    -> $DATA_DIR/backups/mediathek-YYYYmmdd-HHMMSS.db.gz
#   KEEP=30 BACKUP_DIR=/mnt/nas/backup ./deploy/backup.sh
# Cron example (daily 04:30):  30 4 * * *  root  /opt/mediathek-plex/deploy/backup.sh
set -euo pipefail
DATA_DIR=${DATA_DIR:-/var/lib/mediathek-plex}
BACKUP_DIR=${BACKUP_DIR:-$DATA_DIR/backups}
KEEP=${KEEP:-14}
DB="$DATA_DIR/mediathek.db"
[[ -f "$DB" ]] || { echo "Keine Datenbank unter $DB"; exit 1; }
mkdir -p "$BACKUP_DIR"
OUT="$BACKUP_DIR/mediathek-$(date +%Y%m%d-%H%M%S).db"
sqlite3 "$DB" ".backup '$OUT'"
gzip -f "$OUT"
echo "Backup: $OUT.gz"
ls -1t "$BACKUP_DIR"/mediathek-*.db.gz 2>/dev/null | tail -n +$((KEEP + 1)) | xargs -r rm --
