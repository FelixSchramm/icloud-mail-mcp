# Entwürfe und geplanter Versand

> **Status: umgesetzt (2026-12-12).** Issues #1 und #2, PR #3 mit
> eingearbeitetem Review. 229 Tests grün, ruff, black und pycodestyle
> (79 Zeichen) ohne Befund.

Datum: 2026-12-12 · Branch: `feature/entwurf-und-geplanter-versand`

## Ziel

1. Mails als **Entwurf** in „Drafts“ ablegen, ohne sie zu senden
   (`create_draft`).
2. Mails **zeitgesteuert** versenden, ohne dass Claude zu diesem Zeitpunkt
   aktiv ist (`schedule_email`, `list_scheduled`, `cancel_scheduled`).

## Entscheidungen

- Nachrichtenaufbau aus `send_email` in `_build_message` ausgelagert,
  Versand plus Kopie in „Sent Messages“ in `_deliver`. `send_email`
  verhält sich unverändert.
- Entwurfsordner über SPECIAL-USE `\Drafts`, sonst Name `Drafts`
  (iCloud meldet für „Drafts“ kein Flag).
- Geplante Mails liegen im **Postfach** (Ordner `Geplant`, Header
  `X-Scheduled-At` in UTC), nicht auf dem Pi. Übersteht Neustarts und ist
  in Apple Mail sichtbar und dort abbrechbar.
- Zeitangaben ohne Offset gelten in `TIMEZONE` (Standard Europe/Berlin);
  höchstens 90 Tage im Voraus.
- **Höchstens einmal senden:** vor SMTP `\Flagged` setzen, nach Erfolg per
  `UID STORE \Deleted` + `UID EXPUNGE` entfernen. Bleibt eine Mail nach
  einem Absturz markiert liegen, wird sie nicht erneut gesendet. Nur
  Systemflags, keine eigenen Keywords (iCloud-Unterstützung unklar).
- SMTP-Fehler: Mail mit `X-Schedule-Attempts` und `X-Schedule-Retry-At`
  neu ablegen, Versuch nach 10 Minuten; nach 5 Fehlversuchen markiert
  liegen lassen.
- Vor dem Versand werden die Planungs-Header entfernt und `Date` auf die
  Versandzeit gesetzt.
- `cancel_scheduled` verschiebt in „Drafts“ statt zu löschen.
- Der Planer ist ein Daemon-Thread, gestartet in `__main__` (nicht in
  `build_app`, damit Tests keinen Thread starten).

## Tests

- `tests/test_drafts_schedule.py`: Entwurf, Zeitumrechnung inkl.
  Sommerzeit, Planen, Auflisten, Abbrechen, Versand genau einmal,
  Warten auf den Zeitpunkt, markierte Mails, Wiederholung nach Fehler,
  Aufgeben nach dem Limit, kein Doppelversand nach Absturz, Planer-Thread.
- Fake-Postfach: `APPEND` legt Nachrichten wirklich ab und meldet
  APPENDUID, `STORE` ändert Flags, Ordner „Drafts“ vorhanden. Fake-SMTP
  speichert eine Kopie der Nachricht zum Sendezeitpunkt.

## Betrieb

Nach dem Merge auf dem Pi:

```bash
cd ~/icloud-mail-mcp && git pull && uv sync --no-dev
systemctl --user restart icloud-mail-mcp
journalctl --user -u icloud-mail-mcp -n 20   # "Planer gestartet"
```

In Claude `schedule_email` wie `send_email` auf „Freigabe vor jeder
Nutzung“ stellen.

## Review (PR #3) und Nacharbeiten

Ein unabhängiges Review fand vor dem Merge folgende Punkte, alle umgesetzt:

1. **Doppelversand möglich** bei Verbindungsabbruch nach DATA oder Fehler bei
   QUIT. Jetzt: nur sichere Fehler (Verbindung, STARTTLS, Login,
   `SMTPSenderRefused`, `SMTPRecipientsRefused`, `SMTPDataError`) werden
   wiederholt; alles andere ist `DeliveryUncertain` und bleibt markiert
   liegen. QUIT-Fehler werden ignoriert. `send_email` meldet „Versand
   unklar“.
2. **`\Deleted`-Mails** wurden noch gesendet. Jetzt übersprungen und nicht
   gelistet.
3. und 9. **Jede Mail in „Geplant“ wurde gesendet.** Jetzt HMAC-Signatur aus
   `schedule_email` plus Absender = eigenes Konto; `move_email` nach
   „Geplant“ gesperrt; `cancel_scheduled` legt eine bereinigte Kopie mit
   `\Draft` an.
4. **Ordnername** wird überall ohne Groß-/Kleinschreibung gesucht.
5. Planer wird beim Stoppen des Dienstes beendet (`stop.set()`, `join`).
6. Hinweis-Mail in INBOX bei Aufgeben, unklarem Versand, fehlender
   Signatur und Überfälligkeit; scheitert das erneute Ablegen, wird das
   Original wieder freigegeben.
7. `schedule_email` ohne Planer-Sperre.
8. Zeit: Uhrzeit Pflicht, Zeiten in der Sommerzeit-Lücke abgelehnt,
   Anzeige zusätzlich in der angegebenen Zeitzone, mehr als 24 h
   überfällige Mails werden angehalten.
10. Sperrdatei gegen zwei Planer, Login-Backoff 5 bis 30 Minuten.
11. Tests für alle Punkte; Fake-SMTP über `sendmail`, Fake-APPEND in
    fehlende Ordner schlägt fehl wie bei iCloud.
12. Altfehler behoben: Zeilen mit „From “ wurden zu „>From “ (jetzt
    `sendmail` mit `email.policy.SMTP`); `uv.lock` auf 1.4.0.
