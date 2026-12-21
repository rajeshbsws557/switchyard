#!/usr/bin/env bash
# Start Rajesh AI Router on Linux/macOS. No VPS needed.
cd "$(dirname "$0")"
if [ ! -f .env ]; then
  cp .env.example .env
  echo "Created .env — put your provider API keys in it, then run ./start.sh again."
  exit 0
fi
echo "Starting Rajesh AI Router on http://127.0.0.1:8787 (Ctrl+C to stop)"
exec python3 server.py
