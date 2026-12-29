@echo off
REM Double-click this (after start.bat is running) to open Claude Code
REM connected to your Switchyard with smart routing. Extra arguments are
REM passed to Claude Code: claude-code.bat -p "explain this repo"
REM
REM The launcher itself lives in server.py (--claude) so it uses the same
REM gateway key and address the server does: GATEWAY_API_KEY from .env
REM when set, otherwise .gateway_key, plus HOST/PORT from .env. Parsing
REM .env in batch would corrupt a key containing %, & or !, so this file
REM deliberately does not try.
cd /d "%~dp0"

where py >nul 2>nul
if %errorlevel%==0 (
    py server.py --claude %*
) else (
    python server.py --claude %*
)
set SWITCHYARD_RC=%errorlevel%

REM Keep the window open for double-click users, but never hang a
REM scripted run that passed arguments.
if "%~1"=="" pause
exit /b %SWITCHYARD_RC%
