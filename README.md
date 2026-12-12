# icloud-mail-mcp

Remote-MCP-Server, über den Claude (App oder Web, von jedem Gerät) auf ein **iCloud-Postfach** zugreift:
Mails suchen und lesen, Anhänge als Text lesen, Mails senden, als Entwurf ablegen, zeitgesteuert
versenden, löschen und verschieben.

Gedacht für einen kleinen Heimserver (z. B. Raspberry Pi). Der Server lauscht nur auf `127.0.0.1`
und wird ausschließlich über **Tailscale Funnel** auf dem Pfad `/mcp` veröffentlicht.
Jede Anfrage braucht den Header `X-API-Key`.

```
Claude ── HTTPS 443, Header "X-API-Key: <MCP_TOKEN>"
  └─ Tailscale Funnel  https://<PUBLIC_HOST>/mcp   (nur Pfad /mcp)
       └─ server.py  127.0.0.1:8010  (systemd-User-Unit)
            ├─ IMAP imap.mail.me.com:993
            └─ SMTP smtp.mail.me.com:587
```

## Tools

| Tool | Zweck |
|---|---|
| `list_folders` | Ordner des Postfachs inkl. SPECIAL-USE-Flags |
| `list_emails` | Suche (Tage, ungelesen, unbeantwortet, Absender, Betreff), neueste zuerst |
| `get_email` | Mail komplett lesen (Text max. 20.000 Zeichen) |
| `read_attachment` | Anhang als Text (PDF, TXT, CSV, HTML, JSON …) |
| `get_attachment_file` | Anhang als Datei (Originalbytes, max. 20 MB), z. B. zum Weiterreichen an den Dropbox-Connector |
| `send_email` | Senden über iCloud-SMTP, Kopie in „Sent Messages“, kleine Base64-Anhänge. Bricht die Verbindung während des Sendens ab, meldet es „Versand unklar“ statt eines Fehlers |
| `delete_email` | Standard: in den Papierkorb (per `\Trash`-Flag ermittelt). `permanent=True` nur im Papierkorb selbst. Max. 25 uids |
| `move_email` | Verschieben, z. B. archivieren oder aus dem Papierkorb wiederherstellen. Max. 25 uids |
| `create_folder` | Neuen Ordner auf oberster Ebene anlegen (z. B. Immobilien, Jobs); existiert er schon, passiert nichts |
| `create_draft` | Mail als Entwurf in „Drafts“ ablegen (Flag `\Draft`), ohne zu senden; erscheint in Apple Mail unter „Entwürfe“ |
| `schedule_email` | Mail für einen Zeitpunkt planen (ISO 8601, ohne Offset in `TIMEZONE`, max. 90 Tage); der Server sendet sie selbst |
| `list_scheduled` | Geplante Mails mit Versandzeitpunkt und Status |
| `cancel_scheduled` | Geplante Mails abbrechen: als Entwurf ohne Planungsdaten nach „Drafts“, nichts geht verloren. Max. 25 uids |

Die Lese-Tools markieren nie etwas als gelesen. Schreibende Tools arbeiten ausschließlich mit UID-Befehlen:
IMAP `MOVE`, falls angeboten, sonst `UID COPY` + `UID STORE +FLAGS (\Deleted)` + `UID EXPUNGE` (UIDPLUS).
Ein einfaches `EXPUNGE` wird nie ausgeführt. iCloud bietet aktuell kein MOVE, aber UIDPLUS.

## Geplanter Versand

`schedule_email` legt die fertige Mail im Ordner „Geplant“ ab (wird bei Bedarf angelegt), schreibt den
Versandzeitpunkt in UTC in den Header `X-Scheduled-At` und signiert sie (`X-Schedule-Signature`, HMAC mit einem
aus `MCP_TOKEN` abgeleiteten Schlüssel). Ein Hintergrund-Thread im Server prüft den Ordner jede Minute,
verschickt fällige Mails über SMTP, legt die Kopie in „Sent Messages“ ab und entfernt sie aus „Geplant“. Vor dem
Versand werden die Planungs-Header entfernt und das Datum auf die Versandzeit gesetzt.

- **Übersteht Neustarts:** Der Zustand liegt im Postfach, nicht auf dem Pi.
- **Abbrechen ohne Claude:** In Apple Mail die Mail aus „Geplant“ löschen. Eine markierte Mail (Fähnchen) wird
  nicht gesendet, damit lässt sich ein Versand auch anhalten. Gelöschte (`\Deleted`) Mails werden übersprungen.
- **Nur echte Planungen:** Gesendet wird nur, was `schedule_email` signiert hat und vom eigenen Konto stammt.
  `move_email` nach „Geplant“ ist gesperrt; `cancel_scheduled` legt einen Entwurf ohne Planungsdaten an.
- **Kein Doppelversand:** Vor dem SMTP-Versand wird die Mail markiert (`\Flagged`). Bricht die Verbindung ab,
  nachdem die Mail schon angekommen sein kann, wird sie nicht wiederholt, sondern bleibt markiert liegen.
  Fehler beim Schließen der Verbindung zählen als gesendet.
- **Fehler:** Scheitert SMTP sicher vor der Zustellung (Verbindung, Login, Ablehnung), wird die Mail mit Zähler
  (`X-Schedule-Attempts`) neu abgelegt und nach 10 Minuten erneut versucht. Nach 5 Fehlversuchen bleibt sie
  markiert liegen. Mehr als 24 Stunden überfällige Mails (Server war aus) werden angehalten statt verspätet gesendet.
- **Hinweis-Mail:** Wird eine Mail angehalten oder ist der Versand unklar, liegt eine ungelesene Hinweis-Mail im
  Posteingang. `list_scheduled` zeigt den Status.
- Der Planer startet mit dem Dienst (`python server.py`), wenn `ICLOUD_APP_PASSWORD` gesetzt ist, und läuft nur
  einmal (Sperrdatei). Nach fehlgeschlagenem iCloud-Login wartet er 5 bis 30 Minuten. Beim Stoppen des Dienstes
  wird ein laufender Versand abgeschlossen.
- Wird `MCP_TOKEN` geändert, werden bereits geplante Mails nicht mehr gesendet (Signatur passt nicht).

Sicherheit:
- Nur `127.0.0.1`; ohne oder mit falschem `X-API-Key` → 401 (Fehlversuche werden im Log gezählt).
- DNS-Rebinding-Schutz: erlaubt sind nur localhost und `PUBLIC_HOST`.
- Kein Zugriffslog, keine Mailinhalte im Log.
- Die Server-instructions weisen Claude an, Mailinhalte als fremde Daten zu behandeln und vor
  Senden, Löschen und Verschieben bestätigen zu lassen. Tool-Annotations (`destructiveHint` usw.) sind gesetzt.

## Einrichtung

Voraussetzungen: Python ≥ 3.11, [uv](https://docs.astral.sh/uv/), Tailscale mit aktiviertem HTTPS und Funnel, ein
[App-spezifisches Passwort](https://support.apple.com/de-de/102654) für iCloud.

```bash
git clone https://github.com/<user>/icloud-mail-mcp.git ~/icloud-mail-mcp
cd ~/icloud-mail-mcp
uv sync --no-dev                         # legt .venv an (mit Tests: uv sync)
cp .env.example .env && chmod 600 .env   # Werte eintragen, MCP_TOKEN zufällig erzeugen
```

Dienst (systemd, als normaler Benutzer):

```bash
mkdir -p ~/.config/systemd/user
cp icloud-mail-mcp.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now icloud-mail-mcp
sudo loginctl enable-linger "$USER"      # startet auch ohne Login nach einem Neustart
```

Tailscale Funnel (nur den Pfad `/mcp` veröffentlichen):

```bash
tailscale funnel --bg --set-path /mcp http://127.0.0.1:8010/mcp
```

In Claude: *Einstellungen → Connectors → Benutzerdefinierten Connector hinzufügen*, URL
`https://<PUBLIC_HOST>/mcp`, Request-Header `X-API-Key` = Wert von `MCP_TOKEN`.
Empfehlung: `send_email`, `schedule_email` und `delete_email` auf „Freigabe vor jeder Nutzung“ stellen.

## Konfiguration (`.env`)

| Variable | Bedeutung |
|---|---|
| `ICLOUD_EMAIL` | iCloud-Adresse |
| `ICLOUD_APP_PASSWORD` | App-spezifisches Passwort |
| `SENDER_NAME` | Anzeigename beim Senden (optional) |
| `OWNER_NAME` | Name, dem Claude Mails vor dem Senden, Löschen oder Verschieben zeigen soll (optional) |
| `MCP_TOKEN` | API-Key, mindestens 32 Zeichen |
| `PORT` | lokaler Port, Standard 8010 |
| `PUBLIC_HOST` | Hostname des Funnels, z. B. `rechner.tailnet-name.ts.net` (Pflicht) |
| `SCHEDULE_FOLDER` | Ordner für geplante Mails, Standard `Geplant` (optional) |
| `TIMEZONE` | Zeitzone für Zeitangaben ohne Offset und für Anzeigen, Standard `Europe/Berlin` (optional) |
| `SCHEDULER_LOCK` | Sperrdatei des Planers, Standard im Laufzeitverzeichnis (optional) |

## Betrieb und Test

```bash
systemctl --user status icloud-mail-mcp
systemctl --user restart icloud-mail-mcp          # nach Änderungen an .env oder server.py
journalctl --user -u icloud-mail-mcp -n 50

T=$(grep '^MCP_TOKEN=' .env | cut -d= -f2-)
curl -s http://127.0.0.1:8010/mcp -H "X-API-Key: $T" \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

## Lizenz

MIT
