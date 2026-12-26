@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
title Spotify Watcher
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

set "PY="
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"
if not defined PY (
    where python >nul 2>nul
    if not errorlevel 1 set "PY=python"
)
if not defined PY (
    echo.
    echo Python not found. Install Python 3.10 or newer: https://www.python.org/downloads/
    echo During installation enable "Add python.exe to PATH".
    echo.
    pause
    exit /b 1
)

"%PY%" -c "import playwright, requests, pystray, PIL" >nul 2>nul
if errorlevel 1 (
    echo Installing dependencies...
    "%PY%" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo.
        echo Failed to install dependencies. Check your internet connection.
        pause
        exit /b 1
    )
)

"%PY%" watcher.py --start
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
    echo.
    pause
)
endlocal & exit /b %RC%
