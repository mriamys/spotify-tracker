FROM python:3.11.11-slim-bookworm

ARG APP_UID=1000
ARG APP_GID=1000

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/app/data

RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY spotify_bot.py state_store.py web_dashboard.py ./

RUN groupadd -f --gid "${APP_GID}" app \
    && useradd --uid "${APP_UID}" --gid "${APP_GID}" --create-home --shell /usr/sbin/nologin app \
    && mkdir -p /app/data \
    && chown -R app:app /app

USER app

HEALTHCHECK --interval=60s --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import json, os, sys, time; p=os.getenv('HEALTH_FILE','/app/data/health.json'); d=json.load(open(p, encoding='utf-8')); fresh=(time.time()-float(d.get('heartbeat_ts',0)))<180; ok=d.get('last_scan_status')!='auth_error'; sys.exit(0 if (fresh and ok) else 1)"

CMD ["python", "spotify_bot.py"]
