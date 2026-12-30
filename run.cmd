@echo off
setlocal
set "ROOT=%~dp0"
if exist "%ROOT%runtime\pythonw.exe" (
  start "" "%ROOT%runtime\pythonw.exe" -X utf8 "%ROOT%core\daemon.py"
) else (
  echo python runtime not found: %ROOT%runtime
  pause
)
