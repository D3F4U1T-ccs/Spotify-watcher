@echo off
chcp 65001 >nul
setlocal EnableDelayedExpansion
cd /d "%~dp0"
title SpotySync - uninstall
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

set "PY="
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"
if not defined PY (
    where python >nul 2>nul
    if not errorlevel 1 set "PY=python"
)

set "DONE="
if defined PY (
    "%PY%" -c "import app, spotdown" >nul 2>nul
    if not errorlevel 1 (
        "%PY%" watcher.py --uninstall
        if not errorlevel 1 set "DONE=1"
    )
)

if not defined DONE (
    echo Python environment is not available - stopping the app and removing autostart directly...
    set "TPID="
    if exist "watcher.lock" set /p TPID=<"watcher.lock"
    if defined TPID taskkill /PID !TPID! /T /F >nul 2>nul
    set "WPID="
    if exist "worker.lock" set /p WPID=<"worker.lock"
    if defined WPID taskkill /PID !WPID! /T /F >nul 2>nul
    del /q "watcher.lock" "worker.lock" "browser.lock" >nul 2>nul
    set "FOUND="
    reg query "HKCU\Software\Microsoft\Windows\CurrentVersion\Run" /v SpotySync >nul 2>nul && set "FOUND=1"
    reg query "HKCU\Software\Microsoft\Windows\CurrentVersion\Run" /v SpotifyWatcher >nul 2>nul && set "FOUND=1"
    reg delete "HKCU\Software\Microsoft\Windows\CurrentVersion\Run" /v SpotySync /f >nul 2>nul
    reg delete "HKCU\Software\Microsoft\Windows\CurrentVersion\Run" /v SpotifyWatcher /f >nul 2>nul
    if defined FOUND (
        echo Autostart entry removed.
    ) else (
        echo Autostart entry was not found.
    )
    reg delete "HKCU\Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run" /v SpotySync /f >nul 2>nul
    reg delete "HKCU\Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run" /v SpotifyWatcher /f >nul 2>nul
)
echo.
pause
endlocal
