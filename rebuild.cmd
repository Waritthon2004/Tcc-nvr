@echo off
REM Rebuild OpenNVR from local source.  Usage: rebuild [core^|detect^|all^|nginx^|official]
REM Default is "core" (app/ + server/).
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0rebuild.ps1" %*
set RC=%ERRORLEVEL%
if "%~1"=="" pause
exit /b %RC%
