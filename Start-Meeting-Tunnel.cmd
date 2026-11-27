@echo off
setlocal
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
cd /d "%~dp0" || exit /b 1
title AI Meeting Agent
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" scripts\launch.py --setup-only
) else (
    where py >nul 2>nul
    if errorlevel 1 (
        python scripts\launch.py --setup-only
    ) else (
        py -3 scripts\launch.py --setup-only
    )
)
if errorlevel 1 (
    pause
    exit /b 1
)
".venv\Scripts\python.exe" -m scripts.meeting_tunnel --dashboard
if errorlevel 1 (
    pause
    exit /b 1
)
endlocal
