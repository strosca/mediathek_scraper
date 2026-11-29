#!/usr/bin/env bash
# Update an existing installation from this source folder (e.g. after `git pull`).
#   sudo ./deploy/update.sh
set -euo pipefail
APP_DIR=${APP_DIR:-/opt/mediathek-plex}
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
[[ $EUID -eq 0 ]] || { echo "Bitte mit sudo ausführen."; exit 1; }

"$SRC_DIR/deploy/backup.sh" || echo "Warnung: Backup fehlgeschlagen"
rsync -a --delete --exclude '.venv' --exclude 'data' --exclude '.git' --exclude 'config.toml' \
  --exclude '__pycache__' "$SRC_DIR/" "$APP_DIR/"
"$APP_DIR/.venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"
systemctl restart mediathek-plex.service
systemctl --no-pager --lines=5 status mediathek-plex.service
