@echo off
setlocal
cd /d "%~dp0"
set "PY="
if exist "%~dp0runtime\python.exe" set "PY=%~dp0runtime\python.exe"
if not defined PY (
  for %%P in (python.exe) do set "PY=%%~$PATH:P"
)
if not defined PY (
  echo Python not found. Install Python 3.12 first.
  pause
  exit /b 1
)
"%PY%" -X utf8 "%~dp0install.py" %*
pause
