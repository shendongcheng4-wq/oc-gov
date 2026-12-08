@echo off
rem oc-gov server launcher (scheduled task entry point).
rem ASCII-only on purpose: cmd.exe reads .cmd as ANSI and mangles non-ASCII bytes.
rem
rem Port/listen address come from config\local.env (OCGOV_PORT / OCGOV_HOST),
rem so nothing is duplicated here. The install script registers this file as an
rem "at startup" scheduled task running as SYSTEM.
chcp 65001 >nul
setlocal
cd /d "%~dp0..\.."

if not exist "logs" mkdir "logs"

rem Rotate the log at 10 MB so a long-running box never fills the disk.
if exist "logs\server.log" (
  for %%A in ("logs\server.log") do if %%~zA GTR 10485760 (
    if exist "logs\server.log.1" del /q "logs\server.log.1"
    move /y "logs\server.log" "logs\server.log.1" >nul
  )
)

set "PY=.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"

echo [oc-gov] starting %DATE% %TIME% >> "logs\server.log"
"%PY%" -X utf8 "app\main.py" >> "logs\server.log" 2>&1
set "RC=%ERRORLEVEL%"
echo [oc-gov] exited with code %RC% at %DATE% %TIME% >> "logs\server.log"
exit /b %RC%
