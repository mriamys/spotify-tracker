#!/usr/bin/env bash
set -euo pipefail

PREV_SHA="${1:-}"

echo "[deploy] Tagging current image for rollback..."
docker tag spotify-tracker:latest spotify-tracker:rollback 2>/dev/null || true

echo "[deploy] Preparing ./data volume and migrating legacy root state/cache..."
mkdir -p data
COPIED_LEGACY_STATE=0
COPIED_LEGACY_CACHE=0

if [ -f bot_state.json ] && [ ! -f data/bot_state.json ] && [ ! -f data/state.db ]; then
  cp bot_state.json data/bot_state.json
  COPIED_LEGACY_STATE=1
  echo "[deploy] Copied legacy bot_state.json -> data/bot_state.json"
fi

if [ -f .cache ] && [ ! -f data/.cache ]; then
  cp .cache data/.cache
  chmod 600 data/.cache
  COPIED_LEGACY_CACHE=1
  echo "[deploy] Copied legacy .cache -> data/.cache"
fi

if [ "$(id -u)" -eq 0 ]; then
  chown -R 1000:1000 data
  export APP_UID=1000
  export APP_GID=1000
else
  export APP_UID="$(id -u)"
  export APP_GID="$(id -g)"
fi
echo "[deploy] Using APP_UID=${APP_UID} APP_GID=${APP_GID}"

rollback() {
  echo "[deploy] ERROR: Deploy verification failed — rolling back to ${PREV_SHA:-previous state}"
  docker compose logs --tail=80 || true
  if [ -n "$PREV_SHA" ]; then
    git reset --hard "$PREV_SHA" || true
  fi
  if docker image inspect spotify-tracker:rollback >/dev/null 2>&1; then
    docker tag spotify-tracker:rollback spotify-tracker:latest
    docker compose up -d --no-build
  else
    docker compose up -d --build
  fi
  exit 1
}

echo "[deploy] Building Docker image..."
docker compose build || rollback

echo "[deploy] Starting container..."
docker compose up -d || rollback

echo "[deploy] Verifying container stays running for 20s..."
for _ in $(seq 1 10); do
  sleep 2
  STATE="$(docker inspect --format '{{.State.Status}}|{{.RestartCount}}' spotify-tracker 2>/dev/null || echo 'missing|99')"
  STATUS="${STATE%%|*}"
  RESTARTS="${STATE##*|}"
  if [ "$STATUS" != "running" ] || [ "$RESTARTS" != "0" ]; then
    echo "[deploy] Unhealthy container state: $STATE"
    rollback
  fi
done

if [ "$COPIED_LEGACY_STATE" -eq 1 ]; then
  rm -f bot_state.json
fi
if [ "$COPIED_LEGACY_CACHE" -eq 1 ]; then
  rm -f .cache
fi

if command -v curl >/dev/null 2>&1; then
  if curl -fsS --max-time 5 http://127.0.0.1:8096/healthz >/dev/null; then
    echo "[deploy] Dashboard /healthz OK on 127.0.0.1:8096"
  else
    echo "[deploy] WARNING: Dashboard /healthz did not respond on 127.0.0.1:8096"
  fi
fi

echo "[deploy] Deploy succeeded at $(git rev-parse --short HEAD)"
