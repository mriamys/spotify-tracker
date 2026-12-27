"""Lightweight read-only Web Statistics Dashboard (PWA / iPhone Home Screen ready)."""

from __future__ import annotations

import json
import logging
import math
import sqlite3
import struct
import threading
import time
import zlib
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from spotify_bot import Config

logger = logging.getLogger("spotify_tracker.dashboard")

MAX_CONCURRENT_REQUESTS = 16
SOCKET_TIMEOUT_SEC = 10.0

CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "base-uri 'none'; "
    "frame-ancestors 'none'"
)


def _mask_client_id(client_id: str) -> str:
    if len(client_id) <= 8:
        return client_id
    return f"{client_id[:4]}...{client_id[-4:]}"


def _build_apple_touch_icon_png(size: int = 180) -> bytes:
    """Generate a crisp 180x180 PNG icon (dark surface + Spotify-green radar waves) using stdlib only."""
    bg = (11, 15, 20, 255)
    card = (19, 27, 36, 255)
    green = (29, 185, 84, 255)
    bright = (110, 231, 148, 255)

    cx = size / 2.0
    cy = size / 2.0
    outer_r = size * 0.41
    rows: list[bytes] = []

    for y in range(size):
        row = bytearray([0])  # PNG filter type 0 (None)
        dy = y - cy
        for x in range(size):
            dx = x - cx
            dist = math.hypot(dx, dy)
            px = bg
            if dist <= outer_r:
                px = card
                # Concentric radar arcs + center dot
                if dist <= size * 0.085:
                    px = bright
                elif (
                    abs(dist - size * 0.18) <= 4.5
                    or abs(dist - size * 0.28) <= 4.5
                    or abs(dist - size * 0.37) <= 3.5
                ):
                    # Draw clean top-right/upper wave arcs like sound/radar rings
                    angle = math.degrees(math.atan2(dy, dx))
                    if -145 <= angle <= -35 or 35 <= angle <= 145:
                        px = green
            row.extend(px)
        rows.append(bytes(row))

    raw = b"".join(rows)

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", crc)

    ihdr = struct.pack("!IIBBBBB", size, size, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw, level=9))
        + _chunk(b"IEND", b"")
    )


APPLE_TOUCH_ICON_PNG = _build_apple_touch_icon_png(180)

ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 180 180">
  <rect width="180" height="180" rx="40" fill="#0b0f14"/>
  <circle cx="90" cy="90" r="72" fill="#131b24"/>
  <path d="M52 70a52 52 0 0 1 76 0" fill="none" stroke="#1db954" stroke-width="10" stroke-linecap="round"/>
  <path d="M64 84a36 36 0 0 1 52 0" fill="none" stroke="#1db954" stroke-width="10" stroke-linecap="round"/>
  <circle cx="90" cy="104" r="13" fill="#6ee794"/>
</svg>
""".encode("utf-8")

MANIFEST_JSON = json.dumps(
    {
        "name": "Spotify Tracker",
        "short_name": "Spotify",
        "description": "Статистика и мониторинг новых релизов Spotify",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "background_color": "#0b0f14",
        "theme_color": "#0b0f14",
        "icons": [
            {
                "src": "/apple-touch-icon.png",
                "sizes": "180x180",
                "type": "image/png",
                "purpose": "any maskable",
            },
            {
                "src": "/icon.svg",
                "sizes": "any",
                "type": "image/svg+xml",
            },
        ],
    },
    ensure_ascii=False,
).encode("utf-8")

INDEX_HTML = """<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
  <title>Spotify Tracker</title>
  <meta name="theme-color" content="#0b0f14">
  <meta name="apple-mobile-web-app-capable" content="yes">
  <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
  <meta name="apple-mobile-web-app-title" content="Spotify Tracker">
  <link rel="manifest" href="/manifest.webmanifest">
  <link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png">
  <link rel="icon" type="image/svg+xml" href="/icon.svg">
  <link rel="stylesheet" href="/style.css">
</head>
<body>
  <div class="shell">
    <header class="topbar">
      <div class="brand">
        <img src="/icon.svg" alt="Spotify Tracker" class="brand-icon" width="38" height="38">
        <div>
          <h1>Spotify Tracker</h1>
          <p class="subtitle" id="scheduleMeta">Загрузка статуса...</p>
        </div>
      </div>
      <div class="top-actions">
        <a id="playlistLink" class="btn btn-primary" target="_blank" rel="noopener noreferrer">Плейлист</a>
        <button id="refreshBtn" class="btn btn-ghost" type="button">Обновить</button>
      </div>
    </header>

    <section id="statusBanner" class="banner banner-muted" aria-live="polite">
      <span class="dot" id="statusDot"></span>
      <div class="banner-text">
        <strong id="statusTitle">Подключение...</strong>
        <span id="statusDetail"></span>
      </div>
    </section>

    <section class="kpi-grid">
      <article class="card kpi">
        <span class="kpi-label">Артистов в базе</span>
        <strong class="kpi-value" id="kpiArtists">—</strong>
        <span class="kpi-sub" id="kpiSeeded"></span>
      </article>
      <article class="card kpi">
        <span class="kpi-label">Проверено релизов</span>
        <strong class="kpi-value" id="kpiSeen">—</strong>
        <span class="kpi-sub">в истории SQLite</span>
      </article>
      <article class="card kpi">
        <span class="kpi-label">Добавлено треков</span>
        <strong class="kpi-value" id="kpiTracks">—</strong>
        <span class="kpi-sub" id="kpiRecentReleases"></span>
      </article>
      <article class="card kpi">
        <span class="kpi-label">Пул аккаунтов</span>
        <strong class="kpi-value" id="kpiReaders">—</strong>
        <span class="kpi-sub" id="kpiReadersSub"></span>
      </article>
    </section>

    <section class="card">
      <div class="section-head">
        <h2>Аккаунты API (квоты)</h2>
        <span class="muted" id="cooldownSummary"></span>
      </div>
      <div id="readersList" class="readers-grid"></div>
    </section>

    <section class="tabs-wrap">
      <nav class="tabs" role="tablist">
        <button class="tab active" data-tab="releases" type="button">Новые релизы</button>
        <button class="tab" data-tab="runs" type="button">История сканов</button>
        <button class="tab" data-tab="artists" type="button">Артисты</button>
      </nav>

      <div id="panel-releases" class="panel active card">
        <div class="section-head">
          <h2>Последние добавленные релизы</h2>
          <span class="muted" id="releasesCount"></span>
        </div>
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Артист</th>
                <th>Релиз</th>
                <th>Тип</th>
                <th>Выход</th>
                <th>Треков</th>
                <th>Добавлен</th>
              </tr>
            </thead>
            <tbody id="releasesBody"></tbody>
          </table>
        </div>
      </div>

      <div id="panel-runs" class="panel card">
        <div class="section-head">
          <h2>История запусков</h2>
          <span class="muted" id="runsCount"></span>
        </div>
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Время</th>
                <th>Итог</th>
                <th>Артистов</th>
                <th>Релизов</th>
                <th>Треков</th>
                <th>429</th>
                <th>Длит.</th>
              </tr>
            </thead>
            <tbody id="runsBody"></tbody>
          </table>
        </div>
      </div>

      <div id="panel-artists" class="panel card">
        <div class="section-head">
          <h2>Отслеживаемые артисты</h2>
          <input id="artistSearch" class="search-input" type="search" placeholder="Поиск артиста..." autocomplete="off">
        </div>
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Артист</th>
                <th>Последний скан</th>
                <th>Последний релиз</th>
                <th>В истории</th>
                <th>Добавлено</th>
              </tr>
            </thead>
            <tbody id="artistsBody"></tbody>
          </table>
        </div>
      </div>
    </section>

    <footer class="footer">
      <span>Данные каталога предоставлены Spotify.</span>
      <span id="updatedAt"></span>
    </footer>
  </div>
  <script src="/app.js" defer></script>
</body>
</html>
""".encode("utf-8")

STYLE_CSS = """*, *::before, *::after { box-sizing: border-box; }
:root {
  --bg: #0b0f14;
  --surface: #121923;
  --surface-2: #182230;
  --border: rgba(255, 255, 255, 0.08);
  --text: #eef3f8;
  --muted: #8ea0b5;
  --green: #1db954;
  --green-soft: rgba(29, 185, 84, 0.16);
  --amber: #f59e0b;
  --amber-soft: rgba(245, 158, 11, 0.16);
  --red: #ef4444;
  --red-soft: rgba(239, 68, 68, 0.16);
  --blue: #38bdf8;
  --blue-soft: rgba(56, 189, 248, 0.16);
}
html, body {
  margin: 0;
  padding: 0;
  background: var(--bg);
  color: var(--text);
  font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", Roboto, sans-serif;
  -webkit-font-smoothing: antialiased;
}
.shell {
  max-width: 1100px;
  margin: 0 auto;
  padding: max(20px, env(safe-area-inset-top)) max(16px, env(safe-area-inset-right)) max(32px, env(safe-area-inset-bottom)) max(16px, env(safe-area-inset-left));
  display: flex;
  flex-direction: column;
  gap: 16px;
}
.topbar {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
}
.brand { display: flex; align-items: center; gap: 12px; }
.brand-icon { border-radius: 10px; flex-shrink: 0; }
h1 { margin: 0; font-size: 1.3rem; letter-spacing: -0.02em; }
h2 { margin: 0; font-size: 1rem; font-weight: 600; }
.subtitle { margin: 2px 0 0; color: var(--muted); font-size: 0.85rem; }
.top-actions { display: flex; gap: 8px; }
.btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-height: 38px;
  padding: 0 14px;
  border-radius: 999px;
  border: 1px solid var(--border);
  font-size: 0.88rem;
  font-weight: 600;
  text-decoration: none;
  cursor: pointer;
  color: var(--text);
  background: var(--surface);
}
.btn-primary { background: var(--green); color: #05140a; border-color: transparent; }
.btn-ghost:hover { background: var(--surface-2); }
.banner {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 13px 16px;
  border-radius: 14px;
  border: 1px solid var(--border);
  background: var(--surface);
}
.banner-ok { background: var(--green-soft); border-color: rgba(29, 185, 84, 0.35); }
.banner-warn { background: var(--amber-soft); border-color: rgba(245, 158, 11, 0.35); }
.banner-err { background: var(--red-soft); border-color: rgba(239, 68, 68, 0.35); }
.banner-run { background: var(--blue-soft); border-color: rgba(56, 189, 248, 0.35); }
.dot { width: 10px; height: 10px; border-radius: 50%; background: var(--muted); flex-shrink: 0; }
.banner-ok .dot { background: var(--green); }
.banner-warn .dot { background: var(--amber); }
.banner-err .dot { background: var(--red); }
.banner-run .dot { background: var(--blue); }
.banner-text { display: flex; flex-direction: column; gap: 2px; font-size: 0.9rem; }
.banner-text span { color: var(--muted); font-size: 0.82rem; }
.kpi-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 12px;
}
.card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 16px;
  padding: 16px;
}
.kpi { display: flex; flex-direction: column; gap: 6px; }
.kpi-label { color: var(--muted); font-size: 0.8rem; }
.kpi-value { font-size: 1.65rem; letter-spacing: -0.03em; }
.kpi-sub { color: var(--muted); font-size: 0.78rem; }
.section-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
  margin-bottom: 12px;
  flex-wrap: wrap;
}
.muted { color: var(--muted); font-size: 0.82rem; }
.readers-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: 10px;
}
.reader-pill {
  background: var(--surface-2);
  border: 1px solid var(--border);
  border-radius: 12px;
  padding: 11px 13px;
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
}
.reader-name { font-weight: 600; font-size: 0.88rem; }
.reader-role { color: var(--muted); font-size: 0.76rem; }
.badge {
  display: inline-block;
  padding: 3px 9px;
  border-radius: 999px;
  font-size: 0.74rem;
  font-weight: 600;
  white-space: nowrap;
}
.badge-ok { background: var(--green-soft); color: #6ee794; }
.badge-warn { background: var(--amber-soft); color: #fcd34d; }
.badge-err { background: var(--red-soft); color: #fca5a5; }
.badge-info { background: var(--blue-soft); color: #7dd3fc; }
.tabs {
  display: flex;
  gap: 8px;
  margin-bottom: 12px;
  overflow-x: auto;
}
.tab {
  background: var(--surface);
  color: var(--muted);
  border: 1px solid var(--border);
  border-radius: 999px;
  padding: 8px 14px;
  font-size: 0.88rem;
  font-weight: 600;
  cursor: pointer;
  white-space: nowrap;
}
.tab.active { background: var(--surface-2); color: var(--text); border-color: rgba(29, 185, 84, 0.5); }
.panel { display: none; }
.panel.active { display: block; }
.search-input {
  background: var(--surface-2);
  border: 1px solid var(--border);
  color: var(--text);
  border-radius: 10px;
  padding: 8px 12px;
  font-size: 0.88rem;
  min-width: 200px;
}
.table-wrap { overflow-x: auto; -webkit-overflow-scrolling: touch; }
table { width: 100%; border-collapse: collapse; font-size: 0.86rem; }
th, td { text-align: left; padding: 10px 8px; border-bottom: 1px solid var(--border); }
th { color: var(--muted); font-weight: 600; font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.03em; }
tr:last-child td { border-bottom: none; }
a.sp-link { color: #86efac; text-decoration: none; }
a.sp-link:hover { text-decoration: underline; }
.empty { color: var(--muted); text-align: center; padding: 20px 8px; }
.footer {
  display: flex;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  color: var(--muted);
  font-size: 0.78rem;
  padding-top: 4px;
}
@media (max-width: 760px) {
  .kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .search-input { width: 100%; min-width: 0; }
}
""".encode("utf-8")

APP_JS = """(function () {
  "use strict";

  const SPOTIFY_ID_RE = /^[A-Za-z0-9]{22}$/;
  let cachedArtists = [];

  function fmtDateTime(ts) {
    if (!ts || ts <= 0) return "—";
    try {
      return new Date(ts * 1000).toLocaleString("ru-RU", {
        day: "2-digit",
        month: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
      });
    } catch (_) {
      return "—";
    }
  }

  function fmtDuration(sec) {
    if (sec === null || sec === undefined) return "—";
    const s = Math.max(0, Math.round(sec));
    if (s < 60) return s + "с";
    const m = Math.floor(s / 60);
    const rem = s % 60;
    if (m < 60) return m + "м " + rem + "с";
    const h = Math.floor(m / 60);
    return h + "ч " + (m % 60) + "м";
  }

  function makeSpotifyLink(kind, id, label) {
    const text = label || id || "—";
    if (!id || !SPOTIFY_ID_RE.test(id)) {
      return document.createTextNode(text);
    }
    const a = document.createElement("a");
    a.className = "sp-link";
    a.href = "https://open.spotify.com/" + kind + "/" + id;
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    a.textContent = text;
    return a;
  }

  function makeBadge(text, kind) {
    const span = document.createElement("span");
    span.className = "badge badge-" + kind;
    span.textContent = text;
    return span;
  }

  function outcomeBadge(outcome) {
    const o = String(outcome || "unknown").toUpperCase();
    if (o === "OK" || o === "SKIPPED_UP_TO_DATE") return makeBadge(o, "ok");
    if (o === "RATE_LIMITED" || o === "BLOCKED_COOLDOWN" || o === "TIME_BUDGET_EXCEEDED") {
      return makeBadge(o, "warn");
    }
    if (o === "RUNNING") return makeBadge(o, "info");
    return makeBadge(o, "err");
  }

  function renderBanner(data) {
    const banner = document.getElementById("statusBanner");
    const title = document.getElementById("statusTitle");
    const detail = document.getElementById("statusDetail");
    const health = data.health || {};
    const status = String(health.last_scan_status || "initializing").toLowerCase();
    const nowSec = Date.now() / 1000;

    banner.className = "banner";
    if (status === "ok") {
      banner.classList.add("banner-ok");
      title.textContent = "Бот работает штатно";
      detail.textContent = "Последний успешный скан: " + fmtDateTime(health.last_success_ts);
    } else if (status === "running") {
      banner.classList.add("banner-run");
      title.textContent = "Идёт сканирование...";
      detail.textContent = "Обновление пульса: " + fmtDateTime(health.heartbeat_ts);
    } else if (status === "rate_limited") {
      banner.classList.add("banner-warn");
      title.textContent = "Пауза по лимиту Spotify (429)";
      const rem = (health.blocked_until || 0) - nowSec;
      detail.textContent = rem > 0
        ? "Возобновление через " + fmtDuration(rem) + " · " + (health.last_error || "")
        : (health.last_error || "Ожидает следующего окна сканирования");
    } else if (status === "initializing") {
      banner.classList.add("banner-run");
      title.textContent = "Инициализация базы данных...";
      detail.textContent = "Первый скан ещё не завершён";
    } else {
      banner.classList.add("banner-err");
      title.textContent = "Требуется внимание (" + status + ")";
      detail.textContent = health.last_error || "Проверьте логи контейнера";
    }
  }

  function renderReaders(readers) {
    const wrap = document.getElementById("readersList");
    wrap.textContent = "";
    const nowSec = Date.now() / 1000;
    let activeCount = 0;

    (readers || []).forEach(function (r) {
      const pill = document.createElement("div");
      pill.className = "reader-pill";

      const left = document.createElement("div");
      const name = document.createElement("div");
      name.className = "reader-name";
      name.textContent = r.label || r.slot_id;
      const role = document.createElement("div");
      role.className = "reader-role";
      role.textContent = r.role === "primary" ? "Основной OAuth + запись" : "Каталог (Client Credentials)";
      left.appendChild(name);
      left.appendChild(role);

      const rem = (r.blocked_until || 0) - nowSec;
      let badge;
      if (rem > 0) {
        badge = makeBadge("Пауза " + fmtDuration(rem), "warn");
      } else {
        activeCount += 1;
        badge = makeBadge("Активен", "ok");
      }

      pill.appendChild(left);
      pill.appendChild(badge);
      wrap.appendChild(pill);
    });

    const total = (readers || []).length;
    document.getElementById("kpiReaders").textContent = activeCount + " / " + total;
    document.getElementById("kpiReadersSub").textContent =
      activeCount === total ? "все ключи готовы" : "часть на паузе 429";
  }

  function renderReleases(releases) {
    const tbody = document.getElementById("releasesBody");
    tbody.textContent = "";
    const list = releases || [];
    document.getElementById("releasesCount").textContent = list.length + " записей";

    if (!list.length) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 6;
      td.className = "empty";
      td.textContent = "Пока нет добавленных релизов";
      tr.appendChild(td);
      tbody.appendChild(tr);
      return;
    }

    list.forEach(function (rel) {
      const tr = document.createElement("tr");

      const tdArtist = document.createElement("td");
      tdArtist.appendChild(makeSpotifyLink("artist", rel.artist_id, rel.artist_name || rel.artist_id));
      tr.appendChild(tdArtist);

      const tdRel = document.createElement("td");
      tdRel.appendChild(makeSpotifyLink("album", rel.release_id, rel.release_name || rel.release_id));
      tr.appendChild(tdRel);

      const tdGroup = document.createElement("td");
      tdGroup.appendChild(makeBadge(rel.source_group || "release", "info"));
      tr.appendChild(tdGroup);

      const tdDate = document.createElement("td");
      tdDate.textContent = rel.release_date || "—";
      tr.appendChild(tdDate);

      const tdCnt = document.createElement("td");
      tdCnt.textContent = String(rel.track_count || 0);
      tr.appendChild(tdCnt);

      const tdAdded = document.createElement("td");
      tdAdded.textContent = fmtDateTime(rel.added_at);
      tr.appendChild(tdAdded);

      tbody.appendChild(tr);
    });
  }

  function renderRuns(runs) {
    const tbody = document.getElementById("runsBody");
    tbody.textContent = "";
    const list = runs || [];
    document.getElementById("runsCount").textContent = "последние " + list.length;

    if (!list.length) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 7;
      td.className = "empty";
      td.textContent = "История запусков появится после следующего скана";
      tr.appendChild(td);
      tbody.appendChild(tr);
      return;
    }

    list.forEach(function (run) {
      const tr = document.createElement("tr");
      const cells = [
        fmtDateTime(run.started_at),
        null,
        (run.artists_checked || 0) + " / " + (run.artists_total || 0),
        String(run.new_releases || 0),
        String(run.tracks_added || 0),
        String(run.rate_limits_429 || 0),
        fmtDuration(run.duration_sec),
      ];
      cells.forEach(function (val, idx) {
        const td = document.createElement("td");
        if (idx === 1) {
          td.appendChild(outcomeBadge(run.outcome));
        } else {
          td.textContent = val;
        }
        tr.appendChild(td);
      });
      tbody.appendChild(tr);
    });
  }

  function renderArtists(filterText) {
    const tbody = document.getElementById("artistsBody");
    tbody.textContent = "";
    const q = String(filterText || "").trim().toLowerCase();
    const list = q
      ? cachedArtists.filter(function (a) {
          return (a.artist_name || a.artist_id || "").toLowerCase().indexOf(q) !== -1;
        })
      : cachedArtists;

    if (!list.length) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 5;
      td.className = "empty";
      td.textContent = "Ничего не найдено";
      tr.appendChild(td);
      tbody.appendChild(tr);
      return;
    }

    list.forEach(function (a) {
      const tr = document.createElement("tr");

      const tdName = document.createElement("td");
      tdName.appendChild(makeSpotifyLink("artist", a.artist_id, a.artist_name || a.artist_id));
      tr.appendChild(tdName);

      const tdScan = document.createElement("td");
      tdScan.textContent = fmtDateTime(a.last_scanned_at);
      tr.appendChild(tdScan);

      const tdBase = document.createElement("td");
      tdBase.textContent = a.baseline_date && a.baseline_date !== "0000-00-00" ? a.baseline_date : "—";
      tr.appendChild(tdBase);

      const tdSeen = document.createElement("td");
      tdSeen.textContent = String(a.seen_count || 0);
      tr.appendChild(tdSeen);

      const tdAdded = document.createElement("td");
      tdAdded.textContent = String(a.added_count || 0);
      tr.appendChild(tdAdded);

      tbody.appendChild(tr);
    });
  }

  async function loadStats() {
    try {
      const resp = await fetch("/api/stats", { cache: "no-store" });
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      const data = await resp.json();

      const summary = data.summary || {};
      const health = data.health || {};

      document.getElementById("scheduleMeta").textContent =
        "Ежедневный скан в " + (health.run_time || "04:15") + " · рынок " + (health.market || "—");

      const pl = document.getElementById("playlistLink");
      if (summary.playlist_url) {
        pl.href = summary.playlist_url;
        pl.style.display = "inline-flex";
      } else {
        pl.style.display = "none";
      }

      document.getElementById("kpiArtists").textContent = String(summary.artists_total || 0);
      document.getElementById("kpiSeeded").textContent =
        "полностью просканированы: " + (summary.artists_seeded || 0);
      document.getElementById("kpiSeen").textContent = String(summary.seen_releases_total || 0);
      document.getElementById("kpiTracks").textContent = String(summary.added_tracks_total || 0);
      document.getElementById("kpiRecentReleases").textContent =
        "релизов в списке: " + ((data.recent_releases || []).length);

      renderBanner(data);
      renderReaders(data.readers);
      renderReleases(data.recent_releases);
      renderRuns(data.recent_runs);
      cachedArtists = data.artists || [];
      renderArtists(document.getElementById("artistSearch").value);
      document.getElementById("updatedAt").textContent = "Обновлено: " + fmtDateTime(Date.now() / 1000);
    } catch (err) {
      const banner = document.getElementById("statusBanner");
      banner.className = "banner banner-err";
      document.getElementById("statusTitle").textContent = "Ошибка загрузки статистики";
      document.getElementById("statusDetail").textContent = String(err);
    }
  }

  document.querySelectorAll(".tab").forEach(function (btn) {
    btn.addEventListener("click", function () {
      const target = btn.getAttribute("data-tab");
      document.querySelectorAll(".tab").forEach(function (b) { b.classList.remove("active"); });
      document.querySelectorAll(".panel").forEach(function (p) { p.classList.remove("active"); });
      btn.classList.add("active");
      const panel = document.getElementById("panel-" + target);
      if (panel) panel.classList.add("active");
    });
  });

  document.getElementById("artistSearch").addEventListener("input", function (e) {
    renderArtists(e.target.value);
  });

  document.getElementById("refreshBtn").addEventListener("click", loadStats);

  loadStats();
  setInterval(loadStats, 60000);
})();
""".encode("utf-8")


def _read_health_file(health_file: Path) -> dict[str, Any]:
    if not health_file.exists():
        return {}
    try:
        with open(health_file, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _build_reader_descriptors(config: Config) -> list[dict[str, str]]:
    descriptors: list[dict[str, str]] = []
    for idx, (cid, _csec) in enumerate(config.reader_apps, start=1):
        descriptors.append(
            {
                "slot_id": f"reader_{cid[:8]}",
                "label": f"reader-{idx} ({_mask_client_id(cid)})",
                "role": "reader",
            }
        )
    descriptors.append(
        {
            "slot_id": "primary",
            "label": f"primary ({_mask_client_id(config.client_id)})",
            "role": "primary",
        }
    )
    return descriptors


def collect_dashboard_stats(config: Config) -> dict[str, Any]:
    """Read live statistics from health.json and SQLite using strict PRAGMA query_only."""
    health = _read_health_file(config.health_file)
    readers_meta = _build_reader_descriptors(config)
    playlist_url = f"https://open.spotify.com/playlist/{config.playlist_id}"

    base_health = {
        "heartbeat_ts": health.get("heartbeat_ts"),
        "last_scan_status": health.get("last_scan_status", "initializing"),
        "last_scan_ts": health.get("last_scan_ts"),
        "last_success_ts": health.get("last_success_ts"),
        "last_error": health.get("last_error"),
        "blocked_until": 0.0,
        "run_time": config.run_time,
        "market": config.spotify_market or "global",
    }

    if not config.state_db.exists():
        return {
            "health": base_health,
            "summary": {
                "artists_total": 0,
                "artists_seeded": 0,
                "seen_releases_total": 0,
                "added_tracks_total": 0,
                "playlist_url": playlist_url,
            },
            "readers": [
                {**r, "blocked_until": 0.0} for r in readers_meta
            ],
            "recent_runs": [],
            "recent_releases": [],
            "recent_tracks": [],
            "artists": [],
        }

    conn = sqlite3.connect(str(config.state_db), timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only = ON;")
        conn.execute("PRAGMA busy_timeout = 5000;")

        meta_rows = conn.execute("SELECT key, value FROM metadata").fetchall()
        meta = {row["key"]: row["value"] for row in meta_rows}

        def _meta_float(key: str) -> float:
            try:
                return float(meta.get(key, "0") or 0.0)
            except ValueError:
                return 0.0

        base_health["blocked_until"] = max(
            _meta_float("blocked_until"),
            _meta_float("reader_blocked_until:primary"),
        )

        readers = [
            {
                **r,
                "blocked_until": _meta_float(f"reader_blocked_until:{r['slot_id']}"),
            }
            for r in readers_meta
        ]

        artists_total = int(
            conn.execute("SELECT COUNT(*) AS cnt FROM artists").fetchone()["cnt"]
        )
        artists_seeded = int(
            conn.execute(
                "SELECT COUNT(*) AS cnt FROM artists WHERE is_fully_seeded = 1"
            ).fetchone()["cnt"]
        )
        seen_total = int(
            conn.execute("SELECT COUNT(*) AS cnt FROM seen_releases").fetchone()["cnt"]
        )
        tracks_total = int(
            conn.execute("SELECT COUNT(*) AS cnt FROM added_tracks").fetchone()["cnt"]
        )

        # Check optional columns/tables safely for pre-migration DBs
        tables = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        seen_cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(seen_releases)").fetchall()
        }
        track_cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(added_tracks)").fetchall()
        }

        recent_runs: list[dict[str, Any]] = []
        if "scan_runs" in tables:
            run_rows = conn.execute(
                """
                SELECT started_at, finished_at, outcome, artists_total, artists_checked,
                       new_releases, tracks_added, rate_limits_429, errors, duration_sec
                FROM scan_runs
                ORDER BY started_at DESC
                LIMIT 30
                """
            ).fetchall()
            recent_runs = [dict(row) for row in run_rows]

        rel_name_expr = "COALESCE(sr.release_name, '')" if "release_name" in seen_cols else "''"
        rel_rows = conn.execute(
            f"""
            SELECT
                at_grp.release_id,
                at_grp.artist_id,
                COALESCE(a.artist_name, '') AS artist_name,
                {rel_name_expr} AS release_name,
                COALESCE(sr.source_group, '') AS source_group,
                COALESCE(sr.release_date, '') AS release_date,
                at_grp.track_count,
                at_grp.added_at
            FROM (
                SELECT release_id, artist_id, COUNT(*) AS track_count, MAX(added_at) AS added_at
                FROM added_tracks
                GROUP BY release_id, artist_id
            ) AS at_grp
            LEFT JOIN seen_releases sr
                ON sr.release_id = at_grp.release_id AND sr.artist_id = at_grp.artist_id
            LEFT JOIN artists a
                ON a.artist_id = at_grp.artist_id
            ORDER BY at_grp.added_at DESC
            LIMIT 50
            """
        ).fetchall()
        recent_releases = [dict(row) for row in rel_rows]

        track_name_expr = "COALESCE(t.track_name, '')" if "track_name" in track_cols else "''"
        track_rows = conn.execute(
            f"""
            SELECT
                t.track_uri,
                {track_name_expr} AS track_name,
                t.release_id,
                t.artist_id,
                COALESCE(a.artist_name, '') AS artist_name,
                {rel_name_expr} AS release_name,
                t.added_at
            FROM added_tracks t
            LEFT JOIN artists a ON a.artist_id = t.artist_id
            LEFT JOIN seen_releases sr
                ON sr.release_id = t.release_id AND sr.artist_id = t.artist_id
            ORDER BY t.added_at DESC
            LIMIT 50
            """
        ).fetchall()
        recent_tracks = [dict(row) for row in track_rows]

        artist_rows = conn.execute(
            """
            SELECT
                a.artist_id,
                a.artist_name,
                a.baseline_date,
                a.is_fully_seeded,
                a.last_scanned_at,
                COALESCE(sr_cnt.cnt, 0) AS seen_count,
                COALESCE(at_cnt.cnt, 0) AS added_count
            FROM artists a
            LEFT JOIN (
                SELECT artist_id, COUNT(*) AS cnt FROM seen_releases GROUP BY artist_id
            ) sr_cnt ON sr_cnt.artist_id = a.artist_id
            LEFT JOIN (
                SELECT artist_id, COUNT(*) AS cnt FROM added_tracks GROUP BY artist_id
            ) at_cnt ON at_cnt.artist_id = a.artist_id
            ORDER BY a.last_scanned_at DESC, a.artist_name COLLATE NOCASE ASC
            """
        ).fetchall()
        artists = [dict(row) for row in artist_rows]

        return {
            "health": base_health,
            "summary": {
                "artists_total": artists_total,
                "artists_seeded": artists_seeded,
                "seen_releases_total": seen_total,
                "added_tracks_total": tracks_total,
                "playlist_url": playlist_url,
            },
            "readers": readers,
            "recent_runs": recent_runs,
            "recent_releases": recent_releases,
            "recent_tracks": recent_tracks,
            "artists": artists,
        }
    finally:
        conn.close()


class DashboardHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], config: Config) -> None:
        self.config = config
        self.concurrency_sem = threading.Semaphore(MAX_CONCURRENT_REQUESTS)
        super().__init__(server_address, DashboardRequestHandler)


class DashboardRequestHandler(BaseHTTPRequestHandler):
    server: DashboardHTTPServer  # type: ignore[assignment]

    def setup(self) -> None:
        super().setup()
        self.request.settimeout(SOCKET_TIMEOUT_SEC)

    def log_message(self, format: str, *args: Any) -> None:
        logger.debug("dashboard_http %s", format % args)

    def _send_bytes(
        self,
        body: bytes,
        *,
        status: int = HTTPStatus.OK,
        content_type: str,
        cache_control: str = "no-store",
        include_csp: bool = False,
        head_only: bool = False,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        if include_csp:
            self.send_header("Content-Security-Policy", CSP_HEADER)
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def _handle_read(self, *, head_only: bool) -> None:
        if not self.server.concurrency_sem.acquire(blocking=False):
            self._send_bytes(
                b'{"error":"too_many_requests"}',
                status=HTTPStatus.SERVICE_UNAVAILABLE,
                content_type="application/json; charset=utf-8",
                head_only=head_only,
            )
            return

        try:
            path = urlsplit(self.path).path
            if path in {"/", "/index.html"}:
                self._send_bytes(
                    INDEX_HTML,
                    content_type="text/html; charset=utf-8",
                    cache_control="no-cache",
                    include_csp=True,
                    head_only=head_only,
                )
            elif path == "/style.css":
                self._send_bytes(
                    STYLE_CSS,
                    content_type="text/css; charset=utf-8",
                    cache_control="public, max-age=300",
                    head_only=head_only,
                )
            elif path == "/app.js":
                self._send_bytes(
                    APP_JS,
                    content_type="application/javascript; charset=utf-8",
                    cache_control="public, max-age=300",
                    head_only=head_only,
                )
            elif path == "/manifest.webmanifest":
                self._send_bytes(
                    MANIFEST_JSON,
                    content_type="application/manifest+json; charset=utf-8",
                    cache_control="public, max-age=3600",
                    head_only=head_only,
                )
            elif path == "/apple-touch-icon.png":
                self._send_bytes(
                    APPLE_TOUCH_ICON_PNG,
                    content_type="image/png",
                    cache_control="public, max-age=86400",
                    head_only=head_only,
                )
            elif path == "/icon.svg":
                self._send_bytes(
                    ICON_SVG,
                    content_type="image/svg+xml",
                    cache_control="public, max-age=86400",
                    head_only=head_only,
                )
            elif path == "/healthz":
                payload = json.dumps(
                    {"status": "ok", "ts": time.time()}, ensure_ascii=False
                ).encode("utf-8")
                self._send_bytes(
                    payload,
                    content_type="application/json; charset=utf-8",
                    cache_control="no-store",
                    head_only=head_only,
                )
            elif path == "/api/stats":
                try:
                    stats = collect_dashboard_stats(self.server.config)
                    payload = json.dumps(stats, ensure_ascii=False).encode("utf-8")
                    self._send_bytes(
                        payload,
                        content_type="application/json; charset=utf-8",
                        cache_control="no-store",
                        head_only=head_only,
                    )
                except sqlite3.OperationalError as exc:
                    logger.warning("dashboard_db_error error=%s", exc)
                    self._send_bytes(
                        b'{"error":"database_unavailable"}',
                        status=HTTPStatus.SERVICE_UNAVAILABLE,
                        content_type="application/json; charset=utf-8",
                        head_only=head_only,
                    )
            else:
                self._send_bytes(
                    b'{"error":"not_found"}',
                    status=HTTPStatus.NOT_FOUND,
                    content_type="application/json; charset=utf-8",
                    head_only=head_only,
                )
        finally:
            self.server.concurrency_sem.release()

    def do_GET(self) -> None:
        self._handle_read(head_only=False)

    def do_HEAD(self) -> None:
        self._handle_read(head_only=True)

    def _method_not_allowed(self) -> None:
        self.send_response(HTTPStatus.METHOD_NOT_ALLOWED)
        self.send_header("Allow", "GET, HEAD")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self) -> None:
        self._method_not_allowed()

    def do_PUT(self) -> None:
        self._method_not_allowed()

    def do_PATCH(self) -> None:
        self._method_not_allowed()

    def do_DELETE(self) -> None:
        self._method_not_allowed()


def create_dashboard_server(config: Config) -> DashboardHTTPServer:
    return DashboardHTTPServer((config.dashboard_host, config.dashboard_port), config)


def start_dashboard_background(
    config: Config,
) -> tuple[DashboardHTTPServer, threading.Thread]:
    server = create_dashboard_server(config)
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.5},
        name="spotify-dashboard",
        daemon=True,
    )
    thread.start()
    logger.info(
        "dashboard_started host=%s port=%d",
        config.dashboard_host,
        server.server_port,
    )
    return server, thread
