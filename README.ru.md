<p align="center">
  <a href="README.md">English</a> • <b>Русский</b> • <a href="README.uk.md">Українська</a>
</p>

# Spotify Tracker

[![Python](https://img.shields.io/badge/Python-3.11-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Spotipy](https://img.shields.io/badge/Spotipy-2.25.2-1DB954?logo=spotify&logoColor=white)](https://spotipy.readthedocs.io/)
[![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)](https://docs.docker.com/compose/)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

Автоматический сервис для ежедневного отслеживания новых релизов (альбомов, синглов/EP и совместных треков) артистов из ваших подписок в Spotify и добавления их в целевой плейлист.

## Обзор

`spotify-tracker` работает в изолированном non-root Docker-контейнере по ежедневному расписанию (по умолчанию в `04:15` `Europe/Kyiv` — вне окна перевода часов `03:00` DST). Состояние хранится в отказоустойчивой базе SQLite в WAL-режиме (`data/state.db`): там фиксируются время последнего скана каждого артиста, ID просмотренных релизов и URI добавленных треков. Это исключает потерю релизов, дубликаты треков и «голодание» конца списка при лимитах Spotify `429`.

## Возможности

- **Транзакционное хранилище SQLite WAL (`state_store.py`)**: хранит таблицы `artists`, `seen_releases` и `added_tracks` в `data/state.db` с автоматической разовой миграцией из старого `bot_state.json`. Треки фиксируются после каждой пачки, поэтому обрывы, повторы после `429` и фиты двух отслеживаемых артистов не создают дублей.
- **Справедливая очередь по артистам**: вместо числового индекса используется `last_scanned_at` по каждому артисту (сначала проверяются самые давние) и сохраняемый `blocked_until` при жёстких лимитах `429`.
- **Точная фильтрация `appears_on` и сборников**: запрашивает `album`, `single` и `appears_on` раздельно (в обход бага пагинации Spotify), сохраняет исходную группу запроса даже если Spotify не вернул `album_group`, пропускает `compilation`, фильтрует `appears_on` строго по ID артиста и пагинирует альбомы длиннее 50 треков.
- **Настраиваемая политика новых подписок (`NEW_ARTIST_POLICY`)**: по умолчанию `all` — для нового артиста безопасно добавляются все его альбомы, синглы и фиты (без сборников, с возобновлением при `429`). Также доступны режимы `baseline`, `latest` и `days:<N>`.
- **Алерты и контроль состояния**: проверяет OAuth-токен без зависания на `stdin`, отправляет уведомления в Telegram и/или Webhook при отзыве токена (`invalid_grant`), жёстких `429` и сериях ошибок, обновляет `data/health.json` для Docker `HEALTHCHECK` и корректно завершается по `SIGTERM`/`SIGINT`.
- **CI/CD с проверками и откатом**: GitHub Actions запускает `ruff`, unit-тесты `pytest` и проверку Docker-образа (`tzdata` + non-root UID) перед SSH-деплоем с автооткатом при сбое.

## Режимы запуска (CLI)

```bash
python spotify_bot.py           # Демон (скан при старте при необходимости + запуск в RUN_TIME)
python spotify_bot.py --once    # Один проход сканирования и выход (0=ok, 1=error, 2=auth_error)
python spotify_bot.py --reauth  # Интерактивная OAuth-авторизация / обновление .cache
python spotify_bot.py --status  # Вывод статистики SQLite в формате JSON
```

## Настройка и запуск

### 1. Создайте приложение в Spotify Developer Dashboard

1. Откройте [Spotify Developer Dashboard](https://developer.spotify.com/dashboard) и нажмите **Create app**.
2. В **Settings → Redirect URIs** добавьте `http://127.0.0.1:8888/callback` и сохраните.
3. Скопируйте **Client ID** и **Client Secret**.

### 2. Настройте `.env`

Скопируйте `.env.example` в `.env` и заполните значения (плейлист должен принадлежать вашему аккаунту Spotify или быть совместным):

```bash
cp .env.example .env
```

Обязательные переменные: `SPOTIPY_CLIENT_ID`, `SPOTIPY_CLIENT_SECRET`, `SPOTIPY_REDIRECT_URI`, `PLAYLIST_ID`.  
Дополнительные: `SPOTIFY_MARKET` (по умолчанию `UA`, либо `none` для рынка аккаунта), `RUN_TIME` (`04:15`), `NEW_ARTIST_POLICY` (`all`), `SAFE_DELAY`, `REQUEST_DELAY`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `ALERT_WEBHOOK_URL`, `LOG_LEVEL`.

### 3. Первичная OAuth-авторизация (`.cache`)

Перед запуском в headless-контейнере получите файл `.cache` командой `--reauth`:

```bash
# Локально (в виртуальном окружении)
python -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r requirements.txt
python spotify_bot.py --reauth
```

Либо через Docker Compose:

```bash
mkdir -p data
docker compose run --rm -it spotify-tracker python spotify_bot.py --reauth
```

Откройте выведенную ссылку в браузере, нажмите «Принять» и вставьте полную ссылку из адресной строки (`http://127.0.0.1:8888/callback?code=...`) обратно в терминал (ошибка открытия самой страницы `127.0.0.1:8888` в браузере — это нормально).

### 4. Запуск через Docker Compose

```bash
mkdir -p data
docker compose up -d --build
```

Все изменяемые файлы (`state.db`, `.cache`, `health.json`) хранятся в отдельной папке `./data`, примонтированной в `/app/data`.

### 5. Автодеплой на VPS (GitHub Actions)

`.github/workflows/deploy.yml` сначала прогоняет `ci` (`ruff`, `pytest`, сборка Docker + проверка `tzdata` и non-root), затем деплоит на VPS по SSH при push в `main`.

1. На VPS склонируйте репозиторий в `/home/ubuntu/projects/spotify-tracker` (или задайте переменную репозитория `DEPLOY_PATH`), установите Docker Compose v2, создайте `.env` и выполните `--reauth` для сохранения `./data/.cache`.
2. В GitHub **Settings → Secrets and variables → Actions** добавьте секреты:
   - `SSH_HOST` — IP или домен VPS
   - `SSH_USER` — имя пользователя SSH (например, `ubuntu`)
   - `SSH_KEY` — приватный SSH-ключ

## Эксплуатация и восстановление

- **Логи:** `docker compose logs -f --tail=100`
- **Статистика базы:** `docker compose exec spotify-tracker python spotify_bot.py --status`
- **Статус здоровья:** `docker inspect --format '{{.State.Health.Status}}' spotify-tracker`
- **Восстановление при отзыве токена (`invalid_grant` / `unhealthy`):**
  ```bash
  docker compose run --rm -it spotify-tracker python spotify_bot.py --reauth
  docker compose restart spotify-tracker
  ```

## Структура проекта

```text
spotify-tracker/
├── .github/workflows/
│   └── deploy.yml          # CI (ruff, pytest, docker check) + SSH-деплой с откатом
├── tests/
│   └── test_spotify_bot.py # Unit-тесты с моками Spotify API
├── .dockerignore           # Защита образа от попадания секретов, .git и state
├── .env.example            # Шаблон конфигурации окружения
├── .gitattributes          # Единые переводы строк LF
├── .gitignore
├── Dockerfile              # Non-root образ Python 3.11-slim с tzdata и HEALTHCHECK
├── docker-compose.yml      # Конфигурация сервиса (./data, TZ=Europe/Kyiv, ротация логов, лимиты)
├── requirements.txt        # Зафиксированные зависимости
├── requirements-dev.txt    # Зависимости для тестов и линтера
├── state_store.py          # SQLite WAL, миграция с bot_state.json, атомарный health.json
├── spotify_bot.py          # Основная логика трекера, 429, алерты, планировщик и CLI
├── LICENSE                 # Лицензия Apache 2.0
├── NOTICE                  # Уведомление об авторстве
├── README.md               # Документация на английском
├── README.ru.md            # Документация на русском
└── README.uk.md            # Документация на украинском
```

## Лицензия и атрибуция

Проект распространяется под лицензией [Apache License 2.0](LICENSE) — подробности см. в файле [NOTICE](NOTICE).

Если проект оказался полезным, вы можете поставить звезду или сделать [Fork на GitHub](https://github.com/mriamys/spotify-tracker), сохранив ссылку на оригинальный репозиторий: [https://github.com/mriamys/spotify-tracker](https://github.com/mriamys/spotify-tracker).
