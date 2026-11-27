<p align="center">
  <a href="README.md">🇬🇧 English</a> • <b>🇷🇺 Русский</b> • <a href="README.uk.md">🇺🇦 Українська</a>
</p>

# Spotify Tracker

[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Spotipy](https://img.shields.io/badge/Spotipy-2.25.2-1DB954?logo=spotify&logoColor=white)](https://spotipy.readthedocs.io/)
[![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)](https://docs.docker.com/compose/)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

Автоматический сервис для ежедневного отслеживания новых релизов (альбомов, синглов и совместных треков) артистов из ваших подписок в Spotify и их добавления в целевой плейлист.

## Обзор

`spotify-tracker` работает по ежедневному расписанию (по умолчанию в `03:00`) и проверяет обновления у всех артистов, на которых вы подписаны в Spotify. Состояние сканирования сохраняется в `bot_state.json`, что позволяет безопасно продолжать работу после перезапусков или ограничений API.

## Возможности

- **Первичное формирование базы**: при первом запуске проходит по всем подпискам и добавляет по 1 треку из последнего релиза каждого артиста, сохраняя точку отсчёта в `bot_state.json`.
- **Ежедневный мониторинг новинок**: запрашивает группы `album`, `single` и `appears_on` отдельными запросами (в обход бага пагинации Spotify при комбинировании групп) и добавляет все треки из релизов новее сохранённой даты.
- **Умная фильтрация `appears_on` и сборников**: пропускает `compilation`-релизы, а из `appears_on` отбирает только те треки, в списке исполнителей которых действительно указан отслеживаемый артист.
- **Устойчивость к лимитам (`429 Retry-After`)**: отключает длинные внутренние повторы Spotipy, выдерживает паузу `SAFE_DELAY` (`5` секунд) между артистами, ожидает при коротких `429` или сохраняет `monitoring_index` до следующего дня, если ожидание превышает 1 час.
- **Пакетное добавление и автообновление токена**: добавляет треки пачками по 50 через `playlists/{PLAYLIST_ID}/items`, автоматически обновляет токен OAuth из `.cache` и защищает от повторного запуска в те же календарные сутки.

## Использование

Сервис сразу запускает сканирование при старте (если сегодня ещё не запускался) и далее выполняет его ежедневно в `03:00` (`RUN_TIME` в `spotify_bot.py`):

```bash
python spotify_bot.py
```

Интерактивных команд нет; прогресс и ошибки выводятся в стандартный поток вывода (`PYTHONUNBUFFERED=1` в Docker).

## Стек технологий

- **Python 3.11+**
- **Spotipy (`2.25.2`)** — клиент Spotify Web API и OAuth 2.0 (`user-follow-read`, `playlist-modify-public`, `playlist-modify-private`)
- **schedule (`1.2.2`)** — планировщик ежедневных запусков
- **requests (`2.32.5`)** — HTTP-клиент
- **python-dotenv** — загрузка переменных окружения
- **Docker и Docker Compose** — контейнеризация (`TZ=Europe/Kyiv`)
- **GitHub Actions** — автоматический деплой по SSH при push в `main`

## Настройка и запуск

### 1. Переменные окружения

Скопируйте `.env.example` в `.env` и укажите данные приложения из Spotify Developer Dashboard и ID плейлиста:

```env
SPOTIPY_CLIENT_ID="ваш_spotify_client_id"
SPOTIPY_CLIENT_SECRET="ваш_spotify_client_secret"
SPOTIPY_REDIRECT_URI="http://127.0.0.1:8888/callback"
PLAYLIST_ID="id_вашего_плейлиста"
```

> **Примечание:** при первой OAuth-авторизации предварительно получите файл `.cache` локально перед запуском в headless-контейнере.

### 2. Локальный запуск

```bash
pip install -r requirements.txt
python spotify_bot.py
```

### 3. Запуск через Docker Compose

`docker-compose.yml` использует внешнюю сеть `bots-net`:

```bash
docker network create bots-net  # если сеть ещё не создана
docker compose up -d --build
```

## Структура проекта

```text
spotify-tracker/
├── .github/workflows/
│   └── deploy.yml          # Workflow SSH-деплоя при push в main
├── .env.example            # Пример конфигурации окружения
├── .gitignore
├── Dockerfile              # Образ на базе Python 3.11-slim
├── docker-compose.yml      # Описание сервиса (bots-net, TZ=Europe/Kyiv)
├── requirements.txt        # Зависимости Python
├── spotify_bot.py          # Основная логика трекера и расписания
├── LICENSE                 # Лицензия Apache 2.0
├── NOTICE                  # Уведомление об авторстве
├── README.md               # Документация на английском
├── README.ru.md            # Документация на русском
└── README.uk.md            # Документация на украинском
```

## Лицензия и атрибуция

Проект распространяется под лицензией [Apache License 2.0](LICENSE) — подробности об указании авторства см. в файле [NOTICE](NOTICE).

Если проект оказался полезным, вы можете поставить звезду или сделать [Fork на GitHub](https://github.com/mriamys/spotify-tracker), сохранив ссылку на оригинальный репозиторий: [https://github.com/mriamys/spotify-tracker](https://github.com/mriamys/spotify-tracker).
