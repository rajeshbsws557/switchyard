@echo off
REM Double-click this (after start.bat is running) to open Claude Code
REM connected to your Rajesh AI Router with smart routing.
cd /d "%~dp0"

if not exist ".gateway_key" (
    echo Gateway key not found. Run start.bat once first, it auto-generates the key.
    pause
    exit /b
)

set /p GATEWAY_KEY=<.gateway_key
set ANTHROPIC_BASE_URL=http://127.0.0.1:8787
REM Clear any ANTHROPIC_API_KEY inherited from Windows/user settings:
REM Claude Code warns and may use the wrong credential if both are set.
set ANTHROPIC_API_KEY=
set ANTHROPIC_AUTH_TOKEN=%GATEWAY_KEY%
set ANTHROPIC_MODEL=auto
set ANTHROPIC_SMALL_FAST_MODEL=auto
REM Register "auto" as a custom model so Claude Code accepts it.
set ANTHROPIC_CUSTOM_MODEL_OPTION=auto
set ANTHROPIC_CUSTOM_MODEL_OPTION_NAME=Smart routing (auto)
set ANTHROPIC_CUSTOM_MODEL_OPTION_DESCRIPTION=Rajesh AI Router fallback chain

claude %*
pause
