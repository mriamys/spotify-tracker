<p align="center">
  <a href="README.md">English</a> • <a href="README.ru.md">Русский</a> • <b>Українська</b>
</p>

# Spotify Tracker

[![Python](https://img.shields.io/badge/Python-3.11-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Spotipy](https://img.shields.io/badge/Spotipy-2.25.2-1DB954?logo=spotify&logoColor=white)](https://spotipy.readthedocs.io/)
[![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)](https://docs.docker.com/compose/)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

Автоматичний сервіс для щоденного відстеження нових релізів (альбомів, синглів/EP і спільних треків) артистів із ваших підписок у Spotify та додавання їх до цільового плейлиста.

## Огляд

`spotify-tracker` працює в ізольованому non-root Docker-контейнері за щоденним розкладом (за замовчуванням о `04:15` `Europe/Kyiv` — поза вікном переведення годинників `03:00` DST). Стан зберігається у відмовостійкій базі SQLite у режимі WAL (`data/state.db`), що фіксує час останньої перевірки кожного артиста, ID переглянутих релізів та URI доданих треків — без втрати релізів, дублікатів і «голодування» кінця списку під час лімітів Spotify `429`.

## Можливості

- **Транзакційне сховище SQLite WAL (`state_store.py`)**: зберігає `artists`, `seen_releases` і `added_tracks` у `data/state.db` з автоматичною разовою міграцією зі старого `bot_state.json`. Треки фіксуються після кожної партії, тому перезапуски, повтори після `429` і спільні треки двох відстежуваних артистів не створюють дублів.
- **Справедлива черга по артистах**: замість позиційного індексу використовується `last_scanned_at` по кожному артисту (найдавніші перевіряються першими) та збережений `blocked_until` при жорстких лімітах `429`.
- **Точна фільтрація `appears_on` і збірок**: запитує `album`, `single` та `appears_on` окремо (в обхід бага пагінації Spotify), зберігає вихідну групу запиту навіть якщо Spotify не повернув `album_group`, пропускає `compilation`, фільтрує `appears_on` строго за ID артиста й пагінує альбоми понад 50 треків.
- **Налаштовувана політика нових підписок (`NEW_ARTIST_POLICY`)**: за замовчуванням `all` — для нового артиста безпечно додаються всі його альбоми, сингли й фіти (без збірок, із продовженням після `429`). Також підтримуються `baseline`, `latest` і `days:<N>`.
- **Алерти та контроль стану**: перевіряє OAuth-токен без зависання на `stdin`, надсилає сповіщення в Telegram та/або Webhook при відкликанні токена (`invalid_grant`), жорстких `429` чи серіях помилок, оновлює `data/health.json` для Docker `HEALTHCHECK` і коректно завершується за `SIGTERM`/`SIGINT`.
- **CI/CD із перевірками та відкатом**: GitHub Actions запускає `ruff`, unit-тести `pytest` і перевірку Docker-образу (`tzdata` + non-root UID) перед SSH-деплоєм з автовідкатом у разі збою.

## Режими запуску (CLI)

```bash
python spotify_bot.py           # Демон (скан при старті за потреби + запуск у RUN_TIME)
python spotify_bot.py --once    # Один прохід сканування та вихід (0=ok, 1=error, 2=auth_error)
python spotify_bot.py --reauth  # Інтерактивна OAuth-авторизація / оновлення .cache
python spotify_bot.py --status  # Виведення статистики SQLite у форматі JSON
```

## Налаштування та запуск

### 1. Створіть застосунок у Spotify Developer Dashboard

1. Відкрийте [Spotify Developer Dashboard](https://developer.spotify.com/dashboard) і натисніть **Create app**.
2. У **Settings → Redirect URIs** додайте `http://127.0.0.1:8888/callback` і збережіть.
3. Скопіюйте **Client ID** і **Client Secret**.

### 2. Налаштуйте `.env`

Скопіюйте `.env.example` у `.env` і заповніть значення (плейлист має належати вашому акаунту Spotify або бути спільним):

```bash
cp .env.example .env
```

Обов'язкові змінні: `SPOTIPY_CLIENT_ID`, `SPOTIPY_CLIENT_SECRET`, `SPOTIPY_REDIRECT_URI`, `PLAYLIST_ID`.  
Додаткові: `SPOTIFY_MARKET` (за замовчуванням `UA` або `none` для ринку акаунта), `RUN_TIME` (`04:15`), `NEW_ARTIST_POLICY` (`all`), `SAFE_DELAY`, `REQUEST_DELAY`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `ALERT_WEBHOOK_URL`, `LOG_LEVEL`.

### 3. Первинна OAuth-авторизация (`.cache`)

Перед запуском у headless-контейнері отримайте файл `.cache` командою `--reauth`:

```bash
# Локально (у віртуальному середовищі)
python -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r requirements.txt
python spotify_bot.py --reauth
```

Або через Docker Compose:

```bash
mkdir -p data
docker compose run --rm -it spotify-tracker python spotify_bot.py --reauth
```

Відкрийте виведене посилання в браузері, підтвердіть доступ і вставте повне посилання з адресного рядка (`http://127.0.0.1:8888/callback?code=...`) назад у термінал (помилка відкриття самої сторінки `127.0.0.1:8888` у браузері — це очікувана поведінка).

### 4. Запуск через Docker Compose

```bash
mkdir -p data
docker compose up -d --build
```

Усі змінювані файли (`state.db`, `.cache`, `health.json`) зберігаються в окремій папці `./data`, примонтованій до `/app/data`.

### 5. Автодеплой на VPS (GitHub Actions)

`.github/workflows/deploy.yml` спочатку запускає `ci` (`ruff`, `pytest`, збірка Docker + перевірка `tzdata` і non-root), після чого виконує SSH-деплой на VPS при push у `main`.

1. На VPS клонуйте репозиторій у `/home/ubuntu/projects/spotify-tracker` (або задайте змінну репозиторію `DEPLOY_PATH`), встановіть Docker Compose v2, створіть `.env` і виконайте `--reauth` для збереження `./data/.cache`.
2. У GitHub **Settings → Secrets and variables → Actions** додайте секрети:
   - `SSH_HOST` — IP або домен VPS
   - `SSH_USER` — ім'я користувача SSH (наприклад, `ubuntu`)
   - `SSH_KEY` — приватний SSH-ключ

## Експлуатація та відновлення

- **Логи:** `docker compose logs -f --tail=100`
- **Статистика бази:** `docker compose exec spotify-tracker python spotify_bot.py --status`
- **Статус здоров'я:** `docker inspect --format '{{.State.Health.Status}}' spotify-tracker`
- **Відновлення при відкликанні токена (`invalid_grant` / `unhealthy`):**
  ```bash
  docker compose run --rm -it spotify-tracker python spotify_bot.py --reauth
  docker compose restart spotify-tracker
  ```

## Структура проєкту

```text
spotify-tracker/
├── .github/workflows/
│   └── deploy.yml          # CI (ruff, pytest, docker check) + SSH-деплой із відкатом
├── tests/
│   └── test_spotify_bot.py # Unit-тести з моками Spotify API
├── .dockerignore           # Захист образу від потрапляння секретів, .git і state
├── .env.example            # Шаблон конфігурації окружения
├── .gitattributes          # Єдині переноси рядків LF
├── .gitignore
├── Dockerfile              # Non-root образ Python 3.11-slim із tzdata і HEALTHCHECK
├── docker-compose.yml      # Конфігурація сервісу (./data, TZ=Europe/Kyiv, ротація логів, ліміти)
├── requirements.txt        # Зафіксовані залежності
├── requirements-dev.txt    # Залежності для тестів і лінтера
├── state_store.py          # SQLite WAL, міграція з bot_state.json, атомарний health.json
├── spotify_bot.py          # Основна логіка трекера, 429, алерти, планувальник і CLI
├── LICENSE                 # Ліцензія Apache 2.0
├── NOTICE                  # Повідомлення про авторство
├── README.md               # Документація англійською
├── README.ru.md            # Документація російською
└── README.uk.md            # Документація українською
```

## Ліцензія та атрибуція

Проєкт поширюється за ліцензією [Apache License 2.0](LICENSE) — деталі див. у файлі [NOTICE](NOTICE).

Якщо проєкт став вам у пригоді, поставте зірочку або зробіть [Fork на GitHub](https://github.com/mriamys/spotify-tracker), зберігаючи посилання на оригінальний репозиторій: [https://github.com/mriamys/spotify-tracker](https://github.com/mriamys/spotify-tracker).
