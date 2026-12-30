#!/bin/bash
# Baut "Ableton Live Setlist Builder.app" (macOS, arm64) inklusive ZIP und DMG.
set -euo pipefail
cd "$(dirname "$0")"

APP_NAME="Ableton Live Setlist Builder"
VERSION="${VERSION:-1.0.0}"
export APP_VERSION="$VERSION"
ARCH="$(uname -m)"
PY=".venv/bin/python3"

if ! command -v python3 >/dev/null 2>&1; then
  echo "Python 3 wird benötigt: https://www.python.org/downloads/"
  exit 1
fi

if ! "$PY" -c "import sys" >/dev/null 2>&1; then
  python3 -m venv --clear .venv
fi

if ! "$PY" -c "import webview, PyInstaller" >/dev/null 2>&1; then
  echo "Installiere Build-Abhängigkeiten (einmalig) …"
  "$PY" -m pip install --upgrade pip >/dev/null
  "$PY" -m pip install -r requirements.txt pyinstaller
fi

echo "Baue ${APP_NAME}.app …"
"$PY" -m PyInstaller --clean --noconfirm packaging/AbletonLiveSetlistBuilder.spec

APP="dist/${APP_NAME}.app"
if [ ! -d "$APP" ]; then
  echo "Build fehlgeschlagen: $APP fehlt."
  exit 1
fi

echo "Prüfe Signatur …"
codesign --verify --deep --strict "$APP"

ZIP="dist/Ableton-Live-Setlist-Builder-${VERSION}-macOS-${ARCH}.zip"
DMG="dist/Ableton-Live-Setlist-Builder-${VERSION}-macOS-${ARCH}.dmg"
rm -f "$ZIP" "$DMG"

echo "Erstelle ZIP …"
ditto -c -k --keepParent "$APP" "$ZIP"

echo "Erstelle DMG …"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT
cp -R "$APP" "$STAGE/"
ln -s /Applications "$STAGE/Applications"
hdiutil create -volname "$APP_NAME" -srcfolder "$STAGE" -ov -format UDZO "$DMG" >/dev/null

# PyInstaller legt zusätzlich den unverpackten COLLECT-Ordner ab; die .app ist eigenständig.
rm -rf "dist/${APP_NAME}"

echo
echo "Fertig:"
echo "  $APP"
echo "  $ZIP"
echo "  $DMG"
