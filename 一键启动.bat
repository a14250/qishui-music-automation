@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Qishui Music Automation Console

rem use the bundled platform-tools first, avoid old adb server conflicts
set "PATH=%~dp0platform-tools;%~dp0;%PATH%"

if not exist "%~dp0.venv\Scripts\python.exe" goto nopy

echo ========================================
echo   Qishui Automation Console
echo ========================================
echo.
"%~dp0.venv\Scripts\python.exe" launcher.py %*
if errorlevel 1 goto failed
goto end

:nopy
echo [ERROR] .venv not found. Run: python -m venv .venv ^&^& .venv\Scripts\pip install -r requirements.txt
pause
goto end

:failed
echo.
echo Console exited with an error, see the message above.
pause

:end
