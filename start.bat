@echo off
REM Double-click this file to start Rajesh AI Router on Windows.
REM No VPS needed: it runs on this PC, Claude Code talks to localhost.
cd /d "%~dp0"

if not exist ".env" copy ".env.example" ".env" >nul

echo Starting Rajesh AI Router on http://127.0.0.1:8787
echo The setup page will open in your browser: add your provider API keys there,
echo then press Done. Keep this window open while you use Claude Code.
start "" http://127.0.0.1:8787/setup
echo.
where py >nul 2>nul
if %errorlevel%==0 (
    py server.py
) else (
    python server.py
)
pause
