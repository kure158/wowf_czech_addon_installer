@echo off
cd /d "%~dp0"
where py >nul 2>nul
if errorlevel 1 (
    python installer.py
) else (
    py -3 installer.py
)
if errorlevel 1 pause
