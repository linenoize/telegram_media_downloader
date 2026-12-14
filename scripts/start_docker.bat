@echo off
REM Single thing to run on Windows: starts the Telegram media downloader in Docker and
REM opens its page in your browser. Double-click this file.
REM cd to the project root (parent of this scripts\ folder) so config.yaml resolves.
cd /d "%~dp0.."
if exist "venv\Scripts\python.exe" (
    "venv\Scripts\python.exe" "scripts\start_docker.py"
) else (
    python "scripts\start_docker.py"
)
echo.
echo Press any key to close this window.
pause >nul
