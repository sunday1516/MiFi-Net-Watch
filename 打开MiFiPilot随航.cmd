@echo off
setlocal
set "DIR=%~dp0"
set "PYW="
where pyw >nul 2>nul && set "PYW=pyw -3"
if not defined PYW (
  where pythonw >nul 2>nul && set "PYW=pythonw"
)
if not defined PYW (
  echo Python not found. Run install.ps1 first, or install Python 3.9+ from https://www.python.org/downloads/
  pause
  exit /b 1
)
start "" %PYW% "%DIR%tray.py"
start "" %PYW% "%DIR%watch_ui.py" --managed
