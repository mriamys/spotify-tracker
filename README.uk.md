<p align="center">
  <a href="README.md">🇬🇧 English</a> • <a href="README.ru.md">🇷🇺 Русский</a> • <b>🇺🇦 Українська</b>
</p>

# Spotify Tracker

[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Spotipy](https://img.shields.io/badge/Spotipy-2.25.2-1DB954?logo=spotify&logoColor=white)](https://spotipy.readthedocs.io/)
[![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)](https://docs.docker.com/compose/)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

Автоматичний сервіс для щоденного відстеження нових релізів (альбомів, синглів і спільних треків) артистів із ваших підписок у Spotify та додавання їх до цільового плейлиста.

## Огляд

`spotify-tracker` працює за щоденним розкладом (за замовчуванням о `03:00`) та перевіряє оновлення у всіх артистів, на яких ви підписані у Spotify. Стан сканування зберігається у файлі `bot_state.json`, що дозволяє безпечно продовжувати роботу після перезапусків або лімітів API.

## Можливості

- **Первинне формування бази**: під час першого запуску проходить по всіх підписках і додає по 1 треку з останнього релізу кожного артиста, фіксуючи точку відліку в `bot_state.json`.
- **Щоденний моніторинг новинок**: запитує групи `album`, `single` та `appears_on` окремо (в обхід помилки пагінації Spotify при комбінуванні груп) і додає всі треки з релізів, новіших за збережену дату.
- **Розумна фільтрація `appears_on` та збірок**: пропускає релізи типу `compilation`, а з `appears_on` відбирає лише ті треки, у списку виконавців яких справді присутній відстежуваний артист.
- **Стійкість до лімітів (`429 Retry-After`)**: вимикає тривалі внутрішні повтори Spotipy, витримує паузу `SAFE_DELAY` (`5` секунд) між артистами, чекає при коротких `429` або зберігає `monitoring_index` до наступного дня, якщо очікування перевищує 1 годину.
- **Пакетне додавання та автооновлення токена**: додає треки партіями по 50 через `playlists/{PLAYLIST_ID}/items`, автоматично оновлює OAuth-токен із `.cache` та захищає від повторного запуску протягом однієї календарної доби.

## Використання

Сервіс одразу запускає сканування під час старту (якщо сьогодні ще не виконувався) та надалі запускається щодня о `03:00` (`RUN_TIME` у `spotify_bot.py`):

```bash
python spotify_bot.py
```

Інтерактивних команд немає; прогрес і помилки виводяться у стандартний потік виведення (`PYTHONUNBUFFERED=1` у Docker).

## Стек технологій

- **Python 3.11+**
- **Spotipy (`2.25.2`)** — клієнт Spotify Web API та OAuth 2.0 (`user-follow-read`, `playlist-modify-public`, `playlist-modify-private`)
- **schedule (`1.2.2`)** — планувальник щоденних запусків
- **requests (`2.32.5`)** — HTTP-клієнт
- **python-dotenv** — завантаження змінних середовища
- **Docker і Docker Compose** — контейнеризація (`TZ=Europe/Kyiv`)
- **GitHub Actions** — автоматичний деплой через SSH при push у `main`

## Налаштування та запуск

### 1. Змінні середовища

Скопіюйте `.env.example` у `.env` та заповніть дані застосунку зі Spotify Developer Dashboard і ID плейлиста:

```env
SPOTIPY_CLIENT_ID="ваш_spotify_client_id"
SPOTIPY_CLIENT_SECRET="ваш_spotify_client_secret"
SPOTIPY_REDIRECT_URI="http://127.0.0.1:8888/callback"
PLAYLIST_ID="id_вашого_плейлиста"
```

> **Примітка:** для першої OAuth-авторизації заздалегідь отримайте файл `.cache` локально перед запуском у headless-контейнері.

### 2. Локальний запуск

```bash
pip install -r requirements.txt
python spotify_bot.py
```

### 3. Запуск через Docker Compose

`docker-compose.yml` підключається до зовнішньої мережі `bots-net`:

```bash
docker network create bots-net  # якщо мережа ще не створена
docker compose up -d --build
```

## Структура проєкту

```text
spotify-tracker/
├── .github/workflows/
│   └── deploy.yml          # Workflow SSH-деплою при push у main
├── .env.example            # Приклад конфігурації середовища
├── .gitignore
├── Dockerfile              # Образ на базі Python 3.11-slim
├── docker-compose.yml      # Опис сервісу (bots-net, TZ=Europe/Kyiv)
├── requirements.txt        # Залежності Python
├── spotify_bot.py          # Основна логіка трекера та розкладу
├── LICENSE                 # Ліцензія Apache 2.0
├── NOTICE                  # Повідомлення про авторство
├── README.md               # Документація англійською
├── README.ru.md            # Документація російською
└── README.uk.md            # Документація українською
```

## Ліцензія та атрибуція

Проєкт поширюється за ліцензією [Apache License 2.0](LICENSE) — деталі щодо зазначення авторства див. у файлі [NOTICE](NOTICE).

Якщо проєкт став вам у пригоді, поставте зірочку або зробіть [Fork на GitHub](https://github.com/mriamys/spotify-tracker), зберігаючи посилання на оригінальний репозиторій: [https://github.com/mriamys/spotify-tracker](https://github.com/mriamys/spotify-tracker).
