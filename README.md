<p align="center">
  <b>🇬🇧 English</b> • <a href="README.ru.md">🇷🇺 Русский</a> • <a href="README.uk.md">🇺🇦 Українська</a>
</p>

# Spotify Tracker

[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Spotipy](https://img.shields.io/badge/Spotipy-2.25.2-1DB954?logo=spotify&logoColor=white)](https://spotipy.readthedocs.io/)
[![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)](https://docs.docker.com/compose/)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

Automated service that monitors all artists you follow on Spotify for new releases (albums, singles, and featured tracks) and adds them straight to your target playlist once per day.

## Overview

`spotify-tracker` runs on a daily schedule (default `03:00` local/container time) and tracks release updates for every artist in your Spotify followed-artists list. State is persisted locally in `bot_state.json`, allowing safe resumption across restarts or Spotify API rate limits.

## Features

- **Initial Baseline Scan**: On the first run, iterates through all followed artists and adds one track from each artist's latest release to establish a per-artist baseline date in `bot_state.json`.
- **Daily New-Release Monitoring**: Checks `album`, `single`, and `appears_on` release groups separately (avoiding Spotify's combined-group pagination bug) and adds all tracks from releases newer than the recorded date.
- **Smart `appears_on` & Compilation Filtering**: Skips `compilation` releases and filters `appears_on` releases to include only tracks where the followed artist actually appears in the track credits.
- **Rate-Limit Resilience (`429 Retry-After`)**: Disables Spotipy's long internal sleeps, enforces a configurable `SAFE_DELAY` (`5` seconds) between artists, sleeps and retries on short `429` responses, or checkpoints `monitoring_index` and defers to the next day when `Retry-After` exceeds 1 hour.
- **Batch Playlist Updates & Token Auto-Refresh**: Adds tracks in chunks of 50 via `playlists/{PLAYLIST_ID}/items`, refreshes OAuth access tokens via Spotipy `CacheFileHandler` (`.cache`), and guards against duplicate runs on the same calendar day.

## Usage

The service starts automatically on launch (running an immediate scan if not yet executed today) and schedules subsequent runs daily at `03:00` (`RUN_TIME` in `spotify_bot.py`):

```bash
python spotify_bot.py
```

There are no interactive commands; progress and errors are logged to standard output (`PYTHONUNBUFFERED=1` in Docker).

## Tech Stack

- **Python 3.11+**
- **Spotipy (`2.25.2`)** — Spotify Web API & OAuth 2.0 client (`user-follow-read`, `playlist-modify-public`, `playlist-modify-private`)
- **schedule (`1.2.2`)** — Daily job scheduling
- **requests (`2.32.5`)** — HTTP transport
- **python-dotenv** — Environment variable loading
- **Docker & Docker Compose** — Containerized deployment (`TZ=Europe/Kyiv`)
- **GitHub Actions** — Automated SSH deployment on push to `main`

## Setup & Deployment

### 1. Environment Variables

Copy `.env.example` to `.env` and fill in your Spotify Developer Dashboard credentials and target playlist ID:

```env
SPOTIPY_CLIENT_ID="your_spotify_client_id"
SPOTIPY_CLIENT_SECRET="your_spotify_client_secret"
SPOTIPY_REDIRECT_URI="http://127.0.0.1:8888/callback"
PLAYLIST_ID="your_spotify_playlist_id"
```

> **Note:** On the first OAuth authorization, ensure a valid `.cache` file is generated via Spotipy OAuth (e.g., locally before deploying to a headless container).

### 2. Local Run

```bash
pip install -r requirements.txt
python spotify_bot.py
```

### 3. Docker Compose Deployment

`docker-compose.yml` attaches to an external Docker network named `bots-net`:

```bash
docker network create bots-net  # if it does not exist yet
docker compose up -d --build
```

## Project Structure

```text
spotify-tracker/
├── .github/workflows/
│   └── deploy.yml          # SSH deployment workflow on push to main
├── .env.example            # Sample environment configuration
├── .gitignore
├── Dockerfile              # Python 3.11-slim container image
├── docker-compose.yml      # Service definition (bots-net, TZ=Europe/Kyiv)
├── requirements.txt        # Python dependencies
├── spotify_bot.py          # Main tracker & scheduler logic
├── LICENSE                 # Apache License 2.0
├── NOTICE                  # Attribution notice
├── README.md               # English documentation
├── README.ru.md            # Russian documentation
└── README.uk.md            # Ukrainian documentation
```

## License & Attribution

This project is licensed under the [Apache License 2.0](LICENSE) — see the [NOTICE](NOTICE) file for attribution details.

If you find this project useful, please consider starring or [forking it on GitHub](https://github.com/mriamys/spotify-tracker) and keeping attribution to the original repository: [https://github.com/mriamys/spotify-tracker](https://github.com/mriamys/spotify-tracker).
