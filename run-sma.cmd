@echo off
setlocal
cd /d "%~dp0"
set "SMA_PYTHON=.venv\Scripts\python.exe"
if not exist "%SMA_PYTHON%" (
    echo Python environment missing. Follow the Windows setup in README.md.
    pause
    exit /b 1
)
if /i "%~1"=="--benchmark" (
    "%SMA_PYTHON%" -m sma.benchmark %2 %3 %4 %5
    exit /b
)
"%SMA_PYTHON%" app.py --open
if errorlevel 1 (
    pause
    exit /b 1
)
