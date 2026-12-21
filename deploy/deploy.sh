#!/usr/bin/env bash
set -euo pipefail

# Enkel, säker driftsättning på Foyen-servern (rör aldrig befintlig foynet.se-container)
APP_DIR="${APP_DIR:-/opt/transcription-portal}"
cd "$APP_DIR"

if [ ! -f .env ]; then
  echo "FEL: $APP_DIR/.env saknas. Kopiera deploy/.env.example och fyll i hemligheter (chmod 600)." >&2
  exit 1
fi

docker compose pull
docker compose up -d --remove-orphans
sleep 3
curl -fsS http://127.0.0.1:8040/healthz
echo ""
echo "Deploy klar!"
