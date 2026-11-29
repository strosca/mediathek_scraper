#!/usr/bin/env bash
# Install Mediathek -> Plex on Debian 12/13 as a systemd service.
#
#   sudo ./deploy/install.sh                       # defaults
#   sudo MEDIA_GROUP=plex PORT=8765 ./deploy/install.sh
#
# Variables:
#   APP_DIR      install location                 (/opt/mediathek-plex)
#   DATA_DIR     database, logs, film list cache  (/var/lib/mediathek-plex)
#   CONF_DIR     config.toml                      (/etc/mediathek-plex)
#   SERVICE_USER system user running the service  (mediathek)
#   MEDIA_GROUP  group that may write the Plex library folders (media)
#   PORT         HTTP port                        (8765)
set -euo pipefail

APP_DIR=${APP_DIR:-/opt/mediathek-plex}
DATA_DIR=${DATA_DIR:-/var/lib/mediathek-plex}
CONF_DIR=${CONF_DIR:-/etc/mediathek-plex}
SERVICE_USER=${SERVICE_USER:-mediathek}
MEDIA_GROUP=${MEDIA_GROUP:-media}
PORT=${PORT:-8765}
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

[[ $EUID -eq 0 ]] || { echo "Bitte mit sudo ausführen."; exit 1; }

echo "==> Pakete"
apt-get update -qq
apt-get install -y -qq python3 python3-venv ffmpeg sqlite3 rsync ca-certificates >/dev/null

echo "==> Benutzer '$SERVICE_USER' und Gruppe '$MEDIA_GROUP'"
getent group "$MEDIA_GROUP" >/dev/null || groupadd --system "$MEDIA_GROUP"
id -u "$SERVICE_USER" >/dev/null 2>&1 || \
  useradd --system --home-dir "$DATA_DIR" --shell /usr/sbin/nologin --user-group "$SERVICE_USER"
usermod -aG "$MEDIA_GROUP" "$SERVICE_USER"
if id -u plex >/dev/null 2>&1; then
  usermod -aG "$MEDIA_GROUP" plex && echo "    Plex-Benutzer zur Gruppe '$MEDIA_GROUP' hinzugefügt"
fi

echo "==> Programm nach $APP_DIR"
mkdir -p "$APP_DIR"
rsync -a --delete --exclude '.venv' --exclude 'data' --exclude '.git' --exclude 'config.toml' \
  --exclude '__pycache__' "$SRC_DIR/" "$APP_DIR/"
python3 -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/pip" install -q --upgrade pip
"$APP_DIR/.venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"

echo "==> Konfiguration und Daten"
mkdir -p "$CONF_DIR" "$DATA_DIR"
if [[ ! -f "$CONF_DIR/config.toml" ]]; then
  sed -e "s|^port = .*|port = $PORT|" -e "s|^data_dir = .*|data_dir = \"$DATA_DIR\"|" \
    "$APP_DIR/config.example.toml" > "$CONF_DIR/config.toml"
fi
chown -R "$SERVICE_USER:$SERVICE_USER" "$DATA_DIR"
chown root:"$SERVICE_USER" "$CONF_DIR/config.toml"; chmod 640 "$CONF_DIR/config.toml"

echo "==> systemd"
sed -e "s|/opt/mediathek-plex|$APP_DIR|g" -e "s|/etc/mediathek-plex|$CONF_DIR|g" \
    -e "s|^User=.*|User=$SERVICE_USER|" -e "s|^Group=.*|Group=$SERVICE_USER|" \
    -e "s|^SupplementaryGroups=.*|SupplementaryGroups=$MEDIA_GROUP|" \
    "$APP_DIR/deploy/mediathek-plex.service" > /etc/systemd/system/mediathek-plex.service
systemctl daemon-reload
systemctl enable --now mediathek-plex.service
systemctl restart mediathek-plex.service

IP=$(hostname -I 2>/dev/null | awk '{print $1}')
cat <<EOF

Fertig. Die Web-Oberfläche: http://${IP:-<server-ip>}:$PORT

Noch zu tun:
  1. Plex-Ordner für die Gruppe '$MEDIA_GROUP' beschreibbar machen, z. B.:
       sudo chgrp -R $MEDIA_GROUP /srv/media/Filme /srv/media/Serien
       sudo chmod -R g+rwX /srv/media/Filme /srv/media/Serien
       sudo find /srv/media/Filme /srv/media/Serien -type d -exec chmod g+s {} +
  2. Im Browser unter Einstellungen die Ordner, TMDB-/OMDb-Keys und optional Plex eintragen.
  Log:    journalctl -u mediathek-plex -f    (oder $DATA_DIR/logs/mediathek.log)
EOF
