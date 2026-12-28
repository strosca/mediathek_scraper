#!/usr/bin/env bash
# Update an existing installation from this source folder (e.g. after `git pull`).
#   sudo ./deploy/update.sh
set -euo pipefail
APP_DIR=${APP_DIR:-/opt/mediathek-plex}
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
[[ $EUID -eq 0 ]] || { echo "Bitte mit sudo ausführen."; exit 1; }

echo "==> Backup"
bash "$SRC_DIR/deploy/backup.sh" || echo "Warnung: Backup fehlgeschlagen"
echo "==> Programm nach $APP_DIR"
rsync -a --delete --exclude '.venv' --exclude 'data' --exclude '.git' --exclude 'config.toml' \
  --exclude '__pycache__' "$SRC_DIR/" "$APP_DIR/"
echo "==> Abhängigkeiten"
"$APP_DIR/.venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"
# installations from before these settings were in the unit file (see mediathek-plex.service)
DROPIN=/etc/systemd/system/mediathek-plex.service.d
mkdir -p "$DROPIN"
printf '[Service]\nKillMode=mixed\nTimeoutStopSec=15\n' > "$DROPIN/10-stop.conf"
systemctl daemon-reload
echo "==> Neustart (laufende Downloads werden danach fortgesetzt)"
systemctl restart mediathek-plex.service
systemctl --no-pager --lines=5 status mediathek-plex.service
