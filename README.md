<p align="center">
  <b>English</b> • <a href="README.ru.md">Русский</a> • <a href="README.uk.md">Українська</a>
</p>

# Spotify Tracker

[![Python](https://img.shields.io/badge/Python-3.11-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Spotipy](https://img.shields.io/badge/Spotipy-2.25.2-1DB954?logo=spotify&logoColor=white)](https://spotipy.readthedocs.io/)
[![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)](https://docs.docker.com/compose/)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

Automated service that monitors all artists you follow on Spotify for new releases (albums, singles/EPs, and credited guest features) and appends them to a target Spotify playlist once per day.

## Overview

`spotify-tracker` runs inside a hardened, non-root Docker container on a daily schedule (default `04:15` `Europe/Kyiv`, outside Ukraine's `03:00` DST transition window). State is persisted in a crash-safe SQLite WAL ledger (`data/state.db`) that tracks per-artist scan timestamps, seen release IDs, and added track URIs — guaranteeing fair-share resumption across restarts or Spotify `429` rate limits without duplicate tracks or missed releases.

## Features

- **Crash-Safe SQLite WAL Ledger (`state_store.py`)**: Persists `artists`, `seen_releases`, and `added_tracks` in `data/state.db` with automatic one-time migration from legacy `bot_state.json`. Tracks are committed chunk-by-chunk so mid-run restarts, `429` retries, and multi-artist collaborations never duplicate tracks.
- **Fair-Share Per-Artist Queue**: Replaces positional list indices with per-artist `last_scanned_at` timestamps (oldest-scanned first) and persisted `blocked_until` cooldowns, preventing tail-artist starvation across multi-day rate-limit windows.
- **Accurate `appears_on` & Compilation Filtering**: Queries `album`, `single`, and `appears_on` separately (avoiding Spotify's combined-group pagination bug), preserves the authoritative source group even when Spotify omits `album_group`, skips `compilation` releases, filters `appears_on` tracks strictly by artist ID, and paginates albums past 50 tracks.
- **Configurable New-Artist Policy (`NEW_ARTIST_POLICY`)**: Defaults to `all` (fetches all non-compilation albums, singles, and credited features for newly followed artists, resumable across `429`s). Also supports `baseline`, `latest`, and `days:<N>`.
- **Active Failure Alerting & Health Checks**: Validates OAuth tokens without hanging on `stdin`, sends deduplicated Telegram and/or webhook alerts on OAuth revocation (`invalid_grant`), hard `429` stops, or repeated errors, updates atomic `data/health.json` wired to Docker `HEALTHCHECK`, and handles `SIGTERM`/`SIGINT` cleanly.
- **CI/CD Gate & Rollback**: GitHub Actions runs Ruff linting, mocked unit tests (`pytest`), and Docker image verification (`tzdata` + non-root UID) before deploying over SSH with automatic rollback on container failure.

## Usage & CLI Modes

```bash
python spotify_bot.py           # Run daemon (startup scan if due + daily schedule at RUN_TIME)
python spotify_bot.py --once    # Run one scan cycle and exit (0=ok, 1=error, 2=auth_error)
python spotify_bot.py --reauth  # Interactive Spotify OAuth setup / token refresh into .cache
python spotify_bot.py --status  # Print SQLite state statistics as JSON
```

## Setup & Deployment

### 1. Create a Spotify Developer App

1. Open the [Spotify Developer Dashboard](https://developer.spotify.com/dashboard) and click **Create app**.
2. In **Settings → Redirect URIs**, add `http://127.0.0.1:8888/callback` and save.
3. Copy your **Client ID** and **Client Secret**.

### 2. Configure `.env`

Copy `.env.example` to `.env` and fill in your credentials (the target playlist must be owned by or collaborative with your Spotify account):

```bash
cp .env.example .env
```

Required variables: `SPOTIPY_CLIENT_ID`, `SPOTIPY_CLIENT_SECRET`, `SPOTIPY_REDIRECT_URI`, `PLAYLIST_ID`.  
Optional variables: `SPOTIFY_MARKET` (default `UA`, or `none` to use account market), `RUN_TIME` (default `04:15`), `NEW_ARTIST_POLICY` (default `all`), `SAFE_DELAY`, `REQUEST_DELAY`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `ALERT_WEBHOOK_URL`, `LOG_LEVEL`.

### 3. Bootstrap Spotify OAuth (`.cache`)

Because Spotify requires interactive user consent for `user-follow-read` and playlist writes, generate `.cache` once before starting the headless container:

```bash
# Local (using venv)
python -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r requirements.txt
python spotify_bot.py --reauth
```

Or directly via Docker Compose:

```bash
mkdir -p data
docker compose run --rm -it spotify-tracker python spotify_bot.py --reauth
```

Open the printed Spotify URL in your browser, approve access, and paste the full redirected `http://127.0.0.1:8888/callback?code=...` URL from your browser address bar back into the terminal (the browser page itself failing to connect to `127.0.0.1:8888` is expected).

### 4. Run with Docker Compose

```bash
mkdir -p data
docker compose up -d --build
```

All mutable runtime files (`state.db`, `.cache`, `health.json`) live inside `./data` mounted to `/app/data`.

### 5. Automated VPS Deployment (GitHub Actions)

`.github/workflows/deploy.yml` runs `ci` (`ruff`, `pytest`, Docker build + `tzdata`/UID check) and then deploys to your VPS via SSH on pushes to `main`.

1. On the VPS, clone the repository into `/home/ubuntu/projects/spotify-tracker` (or set repository variable `DEPLOY_PATH`), install Docker Compose v2, create `.env`, and run `--reauth` to place `.cache` in `./data/.cache`.
2. In GitHub **Settings → Secrets and variables → Actions**, add secrets:
   - `SSH_HOST` — VPS IP or hostname
   - `SSH_USER` — SSH username (e.g. `ubuntu`)
   - `SSH_KEY` — Private SSH key

## Operational Runbook

- **Inspect logs:** `docker compose logs -f --tail=100`
- **Check state statistics:** `docker compose exec spotify-tracker python spotify_bot.py --status`
- **Check container health:** `docker inspect --format '{{.State.Health.Status}}' spotify-tracker`
- **Recover from revoked OAuth token (`invalid_grant` / `unhealthy`):**
  ```bash
  docker compose run --rm -it spotify-tracker python spotify_bot.py --reauth
  docker compose restart spotify-tracker
  ```

## Tech Stack

- **Python 3.11** (`python:3.11.11-slim-bookworm` + `tzdata`, non-root user)
- **SQLite 3 (WAL mode)** — Built-in transactional persistence (`state_store.py`)
- **Spotipy (`2.25.2`)** & **requests (`2.32.5`)** — Spotify Web API client & alerting
- **schedule (`1.2.2`)** & **python-dotenv (`1.0.1`)** — Daily scheduling & config loading
- **pytest** & **ruff** — Unit test suite & linting in CI

## Project Structure

```text
spotify-tracker/
├── .github/workflows/
│   └── deploy.yml          # CI (ruff, pytest, docker check) + SSH deploy with rollback
├── tests/
│   └── test_spotify_bot.py # Mocked unit test suite (zero live API calls)
├── .dockerignore           # Keeps secrets/state/git out of Docker build layers
├── .env.example            # Environment configuration template
├── .gitattributes          # Enforces LF line endings
├── .gitignore
├── Dockerfile              # Deterministic non-root Python 3.11-slim image with tzdata & HEALTHCHECK
├── docker-compose.yml      # Service definition (./data volume, TZ=Europe/Kyiv, log rotation, limits)
├── requirements.txt        # Pinned runtime dependencies
├── requirements-dev.txt    # Pinned test/lint dependencies
├── state_store.py          # SQLite WAL ledger, legacy JSON migration, atomic health writer
├── spotify_bot.py          # Tracker, rate-limit engine, alerting, scheduler & CLI
├── LICENSE                 # Apache License 2.0
├── NOTICE                  # Attribution notice
├── README.md               # English documentation
├── README.ru.md            # Russian documentation
└── README.uk.md            # Ukrainian documentation
```

## License & Attribution

This project is licensed under the [Apache License 2.0](LICENSE) — see the [NOTICE](NOTICE) file for attribution details.

If you find this project useful, please consider starring or [forking it on GitHub](https://github.com/mriamys/spotify-tracker) and keeping attribution to the original repository: [https://github.com/mriamys/spotify-tracker](https://github.com/mriamys/spotify-tracker).
