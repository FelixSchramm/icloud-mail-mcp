# Test-Suite, uv und PEP 8

> **Status: umgesetzt (2026-11-28).** 127 Tests grün, 1 xfail
> (`test_move_email`: `_uid_move` findet nach MOVE keine COPYUID-Daten,
> `neue_uid` fehlt deshalb – offener Bug). ruff, black und pycodestyle
> (79 Zeichen) ohne Befund. AST von `server.py` ohne Docstrings
> unverändert.

Datum: 2026-11-28 · Branch: `test-suite-uv-pep8`

## Ziel

1. Paketverwaltung auf **uv** umstellen (`pyproject.toml`, `uv.lock`).
2. **Test-Suite** mit pytest, ohne Zugriff auf das echte iCloud.
3. `server.py` **strikt PEP 8** (79 Zeichen), formatiert mit **black**,
   geprüft mit **ruff**, Docstrings im **reST-Format**
   (`:param name:` / `:return:`) für jede Funktion.

## Entscheidungen

- Zeilenlänge 79 (black und ruff).
- ruff-Regeln `E, F, W, I, D`, ignoriert `D203`, `D213`
  (wie in swiss-jobs-monitor).
- Docstrings reST. ruff prüft fehlende `:param:` nicht (D417 kennt nur
  Google/NumPy) – deshalb prüft ein eigener Test, dass jeder Parameter
  dokumentiert ist.
- Deutsche Tool-Beschreibungen bleiben (Claude liest sie); neue
  Docstrings auf Englisch.
- Kein Integrationstest gegen echtes iCloud.
- Laufzeit-Versionen bleiben gepinnt wie in `requirements.txt`.
- systemd-Dienst bleibt unverändert (`.venv/bin/python server.py`).

## Schritte

1. uv: `pyproject.toml` mit Abhängigkeiten und Gruppe `dev`
   (pytest, pytest-cov, black, ruff), `uv lock`, `uv sync`,
   `requirements.txt` entfernen, README anpassen. Dienst neu starten.
2. Tests:
   - `tests/conftest.py` – Umgebungsvariablen, Fake-Postfach, Fake-SMTP
   - `tests/test_helpers.py` – reine Hilfsfunktionen
   - `tests/test_tools.py` – Tools über `mcp.Client(server.mcp)`,
     Annotations, Argumentprüfung
   - `tests/test_safety.py` – nichts als gelesen markieren, `permanent`
     nur im Papierkorb, kein nacktes EXPUNGE, kein Bcc in der Kopie,
     verständliche Fehlermeldungen
   - `tests/test_auth.py` – `ApiKeyMiddleware`, `build_app`
   - `tests/test_docstrings.py` – jede Funktion hat einen Docstring mit
     allen Parametern
3. PEP 8: black, Zeilen umbrechen, reST-Docstrings ergänzen. Tests müssen
   vorher und nachher grün sein.

Ein Commit pro Schritt. Push nur auf Anweisung.

## Ausführen

```bash
uv sync
uv run pytest
uv run black --check .
uv run ruff check .
```
