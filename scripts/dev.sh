#!/usr/bin/env bash
set -euo pipefail

# Lokal 1-kommando-start på Mac (kräver varken Docker eller PostgreSQL — använder SQLite + demoförhör)
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

echo "1/2 Bygger frontend…"
(cd web && npm install --silent && npm run build)

echo "2/2 Startar Foyen Transkriptportal på http://127.0.0.1:8040 …"
export TP_ENV=development
export TP_DEV_AUTH=1
export TP_SEED_DEMO=1
export TP_BASE_URL="http://127.0.0.1:8040"
export TP_STORAGE_DIR="$ROOT/local-data/storage"
export TP_DATABASE_URL="sqlite:///$ROOT/local-data/portal.db"
export PYTHONPATH="$ROOT/backend"

exec uv run --python 3.12 --with fastapi --with "uvicorn[standard]" --with httpx --with pydantic --with python-multipart \
  uvicorn tp_app.main:app --host 127.0.0.1 --port 8040
