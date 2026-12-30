@echo off
rem Ableton Live Setlist Builder - Windows launcher (double-click).
setlocal
cd /d "%~dp0"

set "PY=.venv\Scripts\python.exe"

if not exist "%PY%" (
  echo Erster Start: lokale Python-Umgebung ^(.venv^) wird angelegt ...
  where py >nul 2>nul
  if not errorlevel 1 (
    py -3 -m venv .venv
  ) else (
    python -m venv .venv
  )
  if errorlevel 1 (
    echo.
    echo Python 3.10 oder neuer wird benoetigt: https://www.python.org/downloads/
    pause
    exit /b 1
  )
)

"%PY%" -c "import webview" >nul 2>nul
if errorlevel 1 (
  echo Abhaengigkeiten werden installiert ^(nur beim ersten Start^) ...
  "%PY%" -m pip install -r requirements.txt
  if errorlevel 1 (
    echo.
    echo Die Installation ist fehlgeschlagen. Bitte die Fehlermeldung oben pruefen.
    pause
    exit /b 1
  )
)

"%PY%" -m ableton_live_setlist_builder
if errorlevel 1 pause
endlocal
