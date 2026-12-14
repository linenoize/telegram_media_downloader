@echo off
REM Single thing to run on Windows: starts the Telegram media downloader and
REM opens the Channel Cleanup dashboard in your browser. Double-click this file.
REM cd to the project root (parent of this scripts\ folder) so config.yaml resolves.
cd /d "%~dp0.."
if exist "venv\Scripts\python.exe" (
    "venv\Scripts\python.exe" "scripts\start_dashboard.py"
) else (
    python "scripts\start_dashboard.py"
)
echo.
echo Downloader stopped. Press any key to close this window.
pause >nul
