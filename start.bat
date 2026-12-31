@echo off
REM Double-click this file to start Switchyard on Windows.
REM No VPS needed: it runs on this PC, Claude Code talks to localhost.
REM
REM The setup wizard is opened by server.py (--open-setup), not here:
REM this file used to open the setup URL before Python
REM had even started, so the browser raced the server and often
REM landed on a connection-refused page that needed a manual refresh
REM (and the hardcoded port was wrong for anyone who set PORT in
REM .env). server.py opens the browser only after its socket is
REM listening, at the HOST/PORT it actually bound.
cd /d "%~dp0"

if not exist ".env" copy ".env.example" ".env" >nul

echo Starting Switchyard. The setup page will open in your browser:
echo add your provider API keys there, then press Done.
echo Keep this window open while you use Claude Code.
echo.
where py >nul 2>nul
if %errorlevel%==0 (
    py server.py --open-setup %*
) else (
    python server.py --open-setup %*
)
set SWITCHYARD_RC=%errorlevel%

REM Keep the window open for double-click users so a startup error
REM stays readable, but never hang a scripted run that passed args.
if "%~1"=="" pause
exit /b %SWITCHYARD_RC%
