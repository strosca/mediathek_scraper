# Mediathek → Plex

Selbst gehostete Web-App, um Filme, Dokumentationen und Serien aus den öffentlich-rechtlichen Mediatheken
(Datenquelle: MediathekView-Filmliste) zu durchstöbern, nach IMDb- und Rotten-Tomatoes-Wertung zu sortieren und
im Plex-Format in die eigene Plex-Bibliothek herunterzuladen.

- Oberfläche mit Poster-Kacheln, Reihen ("Top bewertet", "Neu", "Läuft bald ab", Genres …), Suche und Filtern, optimiert fürs iPhone (Bottom-Navigation, feste Kopfzeile, Filter als Bottom-Sheet, als Web-App installierbar)
- Abgleich mit TMDB (Poster, Beschreibung, Genre, Jahr, IMDb-ID), IMDb-Wertungen aus dem offiziellen IMDb-Datensatz,
  Rotten Tomatoes über OMDb
- Downloads in höchster Qualität: MP4 direkt, HLS mit ffmpeg ohne Neukodierung, Untertitel als `.de.srt`
- Plex-Benennung, Laden über einen Temp-Ordner, danach Bibliotheks-Scan in Plex
- Optional: automatischer Download ab einer Mindestwertung (standardmäßig aus)
- Englische Tonspur (in die MP4 gemuxt, ohne Neukodierung) und Untertitel `.de.srt`/`.en.srt`, wo verfügbar –
  aus zusätzlichen HLS-Tonspuren oder einer englischen OV-Fassung gleicher Laufzeit; bestehende Downloads lassen
  sich in den Einstellungen nachträglich prüfen (`app/tracks.py`)

## Architektur

```
FastAPI (uvicorn, ein Prozess)
├── Web: Jinja-Templates + HTMX, eigenes CSS, kein Build-Schritt
├── Hintergrund-Jobs (asyncio, Threads für blockierende Arbeit)
│   ├── import   – Filmliste laden (ETag), filtern, zusammenführen      (Intervall einstellbar, Standard 24 h)
│   ├── match    – TMDB-Abgleich, Filmsuche ohne Typ-Hinweis, RT über OMDb    (laufend, gedrosselt; im Leerlauf alle 30 Min.)
│   ├── imdb     – IMDb-Datensatz title.ratings.tsv.gz laden und übernehmen   (täglich, nur bei Änderung)
│   ├── autodl   – Auto-Download nach Wertungsregeln                          (einmal täglich, Standard 06:00)
│   ├── expiry   – "Verfügbar bis" von ARD/ZDF/ARTE/SRF/ORF … nachschlagen     (laufend, gedrosselt; im Leerlauf alle 30 Min.)
│   └── maintenance – gelöschte Dateien erkennen, Temp/Cache aufräumen         (täglich, direkt nach autodl)
├── Download-Worker (Threads, Anzahl einstellbar)
└── SQLite (WAL) – Katalog, Settings, Download-Queue, API-Cache
```

| Modul | Aufgabe |
|---|---|
| `app/filmlist.py` | Download und speicherschonendes Streaming-Parsing der `Filmliste-akt.xz` |
| `app/classify.py` | Heuristik Film/Doku/Serie, Staffel/Folge aus dem Titel, AD/DGS/Trailer entfernen |
| `app/importer.py` | Duplikate (Sender, Qualitäten, OV) zusammenführen, in SQLite schreiben |
| `app/matcher.py`, `app/apis.py` | TMDB/OMDb mit Cache und Tageslimit, Score-Berechnung, manuelle Korrektur |
| `app/plausible.py` | Prüft, ob ein TMDB-Treffer wirklich der Titel aus der Filmliste ist |
| `app/expiry.py` | Ablaufdaten von den Sender-Seiten/APIs |
| `app/downloader.py`, `app/naming.py`, `app/subtitles.py` | Queue, HTTP/ffmpeg, Plex-Namen, TTML/VTT → SRT |
| `app/deletion.py` | Geladene Filme, Serien und Folgen von der Platte löschen |
| `app/plex.py` | Partieller Bibliotheks-Scan nach dem Download |
| `app/autodl.py` | Regeln für automatische Downloads |
| `app/web.py`, `app/templates`, `app/static` | Oberfläche |

### Warum die Filmliste und nicht die API von mediathekviewweb.de?

Beides wurde geprüft. Die Filmliste (≈ 77 MB xz, ≈ 716 000 Einträge) lädt in Sekunden, wird in ≈ 25 s komplett
offline gefiltert und enthält alles in einem Rutsch. Die MVW-API ist paginiert, liefert dieselben Felder, bräuchte für
einen vollständigen Katalog aber Zehntausende Anfragen und hängt von einem Drittdienst ohne Garantien ab. Die
Filmlisten-URL ist in den Einstellungen änderbar (z. B. für einen Mirror).

Weder Filmliste noch MVW-API enthalten ein Ablaufdatum. Es wird deshalb im Hintergrund von den Sendern geholt
(ARD-API `availableTo`, ZDF/3sat JSON-LD `expires`, ARTE-Player-API, SRF/ORF/KiKA über die Seiten). Bei
Einträgen, deren Seite nicht mehr existiert (häufig bei alten 3sat-Links), bleibt es "unbekannt".

### Filterung (Ergebnis mit der echten Liste vom 29.11.2026)

716 253 Einträge → 55 000 Kandidaten → **≈ 15 300 Titel** (≈ 2 400 Filme, 9 700 Dokus, 3 200 Serien mit 45 000 Folgen).

- Dauer: Filme ab 60 min, Folgen ab 20 min, Dokus ab 40 min (einstellbar)
- Immer raus: Audiodeskription, Gebärdensprache, Trailer/Teaser, Klare Sprache
- Themen-Ausschlussliste (Nachrichten, Magazine, Talk, Sport …) – als Regex-Liste in den Einstellungen editierbar
- Sender ein/aus (fremdsprachige ARTE-Kanäle sind standardmäßig aus)
- Originalfassungen/UT-Varianten werden behalten, beim Download aber nach der deutschen Fassung priorisiert
- Krimireihen wie Tatort, Polizeiruf, "Der Usedom-Krimi" werden als Serie geführt (wie bei TMDB/Plex)
- Sicherheitsnetz für Filme ohne Typ-Hinweis (z. B. 3sat "James Bond 007 - Goldfinger" im Thema "James Bond 007",
  Beschreibung nur Handlung): Gibt es den Titel woanders als Film, wird er dort als Quelle ergänzt. Sonst wird jeder
  Eintrag ab 70 min bei TMDB nachgeschlagen (Tabelle `probes`) und nur übernommen, wenn TMDB ihn als bekannten Film
  führt: gleicher Titel, ≥ 100 Stimmen, Laufzeit ±15 min, Jahr ±1. Bestätigte Filme holt ein automatischer
  Import danach in den Katalog. Der erste Durchlauf prüft ≈ 6 000 Titel und dauert etwa eine Stunde.
- Episoden: `(S01/E05)`, `Staffel 2, Folge 4`, `(3/6)`, `Folge 12`, `Donna Leon (11) – Titel`; ohne Nummer werden
  Folgen über ihren Titel gegen die TMDB-Episodenliste abgeglichen

### Schutz vor falschen Zuordnungen

Ein ähnlicher Titel reicht nicht (`app/plausible.py`). Ein TMDB-Treffer wird verworfen, wenn die Laufzeit oder das Jahr
nicht passt, die Sendung lange vor dem Kinostart lief oder TMDB zu einer Doku einen Spielfilm führt. Titelteile wie
"Der Film" oder "Teil 2" zählen nicht als Übereinstimmung.

Ändern sich die Regeln (`MATCHER_VERSION` in `app/matcher.py`), werden alle automatischen Zuordnungen im Hintergrund
einmal neu geprüft. Falsche werden ersetzt oder entfernt und unter Einstellungen als "Korrigierte Zuordnungen"
aufgelistet. Schon geladene Titel werden nur gemeldet, weil eine neue Zuordnung die Dateien in Plex umbenennt.
Zuordnungen von Hand bleiben immer unverändert.

## Installation auf Debian 12/13

```bash
git clone <repo> mediathek-plex && cd mediathek-plex
sudo ./deploy/install.sh                     # optional: MEDIA_GROUP=plex PORT=8765
```

Das Skript
1. installiert `python3-venv`, `ffmpeg`, `sqlite3`,
2. legt den Systembenutzer `mediathek` und die Gruppe `media` an (der Plex-Benutzer wird, falls vorhanden, ebenfalls Mitglied),
3. kopiert das Programm nach `/opt/mediathek-plex`, legt dort ein venv an,
4. schreibt `/etc/mediathek-plex/config.toml` (Port, Datenordner `/var/lib/mediathek-plex`),
5. richtet `mediathek-plex.service` ein und startet ihn.

Danach die Plex-Ordner für die Gruppe beschreibbar machen (Pfade anpassen):

```bash
sudo chgrp -R media /srv/media/Filme /srv/media/Serien
sudo chmod -R g+rwX /srv/media/Filme /srv/media/Serien
sudo find /srv/media/Filme /srv/media/Serien -type d -exec chmod g+s {} +
```

Im Browser öffnen: `http://<server-ip>:8765` → **Einstellungen**:

- **Bibliothek**: Ordner für Filme und Serien (jeweils getrennte Plex-Bibliotheken vom Typ "Filme" bzw. "Serien")
  und Temp-Ordner. Neben jedem Feld steht sofort, ob der Pfad existiert und beschreibbar ist; fehlende Ordner lassen
  sich per Klick anlegen. Der Temp-Ordner sollte auf demselben Dateisystem liegen wie die Bibliothek (dann ist das
  Verschieben ein schnelles Umbenennen).
- **Metadaten**: TMDB-Key (themoviedb.org → Einstellungen → API, v3-Key oder v4-Token) und OMDb-Key (omdbapi.com).
  Mit "Testen" prüfen.
- **Plex** (optional): URL, z. B. `http://127.0.0.1:32400`, und Token
  ([so findet man ihn](https://support.plex.tv/articles/204059436-finding-an-authentication-token-x-plex-token/)).
  "Verbindung testen" zeigt die Bibliotheken samt Ordnern an.

### Konfigurationsdatei

`/etc/mediathek-plex/config.toml` (Entwicklung: `config.toml` im Projektordner, Vorlage `config.example.toml`):

```toml
[server]
host = "0.0.0.0"
port = 8765
allowed_networks = ["127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "::1/128", "fc00::/7", "fe80::/10"]
allow_tailscale = true                           # Tailscale-Geräte wie Heimnetz behandeln
remote_access = true                             # false = nur Heimnetz (und Tailscale)
trusted_proxies = ["127.0.0.0/8", "::1/128"]     # IP des Reverse-Proxys, falls auf einem anderen Rechner

[app]
data_dir = "/var/lib/mediathek-plex"
log_level = "INFO"
```

`allowed_networks` ist das Heimnetz: Dort und über Tailscale ist ein Passwort optional. Andere Anfragen von außerhalb werden mit 403 abgelehnt,
solange unter Einstellungen → Zugang kein Passwort gesetzt ist (scrypt-Hash in der DB, Session-Cookie 30 Tage).
Ist eines gesetzt, müssen sich alle anmelden, auch im Heimnetz. Nach 5 falschen Passwörtern ist eine Adresse
15 Minuten gesperrt. `remote_access = false` beschränkt die App auf Heimnetz und Tailscale,
mit `allow_tailscale = false` zusätzlich ganz auf das Heimnetz.

### Zugriff von unterwegs

**Tailscale (empfohlen)** – privates VPN, kein Passwort und keine Portfreigabe nötig, funktioniert auch bei DS-Lite/CGNAT:

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up
tailscale ip -4                              # Adresse des Servers im VPN
```

Tailscale auf dem iPhone installieren, mit demselben Konto anmelden und `http://<tailscale-ip>:8765` öffnen.

**Eigene Domain mit HTTPS** – öffentlich erreichbar. Zuerst im Heimnetz unter **Einstellungen → Zugang** ein langes
Passwort setzen. Die Domain (oder DynDNS) muss auf den Anschluss zeigen, im Router
die Ports 80 und 443 auf den Server weiterleiten. [Caddy](https://caddyserver.com/docs/install) holt das Zertifikat selbst:

```
# /etc/caddy/Caddyfile, danach: sudo systemctl reload caddy
mediathek.example.de {
    reverse_proxy 127.0.0.1:8765
}
```

Port 8765 nicht direkt im Router freigeben: Ohne HTTPS gehen Passwort und Cookie im Klartext durchs Internet.
Andere Proxys müssen `X-Forwarded-For` und `X-Forwarded-Proto` setzen (Caddy tut das von sich aus), sonst hält die App
Besucher von außen für das Heimnetz.

## Bedienung

- **Start**: Hero-Karussell und Reihen. "Alle" öffnet die Reihe als filterbares Grid.
- **Entdecken**: Suche und Typ (Film/Doku/Serie) oben; Sortierung (kombiniert, IMDb, RT, neu, Ausstrahlung, läuft
  bald ab, Jahr, Titel) und Filter (Sender, Genre, Jahr, Mindestwertung, bewertet/unbewertet, in Plex) im Filter-Sheet.
  Beim Scrollen erscheinen Suche und Filter als Knöpfe in der Kopfzeile.
  Folgen, die als einzelne Dokus/Filme ankommen, aber bei TMDB zur selben Serie gehören, erscheinen nur einmal – als
  Serie, mit allen Folgen auf der Detailseite – und werden als Folgen dieser Serie gespeichert.
- **Detailseite**: Wertungen, Verfügbarkeit, Qualität, Herunterladen. Bei Serien Folgen nach Staffeln, einzeln oder
  "Alle Folgen herunterladen". Unter **TMDB-Zuordnung** lässt sich ein falscher oder fehlender Treffer per Suche
  korrigieren, entfernen oder neu automatisch abgleichen. Manuelle Entscheidungen überschreibt der Hintergrundabgleich nicht.
- **Downloads**: oben die Bibliothek (Filme, Serien/Folgen, Dokus, belegter Platz, freier Platz der Platte), darunter
  laufend, Warteschlange, Fehler (erneut versuchen; HTTP-Downloads werden fortgesetzt) und Verlauf. Jede Kachel zeigt
  „Auto“ oder „Manuell“ und lässt sich filtern; Details, Fehlermeldung und Pfad erscheinen beim Aufklappen.
- **Löschen**: Geladene Filme, Dokus und ganze Serien auf der Detailseite, einzelne Folgen über den Papierkorb neben
  der Folge oder im Download-Verlauf (Eintrag aufklappen). Nach der Bestätigung verschwinden Video und Untertitel von
  der Platte, leere Ordner werden entfernt und Plex neu eingelesen. Gelöschtes holt der Auto-Download nicht wieder (nach
  dem Löschen einer ganzen Serie auch keine neuen Folgen); von Hand lässt es sich erneut laden, solange es in der
  Mediathek steht. Der Filter „In Plex“ zeigt auch Titel, die dort schon abgelaufen sind.
- **Auto-Download** (Einstellungen): läuft einmal täglich zur eingestellten Uhrzeit (Standard 06:00; war der Server
  aus, wird der Lauf beim Start nachgeholt). Für Filme/Dokus/Serien ab IMDb-Wert X und/oder RT-Wert Y, mit
  Mindeststimmen und maximaler Anzahl Titel pro Tag. Jeder Titel wird nur einmal eingereiht. Bei Serien werden alle
  verfügbaren Folgen geladen. Unter Status → "Auto-Download → Jetzt starten" lässt er sich sofort testen.
  Was dreimal hintereinander fehlschlägt, nimmt der Auto-Download danach nicht mehr (auch nicht, wenn der Eintrag
  aus der Fehlerliste entfernt wurde); von Hand geht es weiterhin. In den Einstellungen lassen sich diese Titel
  wieder freigeben.
- **Wartung**: läuft täglich direkt nach dem Auto-Download zur selben Uhrzeit (auch wenn der Auto-Download aus ist).
  So wird die Platte mit der Mediathek nur einmal am Tag geweckt und kann sonst im Spindown bleiben.

### Ranking

`Score = (IMDb × 10 × w_imdb + RT × w_rt) / (w_imdb + w_rt)`. Fehlt eine der beiden Wertungen, zählt die andere allein.
Die Reihe "Top bewertet" berücksichtigt nur Titel mit einer Mindestanzahl an IMDb-Stimmen (einstellbar).

### API-Limits

Alle TMDB/OMDb-Antworten werden in SQLite gecacht (TMDB 7 Tage, OMDb = Auffrischintervall der Wertungen, Standard 30 Tage).
IMDb-Wertung und Stimmen kommen aus IMDbs täglichem Datensatz (`title.ratings.tsv.gz`, ~1,7 Mio. Wertungen,
frei für private, nicht-kommerzielle Nutzung): ein Download am Tag, kein Limit, ~50 MB in der Datenbank.
OMDb wird nur noch für Rotten Tomatoes gebraucht, beliebteste Titel zuerst. OMDb-Anfragen werden pro Tag
gezählt und bei 950 gestoppt (einstellbar). Anfragen pro Tag, Cache-Treffer, Drosselungen und Fehler stehen in den
Einstellungen unter Status. Abgeglichen werden nur neue Titel,
zuerst Filme, dann Serien, dann Dokus. Titel ohne sicheren Treffer werden nach 30 Tagen erneut versucht (max. 4×).

### Plex-Format

```
<Filme>/Titel (Jahr)/Titel (Jahr).mp4
<Filme>/Titel (Jahr)/Titel (Jahr).de.srt
<Serien>/Serie/Season 01/Serie - S01E03 - Folgentitel.mp4
<Serien>/Serie/Season 01/Serie - S01E03 - Folgentitel.de.srt   (Untertitel daneben, Tonspuren stecken in der MP4)
(Folge ohne Staffel → Season 01; Folgen ganz ohne Nummer werden in Season 01 nach Sendedatum durchnummeriert)
```

Dokus/Filme, die TMDB als Serie führt (Folgen ohne Folgennummer im Titel), landen ebenfalls im Serien-Ordner –
sonst bekämen alle Folgen denselben Filmpfad.

Titel und Jahr kommen von TMDB, sonst aus MediathekView. Dateien entstehen im Temp-Ordner, werden als versteckte
`.name.part` in den Zielordner verschoben und dann atomar umbenannt. Plex sieht also nie halbe Dateien. Gelöscht man
eine Datei in Plex, merkt die tägliche Wartung das und der Titel gilt wieder als "nicht in Plex".
Ist ein Bibliotheksordner leer oder nicht erreichbar (Platte nicht gemountet), überspringt die Wartung diese Prüfung.
Unter Einstellungen gibt es dazu zwei Buttons: **Bibliothek abgleichen** markiert alles, was schon in den Ordnern liegt,
wieder als "in Plex" (erkennt auch ältere Benennungen), **Struktur prüfen & korrigieren** verschiebt bestehende
Downloads samt `.srt` ins aktuelle Schema. Beides läuft auch in der täglichen Wartung mit.

## Update

```bash
cd mediathek-plex && git pull
sudo ./deploy/update.sh        # macht vorher ein DB-Backup, kopiert, installiert Abhängigkeiten, startet neu
```

## Backup und Wiederherstellung

Alles Wichtige steckt in einer Datei: `/var/lib/mediathek-plex/mediathek.db` (Settings, API-Keys, Katalog, Zuordnungen,
Download-Verlauf). Die Filmliste und der API-Cache lassen sich jederzeit neu laden.

```bash
sudo /opt/mediathek-plex/deploy/backup.sh          # Online-Backup (sqlite3 .backup), gzip, behält die letzten 14
# täglich per cron:
echo '30 4 * * * root /opt/mediathek-plex/deploy/backup.sh' | sudo tee /etc/cron.d/mediathek-plex-backup

# Wiederherstellen
sudo systemctl stop mediathek-plex
gunzip -c /var/lib/mediathek-plex/backups/mediathek-YYYYmmdd-HHMMSS.db.gz | sudo tee /var/lib/mediathek-plex/mediathek.db >/dev/null
sudo rm -f /var/lib/mediathek-plex/mediathek.db-wal /var/lib/mediathek-plex/mediathek.db-shm
sudo chown mediathek: /var/lib/mediathek-plex/mediathek.db
sudo systemctl start mediathek-plex
```

## Logs und Fehlersuche

```bash
journalctl -u mediathek-plex -f
tail -f /var/lib/mediathek-plex/logs/mediathek.log       # rotiert, 5 × 5 MB
```

Unter Einstellungen → Status stehen Katalogzahlen, der letzte Import und alle Jobs mit "Jetzt starten".

- *Ordner nicht beschreibbar*: Gruppenrechte prüfen (`sudo -u mediathek touch /srv/media/Filme/x`).
- *HLS-Downloads schlagen fehl*: `ffmpeg -version`; manche Streams sind geo-gesperrt (Spalte "Geo" in den technischen Details).
- *Plex-Scan passiert nicht*: Der Zielpfad muss in einem Plex-Bibliotheksordner liegen (gleicher Pfad wie in Plex).

## Entwicklung (Windows/Linux)

```bash
python -m venv .venv
.venv/Scripts/pip install -r requirements.txt pytest      # Linux: .venv/bin/pip
cp config.example.toml config.toml                        # data_dir = "data"
.venv/Scripts/python -m app                               # http://127.0.0.1:8765
.venv/Scripts/python -m pytest -q
```

Unter Windows zeigen die Standardpfade auf `data/library/...`. Auf dem Debian-Server werden sie in den
Einstellungen auf die echten Plex-Ordner gesetzt. `MEDIATHEK_NO_JOBS=1` startet die Oberfläche ohne Hintergrundjobs.
