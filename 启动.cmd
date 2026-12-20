@echo off
chcp 65001 >nul
title EPISODE 404  -  Service
cd /d "%~dp0"

set "PYEXE="
for /f "delims=" %%N in ('where python 2^>nul') do if not defined PYEXE set "PYEXE=%%N"
if not defined PYEXE for /f "delims=" %%N in ('where py 2^>nul') do if not defined PYEXE set "PYEXE=%%N"
if not defined PYEXE (
  echo [ERROR] python.exe not found. Install Python 3.9+ and add it to PATH.
  pause
  exit /b 1
)

echo Starting background daemon ...
echo.
"%PYEXE%" "%~dp0_daemon.py"
echo.
echo You can CLOSE this window now - the service keeps running in background.
echo Double-click this file again to check/restart; it will not spawn duplicates.
echo.
timeout /t 5 /nobreak >nul 2>&1
if errorlevel 1 ping -n 6 127.0.0.1 >nul
