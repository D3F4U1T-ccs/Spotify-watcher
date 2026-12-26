@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
title Spotify Watcher - install
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

where python >nul 2>nul
if errorlevel 1 (
    echo Python not found. Install Python 3.10 or newer: https://www.python.org/downloads/
    echo During installation enable "Add python.exe to PATH".
    pause
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    echo Creating virtual environment .venv ...
    python -m venv .venv
    if errorlevel 1 (
        echo Failed to create virtual environment.
        pause
        exit /b 1
    )
)

echo Installing Python packages ...
".venv\Scripts\python.exe" -m pip install --upgrade pip
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 (
    echo Failed to install packages.
    pause
    exit /b 1
)

set "CHROME="
if exist "%ProgramFiles%\Google\Chrome\Application\chrome.exe" set "CHROME=1"
if exist "%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe" set "CHROME=1"
if exist "%LocalAppData%\Google\Chrome\Application\chrome.exe" set "CHROME=1"
if defined CHROME (
    echo Google Chrome found - skipping Chromium download.
) else (
    echo Installing Playwright Chromium ^(Google Chrome is not installed^) ...
    ".venv\Scripts\python.exe" -m playwright install chromium
)

echo.
".venv\Scripts\python.exe" watcher.py --install-autostart
if errorlevel 1 (
    echo.
    echo Failed to enable autostart.
    pause
    exit /b 1
)

echo.
echo Done. Spotify Watcher will start automatically when you sign in to Windows.
echo To start it right now, run the launch script from this folder.
echo To choose playlists, run the "change songs" script from this folder.
echo.
pause
endlocal & exit /b 0
