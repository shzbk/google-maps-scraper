@echo off
REM Double-click to launch. Resolves Python via the standard 'py' launcher
REM (installed with Python on Windows) and falls back to plain 'python'.
setlocal
cd /d "%~dp0"

where py >nul 2>&1
if %errorlevel%==0 (
    py -3 run_app.py
    goto :eof
)

where python >nul 2>&1
if %errorlevel%==0 (
    python run_app.py
    goto :eof
)

echo Python is not installed or not on PATH.
echo Install Python 3.10+ from https://www.python.org/downloads/ and re-run.
pause
