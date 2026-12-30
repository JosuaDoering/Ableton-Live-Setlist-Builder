#!/bin/bash
# Ableton Live Setlist Builder – macOS launcher (double-click in Finder).
set -u
cd "$(dirname "$0")" || exit 1

if ! command -v python3 >/dev/null 2>&1; then
  echo "Python 3 wurde nicht gefunden. Bitte Python 3.10 oder neuer installieren:"
  echo "  https://www.python.org/downloads/"
  read -r -p "Zum Schließen Enter drücken …" _
  exit 1
fi

PY=".venv/bin/python3"

# A moved folder leaves a dangling interpreter symlink behind – recreate then.
if ! "$PY" -c "import sys" >/dev/null 2>&1; then
  echo "Erster Start: lokale Python-Umgebung (.venv) wird angelegt …"
  if ! python3 -m venv --clear .venv; then
    echo
    echo "Die Python-Umgebung konnte nicht angelegt werden."
    read -r -p "Zum Schließen Enter drücken …" _
    exit 1
  fi
fi

if ! "$PY" -c "import webview" >/dev/null 2>&1; then
  echo "Abhängigkeiten werden installiert (nur beim ersten Start, ca. 1 Minute) …"
  "$PY" -m pip install --upgrade pip >/dev/null 2>&1 || true
  if ! "$PY" -m pip install -r requirements.txt; then
    echo
    echo "Die Installation ist fehlgeschlagen. Bitte die Fehlermeldung oben prüfen."
    read -r -p "Zum Schließen Enter drücken …" _
    exit 1
  fi
fi

exec "$PY" -m ableton_live_setlist_builder
