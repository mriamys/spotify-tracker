"""Lightweight read-only Web Statistics Dashboard (Hi-Fi Telemetry PWA for iPhone & Desktop)."""

from __future__ import annotations

import hashlib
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
    "style-src 'self' https://fonts.googleapis.com; "
    "font-src 'self' https://fonts.gstatic.com; "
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
    """Generate a crisp 180x180 PNG icon (obsidian faceplate + phosphor radar arcs) via stdlib."""
    bg = (7, 9, 11, 255)
    disc = (15, 20, 26, 255)
    ring = (34, 46, 58, 255)
    green = (30, 215, 96, 255)
    core = (158, 255, 192, 255)

    cx = size / 2.0
    cy = size / 2.0
    outer_r = size * 0.43
    rows: list[bytes] = []

    for y in range(size):
        row = bytearray([0])
        dy = y - cy
        for x in range(size):
            dx = x - cx
            dist = math.hypot(dx, dy)
            px = bg
            if dist <= outer_r:
                px = disc
                if abs(dist - outer_r) <= 2.2:
                    px = ring
                elif dist <= size * 0.08:
                    px = core
                elif (
                    abs(dist - size * 0.175) <= 4.2
                    or abs(dist - size * 0.275) <= 4.2
                    or abs(dist - size * 0.365) <= 3.2
                ):
                    angle = math.degrees(math.atan2(dy, dx))
                    if -140 <= angle <= -40 or 40 <= angle <= 140:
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
  <rect width="180" height="180" rx="42" fill="#07090b"/>
  <circle cx="90" cy="90" r="74" fill="#0f141a" stroke="#222e3a" stroke-width="3"/>
  <path d="M50 68a54 54 0 0 1 80 0" fill="none" stroke="#1ed760" stroke-width="9" stroke-linecap="round"/>
  <path d="M63 83a36 36 0 0 1 54 0" fill="none" stroke="#1ed760" stroke-width="9" stroke-linecap="round"/>
  <circle cx="90" cy="105" r="12" fill="#9effc0"/>
</svg>
""".encode("utf-8")

MANIFEST_JSON = json.dumps(
    {
        "name": "Spotify Tracker",
        "short_name": "Spotify",
        "description": "Радар новых релизов и очередь сканирования Spotify",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "background_color": "#07090b",
        "theme_color": "#07090b",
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
  <title>Spotify Tracker — Radar Console</title>
  <meta name="theme-color" content="#07090b">
  <meta name="apple-mobile-web-app-capable" content="yes">
  <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
  <meta name="apple-mobile-web-app-title" content="Spotify">
  <link rel="manifest" href="/manifest.webmanifest">
  <link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png">
  <link rel="icon" type="image/svg+xml" href="/icon.svg">
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;500;600;700&family=Space+Grotesk:wght@400;500;600;700&family=Syne:wght@600;700;800&display=swap" rel="stylesheet">
  <link rel="stylesheet" href="/style.css?v=__ASSET_V__">
</head>
<body>
  <div class="grain" aria-hidden="true"></div>
  <div class="shell">
    <header class="topbar">
      <div class="brand">
        <div class="radar-orb" id="radarOrb" aria-hidden="true">
          <span class="radar-sweep"></span>
          <span class="radar-core"></span>
        </div>
        <div class="brand-copy">
          <div class="eyebrow">RELEASE RADAR TELEMETRY</div>
          <h1>Spotify Tracker</h1>
        </div>
      </div>
      <div class="top-actions">
        <a id="playlistLink" class="btn btn-signal" target="_blank" rel="noopener noreferrer">Плейлист ↗</a>
        <button id="refreshBtn" class="btn btn-metal" type="button" aria-label="Обновить данные">↻</button>
      </div>
    </header>

    <section class="hero-deck">
      <article class="panel radar-deck" id="radarDeck">
        <div class="deck-head">
          <div class="status-chip" id="statusChip">
            <span class="led" id="statusLed"></span>
            <span id="statusLabel">ПОДКЛЮЧЕНИЕ</span>
          </div>
          <span class="mono-meta" id="nextScanCountdown">—</span>
        </div>

        <div class="queue-hero">
          <div class="queue-figure">
            <span class="big-num" id="queueBigNum">—</span>
            <span class="big-denom" id="queueBigDenom">/ —</span>
          </div>
          <div class="queue-caption">
            <strong id="queueHeadline">Загрузка очереди...</strong>
            <span id="queueSubline">Читаем состояние SQLite WAL</span>
          </div>
        </div>

        <div class="led-meter" id="ledMeter" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="0"></div>

        <div class="deck-foot">
          <div class="live-ticker">
            <span class="ticker-tag" id="tickerTag">ОЧЕРЕДЬ</span>
            <span class="ticker-text" id="tickerText">—</span>
          </div>
          <span class="mono-meta" id="scheduleMeta">04:15 · UA</span>
        </div>
      </article>

      <aside class="panel rack-panel">
        <div class="deck-head">
          <span class="panel-title">API КАНАЛЫ</span>
          <span class="mono-meta" id="readersRatio">—</span>
        </div>
        <div id="readersList" class="channels"></div>
        <div class="rack-foot">
          <span class="mono-meta" id="appearsOnMeta">appears_on: —</span>
          <span class="mono-meta" id="lastSuccessMeta">успех: —</span>
        </div>
      </aside>
    </section>

    <section class="metrics-strip">
      <article class="panel metric-card">
        <span class="metric-label">АРТИСТОВ В БАЗЕ</span>
        <strong class="metric-val" id="kpiArtists">—</strong>
        <span class="metric-sub" id="kpiSeeded">—</span>
      </article>
      <article class="panel metric-card">
        <span class="metric-label">ОСТАЛОСЬ В ОЧЕРЕДИ</span>
        <strong class="metric-val accent" id="kpiDue">—</strong>
        <span class="metric-sub" id="kpiFreshSub">—</span>
      </article>
      <article class="panel metric-card">
        <span class="metric-label">ПРОСМОТРЕНО РЕЛИЗОВ</span>
        <strong class="metric-val" id="kpiSeen">—</strong>
        <span class="metric-sub">дедупликация SQLite</span>
      </article>
      <article class="panel metric-card">
        <span class="metric-label">ДОБАВЛЕНО ТРЕКОВ</span>
        <strong class="metric-val" id="kpiTracks">—</strong>
        <span class="metric-sub" id="kpiRecentReleases">—</span>
      </article>
    </section>

    <section class="console-section">
      <div class="console-bar">
        <nav class="segmented" role="tablist">
          <button class="seg active" data-tab="queue" type="button">Очередь <span class="seg-cnt" id="tabCntQueue">0</span></button>
          <button class="seg" data-tab="releases" type="button">Релизы <span class="seg-cnt" id="tabCntRel">0</span></button>
          <button class="seg" data-tab="runs" type="button">Сканы</button>
          <button class="seg" data-tab="artists" type="button">Артисты</button>
        </nav>
        <input id="artistSearch" class="search-field" type="search" placeholder="Фильтр артистов..." autocomplete="off" hidden>
      </div>

      <div id="panel-queue" class="tab-panel active panel">
        <div class="panel-head">
          <h2>Следующие в очереди сканирования</h2>
          <span class="mono-meta" id="queueExplain">сортировка: старые первыми</span>
        </div>
        <div id="queueList" class="feed-list"></div>
      </div>

      <div id="panel-releases" class="tab-panel panel">
        <div class="panel-head">
          <h2>Последние добавленные релизы</h2>
          <span class="mono-meta" id="releasesCount">—</span>
        </div>
        <div id="releasesList" class="feed-list"></div>
      </div>

      <div id="panel-runs" class="tab-panel panel">
        <div class="panel-head">
          <h2>История запусков</h2>
          <span class="mono-meta" id="runsCount">—</span>
        </div>
        <div id="runsList" class="feed-list"></div>
      </div>

      <div id="panel-artists" class="tab-panel panel">
        <div class="panel-head">
          <h2>Все отслеживаемые артисты</h2>
          <span class="mono-meta" id="artistsCount">—</span>
        </div>
        <div id="artistsList" class="feed-list"></div>
      </div>
    </section>

    <footer class="footer">
      <span>Catalog data provided by Spotify.</span>
      <span class="mono-meta" id="updatedAt">—</span>
    </footer>
  </div>
  <script src="/app.js?v=__ASSET_V__" defer></script>
</body>
</html>
""".encode("utf-8")

STYLE_CSS = """*, *::before, *::after { box-sizing: border-box; }
:root {
  --bg: #07090b;
  --panel: #0e1318;
  --panel-2: #141b22;
  --panel-hover: #19222c;
  --hairline: rgba(255, 255, 255, 0.085);
  --hairline-strong: rgba(255, 255, 255, 0.16);
  --text: #f0f4f8;
  --muted: #7f90a3;
  --signal: #1ed760;
  --signal-dim: rgba(30, 215, 96, 0.14);
  --signal-glow: rgba(30, 215, 96, 0.35);
  --amber: #ffb020;
  --amber-dim: rgba(255, 176, 32, 0.15);
  --red: #ff5460;
  --red-dim: rgba(255, 84, 96, 0.16);
  --cyan: #38d6ff;
  --cyan-dim: rgba(56, 214, 255, 0.14);
  --font-display: "Syne", "Space Grotesk", sans-serif;
  --font-body: "Space Grotesk", -apple-system, BlinkMacSystemFont, sans-serif;
  --font-mono: "JetBrains Mono", ui-monospace, SFMono-Regular, monospace;
}

html, body {
  margin: 0;
  padding: 0;
  min-height: 100%;
  background: radial-gradient(1200px 600px at 12% -10%, rgba(30, 215, 96, 0.09), transparent 55%),
              radial-gradient(900px 500px at 95% 0%, rgba(56, 214, 255, 0.06), transparent 50%),
              var(--bg);
  color: var(--text);
  font-family: var(--font-body);
  -webkit-font-smoothing: antialiased;
}

.grain {
  position: fixed;
  inset: 0;
  pointer-events: none;
  z-index: 0;
  opacity: 0.035;
  background-image: radial-gradient(rgba(255, 255, 255, 0.6) 0.5px, transparent 0.5px);
  background-size: 4px 4px;
}

.shell {
  position: relative;
  z-index: 1;
  max-width: 1120px;
  margin: 0 auto;
  padding: max(18px, env(safe-area-inset-top))
           max(16px, env(safe-area-inset-right))
           max(34px, env(safe-area-inset-bottom))
           max(16px, env(safe-area-inset-left));
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.topbar {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
}

.brand {
  display: flex;
  align-items: center;
  gap: 13px;
}

.radar-orb {
  position: relative;
  width: 42px;
  height: 42px;
  border-radius: 13px;
  background: var(--panel);
  border: 1px solid var(--hairline-strong);
  display: grid;
  place-items: center;
  overflow: hidden;
  flex-shrink: 0;
}

.radar-sweep {
  position: absolute;
  inset: -6px;
  background: conic-gradient(from 0deg, transparent 0deg, transparent 275deg, var(--signal-glow) 360deg);
  opacity: 0.35;
}

.radar-orb.scanning .radar-sweep {
  opacity: 0.95;
  animation: sweep 2.2s linear infinite;
}

.radar-orb.warn .radar-sweep {
  background: conic-gradient(from 0deg, transparent 0deg, transparent 275deg, rgba(255, 176, 32, 0.45) 360deg);
}

.radar-core {
  position: relative;
  width: 10px;
  height: 10px;
  border-radius: 50%;
  background: var(--signal);
  box-shadow: 0 0 12px var(--signal);
}

.radar-orb.warn .radar-core { background: var(--amber); box-shadow: 0 0 12px var(--amber); }
.radar-orb.err .radar-core { background: var(--red); box-shadow: 0 0 12px var(--red); }

@keyframes sweep {
  to { transform: rotate(360deg); }
}

.eyebrow {
  font-family: var(--font-mono);
  font-size: 0.66rem;
  letter-spacing: 0.14em;
  color: var(--muted);
}

h1 {
  margin: 1px 0 0;
  font-family: var(--font-display);
  font-size: 1.38rem;
  font-weight: 800;
  letter-spacing: -0.025em;
  line-height: 1.1;
}

h2 {
  margin: 0;
  font-family: var(--font-display);
  font-size: 1rem;
  font-weight: 700;
  letter-spacing: -0.015em;
}

.top-actions {
  display: flex;
  align-items: center;
  gap: 8px;
}

.btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-height: 40px;
  padding: 0 15px;
  border-radius: 12px;
  font-family: var(--font-body);
  font-size: 0.88rem;
  font-weight: 600;
  text-decoration: none;
  cursor: pointer;
  border: 1px solid var(--hairline);
  transition: transform 0.14s ease, background 0.16s ease, border-color 0.16s ease;
}

.btn:active { transform: scale(0.97); }

.btn-signal {
  background: var(--signal);
  color: #041309;
  border-color: transparent;
  box-shadow: 0 6px 20px rgba(30, 215, 96, 0.22);
}

.btn-signal:hover { filter: brightness(1.06); }

.btn-metal {
  width: 40px;
  padding: 0;
  background: var(--panel);
  color: var(--text);
  font-size: 1.1rem;
}

.btn-metal:hover { background: var(--panel-2); border-color: var(--hairline-strong); }

.panel {
  background: linear-gradient(180deg, rgba(255, 255, 255, 0.02), transparent 60%), var(--panel);
  border: 1px solid var(--hairline);
  border-radius: 18px;
  padding: 18px;
}

.hero-deck {
  display: grid;
  grid-template-columns: 1.55fr 1fr;
  gap: 14px;
}

.radar-deck {
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  gap: 16px;
}

.deck-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.status-chip {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  padding: 5px 11px;
  border-radius: 999px;
  font-family: var(--font-mono);
  font-size: 0.72rem;
  font-weight: 600;
  letter-spacing: 0.06em;
  background: var(--panel-2);
  border: 1px solid var(--hairline);
}

.status-chip.ok { background: var(--signal-dim); color: #8ff5b0; border-color: rgba(30, 215, 96, 0.35); }
.status-chip.run { background: var(--cyan-dim); color: #9ae8ff; border-color: rgba(56, 214, 255, 0.35); }
.status-chip.warn { background: var(--amber-dim); color: #ffd479; border-color: rgba(255, 176, 32, 0.38); }
.status-chip.err { background: var(--red-dim); color: #ff9ea5; border-color: rgba(255, 84, 96, 0.4); }

.led {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: currentColor;
  box-shadow: 0 0 8px currentColor;
}

.mono-meta {
  font-family: var(--font-mono);
  font-size: 0.74rem;
  color: var(--muted);
}

.queue-hero {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 16px;
  flex-wrap: wrap;
}

.queue-figure {
  display: flex;
  align-items: baseline;
  gap: 6px;
  font-family: var(--font-mono);
  font-variant-numeric: tabular-nums;
}

.big-num {
  font-family: var(--font-display);
  font-size: clamp(2.1rem, 5vw, 2.9rem);
  font-weight: 800;
  letter-spacing: -0.04em;
  line-height: 1;
}

.big-denom {
  font-size: 1.05rem;
  color: var(--muted);
}

.queue-caption {
  display: flex;
  flex-direction: column;
  gap: 3px;
  text-align: right;
  margin-left: auto;
}

.queue-caption strong {
  font-size: 0.98rem;
  font-weight: 600;
}

.queue-caption span {
  font-size: 0.82rem;
  color: var(--muted);
}

.led-meter {
  display: grid;
  grid-template-columns: repeat(24, minmax(0, 1fr));
  gap: 5px;
  height: 18px;
}

.led-seg {
  border-radius: 4px;
  background: rgba(255, 255, 255, 0.06);
  border: 1px solid rgba(255, 255, 255, 0.04);
  transition: background 0.25s ease, box-shadow 0.25s ease;
}

.led-seg.lit {
  background: var(--signal);
  box-shadow: 0 0 10px rgba(30, 215, 96, 0.45);
}

.led-seg.lit.warn {
  background: var(--amber);
  box-shadow: 0 0 10px rgba(255, 176, 32, 0.45);
}

.led-seg.active {
  background: var(--cyan);
  box-shadow: 0 0 12px rgba(56, 214, 255, 0.65);
  animation: pulseSeg 1.2s ease-in-out infinite;
}

@keyframes pulseSeg {
  0%, 100% { opacity: 1; }
  50% { opacity: 0.35; }
}

.deck-foot {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  padding-top: 10px;
  border-top: 1px solid var(--hairline);
  flex-wrap: wrap;
}

.live-ticker {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.ticker-tag {
  font-family: var(--font-mono);
  font-size: 0.66rem;
  font-weight: 700;
  letter-spacing: 0.08em;
  padding: 2px 7px;
  border-radius: 6px;
  background: var(--panel-2);
  color: var(--signal);
  border: 1px solid var(--hairline);
  flex-shrink: 0;
}

.ticker-text {
  font-size: 0.84rem;
  color: var(--text);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.rack-panel {
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  gap: 12px;
}

.panel-title {
  font-family: var(--font-mono);
  font-size: 0.72rem;
  font-weight: 700;
  letter-spacing: 0.12em;
  color: var(--muted);
}

.channels {
  display: flex;
  flex-direction: column;
  gap: 9px;
}

.channel-row {
  background: var(--panel-2);
  border: 1px solid var(--hairline);
  border-radius: 13px;
  padding: 11px 13px;
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
}

.ch-left { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
.ch-name { font-family: var(--font-mono); font-size: 0.82rem; font-weight: 600; }
.ch-role { font-size: 0.74rem; color: var(--muted); }

.rack-foot {
  display: flex;
  justify-content: space-between;
  gap: 8px;
  padding-top: 8px;
  border-top: 1px solid var(--hairline);
  flex-wrap: wrap;
}

.metrics-strip {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 12px;
}

.metric-card {
  padding: 15px 16px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.metric-label {
  font-family: var(--font-mono);
  font-size: 0.67rem;
  letter-spacing: 0.1em;
  color: var(--muted);
}

.metric-val {
  font-family: var(--font-display);
  font-size: 1.75rem;
  font-weight: 800;
  letter-spacing: -0.03em;
  font-variant-numeric: tabular-nums;
}

.metric-val.accent { color: var(--signal); }
.metric-sub { font-size: 0.76rem; color: var(--muted); }

.console-section {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.console-bar {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.segmented {
  display: inline-flex;
  background: var(--panel);
  border: 1px solid var(--hairline);
  border-radius: 14px;
  padding: 4px;
  gap: 4px;
  max-width: 100%;
  overflow-x: auto;
}

.seg {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  background: transparent;
  color: var(--muted);
  border: none;
  border-radius: 10px;
  padding: 8px 13px;
  font-family: var(--font-body);
  font-size: 0.85rem;
  font-weight: 600;
  cursor: pointer;
  white-space: nowrap;
  transition: background 0.15s ease, color 0.15s ease;
}

.seg.active {
  background: var(--panel-2);
  color: var(--text);
  box-shadow: inset 0 0 0 1px var(--hairline-strong);
}

.seg-cnt {
  font-family: var(--font-mono);
  font-size: 0.7rem;
  padding: 1px 6px;
  border-radius: 999px;
  background: rgba(255, 255, 255, 0.07);
  color: var(--text);
}

.search-field {
  background: var(--panel);
  border: 1px solid var(--hairline);
  color: var(--text);
  border-radius: 12px;
  padding: 9px 13px;
  font-family: var(--font-body);
  font-size: 0.86rem;
  min-width: 220px;
}

.search-field:focus {
  outline: none;
  border-color: var(--signal);
}

.tab-panel { display: none; }
.tab-panel.active { display: block; }

.panel-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  margin-bottom: 12px;
  flex-wrap: wrap;
}

.feed-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.feed-row {
  display: grid;
  grid-template-columns: minmax(0, 1.4fr) minmax(0, 1fr) auto;
  align-items: center;
  gap: 12px;
  padding: 12px 14px;
  border-radius: 13px;
  background: var(--panel-2);
  border: 1px solid var(--hairline);
  transition: background 0.15s ease, border-color 0.15s ease;
}

.feed-row:hover {
  background: var(--panel-hover);
  border-color: var(--hairline-strong);
}

.row-main {
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
}

.row-title {
  font-weight: 600;
  font-size: 0.92rem;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.row-sub {
  font-size: 0.78rem;
  color: var(--muted);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.row-mid {
  font-family: var(--font-mono);
  font-size: 0.76rem;
  color: var(--muted);
}

.row-right {
  display: flex;
  align-items: center;
  gap: 8px;
  justify-content: flex-end;
}

a.sp-link {
  color: var(--text);
  text-decoration: none;
  border-bottom: 1px solid rgba(30, 215, 96, 0.35);
}

a.sp-link:hover {
  color: var(--signal);
  border-bottom-color: var(--signal);
}

.badge {
  display: inline-flex;
  align-items: center;
  padding: 3px 9px;
  border-radius: 999px;
  font-family: var(--font-mono);
  font-size: 0.7rem;
  font-weight: 600;
  white-space: nowrap;
}

.badge-ok { background: var(--signal-dim); color: #8ff5b0; }
.badge-warn { background: var(--amber-dim); color: #ffd479; }
.badge-err { background: var(--red-dim); color: #ff9ea5; }
.badge-info { background: var(--cyan-dim); color: #9ae8ff; }
.badge-muted { background: rgba(255, 255, 255, 0.07); color: var(--muted); }

.empty {
  text-align: center;
  padding: 26px 12px;
  color: var(--muted);
  font-size: 0.88rem;
}

.footer {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  color: var(--muted);
  font-size: 0.75rem;
  padding-top: 4px;
}

@media (max-width: 820px) {
  .hero-deck { grid-template-columns: 1fr; }
  .metrics-strip { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .queue-caption { text-align: left; margin-left: 0; }
}

@media (max-width: 600px) {
  .feed-row {
    grid-template-columns: 1fr auto;
    row-gap: 6px;
  }
  .row-mid {
    grid-column: 1 / -1;
    font-size: 0.73rem;
  }
  .search-field { width: 100%; min-width: 0; }
  .segmented { width: 100%; justify-content: space-between; }
  .seg { flex: 1; justify-content: center; padding: 8px 8px; font-size: 0.8rem; }
}
""".encode("utf-8")

APP_JS = """(function () {
  "use strict";

  const SPOTIFY_ID_RE = /^[A-Za-z0-9]{22}$/;
  const SEGMENTS = 24;
  let cachedArtists = [];
  let pollTimer = null;
  let currentPollMs = 30000;

  function initMeter() {
    const meter = document.getElementById("ledMeter");
    if (!meter || meter.childElementCount > 0) return;
    for (let i = 0; i < SEGMENTS; i += 1) {
      const seg = document.createElement("span");
      seg.className = "led-seg";
      meter.appendChild(seg);
    }
  }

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

  function fmtAgo(ts) {
    if (!ts || ts <= 0) return "не проверялся";
    const diff = Math.max(0, Math.floor(Date.now() / 1000 - ts));
    if (diff < 60) return "только что";
    if (diff < 3600) return Math.floor(diff / 60) + "м назад";
    if (diff < 86400) return Math.floor(diff / 3600) + "ч назад";
    return Math.floor(diff / 86400) + "д назад";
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

  function renderMeter(ratio, isRunning, isWarn) {
    initMeter();
    const clamped = Math.max(0, Math.min(1, ratio));
    const litCount = Math.round(clamped * SEGMENTS);
    const meter = document.getElementById("ledMeter");
    meter.setAttribute("aria-valuenow", String(Math.round(clamped * 100)));
    const segs = meter.children;
    for (let i = 0; i < segs.length; i += 1) {
      segs[i].className = "led-seg";
      if (i < litCount) {
        segs[i].classList.add("lit");
        if (isWarn) segs[i].classList.add("warn");
      } else if (isRunning && i === litCount) {
        segs[i].classList.add("active");
      }
    }
  }

  function renderHero(data) {
    const health = data.health || {};
    const queue = data.queue || {};
    const progress = health.scan_progress || null;
    const status = String(health.last_scan_status || "initializing").toLowerCase();
    const nowSec = Date.now() / 1000;

    const orb = document.getElementById("radarOrb");
    const chip = document.getElementById("statusChip");
    const label = document.getElementById("statusLabel");
    const bigNum = document.getElementById("queueBigNum");
    const bigDenom = document.getElementById("queueBigDenom");
    const headline = document.getElementById("queueHeadline");
    const subline = document.getElementById("queueSubline");
    const tickerTag = document.getElementById("tickerTag");
    const tickerText = document.getElementById("tickerText");
    const countdown = document.getElementById("nextScanCountdown");

    orb.className = "radar-orb";
    chip.className = "status-chip";

    const totalArtists = queue.artists_total || 0;
    const freshArtists = queue.artists_fresh || 0;
    const dueArtists = queue.artists_due || 0;

    if (status === "running") {
      orb.classList.add("scanning");
      chip.classList.add("run");
      label.textContent = "СКАНИРОВАНИЕ";
      const done = progress && progress.total > 0 ? progress.done : freshArtists;
      const tot = progress && progress.total > 0 ? progress.total : totalArtists;
      const rem = Math.max(0, tot - done);
      bigNum.textContent = String(done);
      bigDenom.textContent = "/ " + tot;
      headline.textContent = "Осталось проверить: " + rem + " арт.";
      subline.textContent = progress
        ? "В этом проходе: +" + (progress.new_releases || 0) + " рел. / +" + (progress.tracks_added || 0) + " треков"
        : "Обрабатываем очередь артистов...";
      tickerTag.textContent = "В РАБОТЕ";
      tickerText.textContent = (progress && progress.current_artist)
        ? progress.current_artist
        : "Загружаем список подписок...";
      countdown.textContent = "LIVE · 5s";
      renderMeter(tot > 0 ? done / tot : 0.15, true, false);
    } else if (status === "rate_limited") {
      orb.classList.add("warn");
      chip.classList.add("warn");
      label.textContent = "ПАУЗА 429";
      const remSec = (health.blocked_until || 0) - nowSec;
      bigNum.textContent = String(freshArtists);
      bigDenom.textContent = "/ " + totalArtists;
      headline.textContent = dueArtists > 0
        ? "В очереди ждут: " + dueArtists + " арт."
        : "Все артисты обновлены";
      subline.textContent = remSec > 0
        ? "Возобновление через " + fmtDuration(remSec)
        : (health.last_error || "Ожидает следующего окна");
      tickerTag.textContent = "ЛИМИТ";
      tickerText.textContent = health.last_error || "Spotify 429 cooldown";
      countdown.textContent = remSec > 0 ? "до старта " + fmtDuration(remSec) : "готов к запуску";
      renderMeter(totalArtists > 0 ? freshArtists / totalArtists : 0, false, true);
    } else if (status === "ok") {
      chip.classList.add("ok");
      label.textContent = "ГОТОВ · ONLINE";
      bigNum.textContent = String(freshArtists);
      bigDenom.textContent = "/ " + totalArtists;
      headline.textContent = dueArtists === 0
        ? "Очередь пуста — всё актуально"
        : "В очереди на след. скан: " + dueArtists + " арт.";
      subline.textContent = "Последний полный скан: " + fmtDateTime(health.last_success_ts);
      tickerTag.textContent = "РАСПИСАНИЕ";
      tickerText.textContent = "Автоскан каждый день в " + (health.run_time || "04:15") + " (Kyiv)";
      countdown.textContent = "окно " + (queue.scan_interval_hours || 20) + "ч";
      renderMeter(totalArtists > 0 ? freshArtists / totalArtists : 1, false, false);
    } else {
      orb.classList.add("err");
      chip.classList.add("err");
      label.textContent = status.toUpperCase();
      bigNum.textContent = String(freshArtists);
      bigDenom.textContent = "/ " + totalArtists;
      headline.textContent = "Требуется внимание";
      subline.textContent = health.last_error || "Проверьте логи контейнера";
      tickerTag.textContent = "ОШИБКА";
      tickerText.textContent = health.last_error || "—";
      countdown.textContent = "—";
      renderMeter(0, false, true);
    }

    document.getElementById("scheduleMeta").textContent =
      (health.run_time || "04:15") + " · " + (health.market || "UA");
    document.getElementById("appearsOnMeta").textContent =
      "appears_on: раз в " + (queue.appears_on_interval_days || 3) + " дн.";
    document.getElementById("lastSuccessMeta").textContent =
      "успех: " + fmtDateTime(health.last_success_ts);
  }

  function renderReaders(readers) {
    const wrap = document.getElementById("readersList");
    wrap.textContent = "";
    const nowSec = Date.now() / 1000;
    let activeCount = 0;

    (readers || []).forEach(function (r, idx) {
      const row = document.createElement("div");
      row.className = "channel-row";

      const left = document.createElement("div");
      left.className = "ch-left";
      const name = document.createElement("div");
      name.className = "ch-name";
      name.textContent = "CH-0" + (idx + 1) + " · " + (r.label || r.slot_id);
      const role = document.createElement("div");
      role.className = "ch-role";
      role.textContent = (r.role === "primary" || r.role === "oauth_relay")
        ? "OAuth + запись плейлиста"
        : "Каталог (Client Credentials)";
      left.appendChild(name);
      left.appendChild(role);

      const rem = (r.blocked_until || 0) - nowSec;
      let badge;
      if (rem > 0) {
        badge = makeBadge("429 · " + fmtDuration(rem), "warn");
      } else {
        activeCount += 1;
        badge = makeBadge("ONLINE", "ok");
      }

      row.appendChild(left);
      row.appendChild(badge);
      wrap.appendChild(row);
    });

    const total = (readers || []).length;
    document.getElementById("readersRatio").textContent = activeCount + " / " + total + " активны";
  }

  function renderQueue(queue) {
    const wrap = document.getElementById("queueList");
    wrap.textContent = "";
    const nextUp = (queue && queue.next_up) || [];
    const due = (queue && queue.artists_due) || 0;
    document.getElementById("tabCntQueue").textContent = String(due);

    if (!nextUp.length) {
      const div = document.createElement("div");
      div.className = "empty";
      div.textContent = "База артистов пока пуста";
      wrap.appendChild(div);
      return;
    }

    nextUp.forEach(function (a, idx) {
      const row = document.createElement("div");
      row.className = "feed-row";

      const main = document.createElement("div");
      main.className = "row-main";
      const title = document.createElement("div");
      title.className = "row-title";
      title.appendChild(document.createTextNode("#" + (idx + 1) + "  "));
      title.appendChild(makeSpotifyLink("artist", a.artist_id, a.artist_name || a.artist_id));
      const sub = document.createElement("div");
      sub.className = "row-sub";
      sub.textContent = "Последний скан: " + fmtAgo(a.last_scanned_at) + " (" + fmtDateTime(a.last_scanned_at) + ")";
      main.appendChild(title);
      main.appendChild(sub);

      const mid = document.createElement("div");
      mid.className = "row-mid";
      mid.textContent = !a.is_fully_seeded ? "полная загрузка" : "мониторинг";

      const right = document.createElement("div");
      right.className = "row-right";
      right.appendChild(
        a.is_due ? makeBadge("В ОЧЕРЕДИ", "info") : makeBadge("АКТУАЛЕН", "ok")
      );

      row.appendChild(main);
      row.appendChild(mid);
      row.appendChild(right);
      wrap.appendChild(row);
    });
  }

  function renderReleases(releases) {
    const wrap = document.getElementById("releasesList");
    wrap.textContent = "";
    const list = releases || [];
    document.getElementById("tabCntRel").textContent = String(list.length);
    document.getElementById("releasesCount").textContent = list.length + " последних";

    if (!list.length) {
      const div = document.createElement("div");
      div.className = "empty";
      div.textContent = "Пока нет добавленных релизов";
      wrap.appendChild(div);
      return;
    }

    list.forEach(function (rel) {
      const row = document.createElement("div");
      row.className = "feed-row";

      const main = document.createElement("div");
      main.className = "row-main";
      const title = document.createElement("div");
      title.className = "row-title";
      title.appendChild(makeSpotifyLink("album", rel.release_id, rel.release_name || rel.release_id));
      const sub = document.createElement("div");
      sub.className = "row-sub";
      sub.appendChild(makeSpotifyLink("artist", rel.artist_id, rel.artist_name || rel.artist_id));
      sub.appendChild(document.createTextNode(" · выход " + (rel.release_date || "—")));
      main.appendChild(title);
      main.appendChild(sub);

      const mid = document.createElement("div");
      mid.className = "row-mid";
      mid.textContent = "добавлен " + fmtDateTime(rel.added_at);

      const right = document.createElement("div");
      right.className = "row-right";
      right.appendChild(makeBadge(rel.source_group || "release", "muted"));
      right.appendChild(makeBadge("+" + (rel.track_count || 0) + " тр.", "ok"));

      row.appendChild(main);
      row.appendChild(mid);
      row.appendChild(right);
      wrap.appendChild(row);
    });
  }

  function renderRuns(runs) {
    const wrap = document.getElementById("runsList");
    wrap.textContent = "";
    const list = runs || [];
    document.getElementById("runsCount").textContent = "последние " + list.length;

    if (!list.length) {
      const div = document.createElement("div");
      div.className = "empty";
      div.textContent = "История появится после завершения текущего скана";
      wrap.appendChild(div);
      return;
    }

    list.forEach(function (run) {
      const row = document.createElement("div");
      row.className = "feed-row";

      const main = document.createElement("div");
      main.className = "row-main";
      const title = document.createElement("div");
      title.className = "row-title";
      title.textContent = fmtDateTime(run.started_at) + " · " + fmtDuration(run.duration_sec);
      const sub = document.createElement("div");
      sub.className = "row-sub";
      sub.textContent =
        "Артистов: " + (run.artists_checked || 0) + "/" + (run.artists_total || 0) +
        " · Новых релизов: " + (run.new_releases || 0) +
        " · Треков: +" + (run.tracks_added || 0);
      main.appendChild(title);
      main.appendChild(sub);

      const mid = document.createElement("div");
      mid.className = "row-mid";
      mid.textContent = "429: " + (run.rate_limits_429 || 0) + " · err: " + (run.errors || 0);

      const right = document.createElement("div");
      right.className = "row-right";
      right.appendChild(outcomeBadge(run.outcome));

      row.appendChild(main);
      row.appendChild(mid);
      row.appendChild(right);
      wrap.appendChild(row);
    });
  }

  function renderArtists(filterText) {
    const wrap = document.getElementById("artistsList");
    wrap.textContent = "";
    const q = String(filterText || "").trim().toLowerCase();
    const list = q
      ? cachedArtists.filter(function (a) {
          return (a.artist_name || a.artist_id || "").toLowerCase().indexOf(q) !== -1;
        })
      : cachedArtists;

    document.getElementById("artistsCount").textContent = list.length + " из " + cachedArtists.length;

    if (!list.length) {
      const div = document.createElement("div");
      div.className = "empty";
      div.textContent = "Ничего не найдено";
      wrap.appendChild(div);
      return;
    }

    list.forEach(function (a) {
      const row = document.createElement("div");
      row.className = "feed-row";

      const main = document.createElement("div");
      main.className = "row-main";
      const title = document.createElement("div");
      title.className = "row-title";
      title.appendChild(makeSpotifyLink("artist", a.artist_id, a.artist_name || a.artist_id));
      const sub = document.createElement("div");
      sub.className = "row-sub";
      const base = a.baseline_date && a.baseline_date !== "0000-00-00" ? a.baseline_date : "—";
      sub.textContent = "Скан: " + fmtAgo(a.last_scanned_at) + " · послед. релиз: " + base;
      main.appendChild(title);
      main.appendChild(sub);

      const mid = document.createElement("div");
      mid.className = "row-mid";
      mid.textContent = "релизов в базе: " + (a.seen_count || 0);

      const right = document.createElement("div");
      right.className = "row-right";
      if ((a.added_count || 0) > 0) {
        right.appendChild(makeBadge("+" + a.added_count + " тр.", "ok"));
      } else {
        right.appendChild(makeBadge("0 тр.", "muted"));
      }

      row.appendChild(main);
      row.appendChild(mid);
      row.appendChild(right);
      wrap.appendChild(row);
    });
  }

  function scheduleNextPoll(isRunning) {
    const desired = isRunning ? 5000 : 30000;
    if (pollTimer && currentPollMs === desired) return;
    if (pollTimer) clearInterval(pollTimer);
    currentPollMs = desired;
    pollTimer = setInterval(loadStats, currentPollMs);
  }

  async function loadStats() {
    try {
      const resp = await fetch("/api/stats", { cache: "no-store" });
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      const data = await resp.json();

      const summary = data.summary || {};
      const queue = data.queue || {};
      const health = data.health || {};

      const pl = document.getElementById("playlistLink");
      if (summary.playlist_url) {
        pl.href = summary.playlist_url;
        pl.style.display = "inline-flex";
      } else {
        pl.style.display = "none";
      }

      document.getElementById("kpiArtists").textContent = String(summary.artists_total || 0);
      document.getElementById("kpiSeeded").textContent =
        "проиндексировано: " + (summary.artists_seeded || 0);
      document.getElementById("kpiDue").textContent = String(queue.artists_due || 0);
      document.getElementById("kpiFreshSub").textContent =
        "актуальны: " + (queue.artists_fresh || 0) + " из " + (queue.artists_total || 0);
      document.getElementById("kpiSeen").textContent = String(summary.seen_releases_total || 0);
      document.getElementById("kpiTracks").textContent = String(summary.added_tracks_total || 0);
      document.getElementById("kpiRecentReleases").textContent =
        "релизов добавлено: " + ((data.recent_releases || []).length);

      renderHero(data);
      renderReaders(data.readers);
      renderQueue(queue);
      renderReleases(data.recent_releases);
      renderRuns(data.recent_runs);
      cachedArtists = data.artists || [];
      renderArtists(document.getElementById("artistSearch").value);
      document.getElementById("updatedAt").textContent = "sync " + fmtDateTime(Date.now() / 1000);

      scheduleNextPoll(String(health.last_scan_status || "").toLowerCase() === "running");
    } catch (err) {
      document.getElementById("statusLabel").textContent = "OFFLINE";
      document.getElementById("queueHeadline").textContent = "Нет связи с API";
      document.getElementById("queueSubline").textContent = String(err);
    }
  }

  document.querySelectorAll(".seg").forEach(function (btn) {
    btn.addEventListener("click", function () {
      const target = btn.getAttribute("data-tab");
      document.querySelectorAll(".seg").forEach(function (b) { b.classList.remove("active"); });
      document.querySelectorAll(".tab-panel").forEach(function (p) { p.classList.remove("active"); });
      btn.classList.add("active");
      const panel = document.getElementById("panel-" + target);
      if (panel) panel.classList.add("active");
      const search = document.getElementById("artistSearch");
      search.hidden = target !== "artists";
    });
  });

  document.getElementById("artistSearch").addEventListener("input", function (e) {
    renderArtists(e.target.value);
  });

  document.getElementById("refreshBtn").addEventListener("click", loadStats);

  initMeter();
  loadStats();
})();
""".encode("utf-8")

ASSET_VERSION = hashlib.sha256(STYLE_CSS + APP_JS).hexdigest()[:10]
INDEX_HTML = INDEX_HTML.replace(b"__ASSET_V__", ASSET_VERSION.encode("ascii"))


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
        slot_id = f"reader_{cid[:8]}"
        has_oauth = (config.data_dir / f".cache_{slot_id}").exists()
        descriptors.append(
            {
                "slot_id": slot_id,
                "label": f"reader-{idx} ({_mask_client_id(cid)})",
                "role": "oauth_relay" if has_oauth else "reader",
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
    """Read live statistics, queue state, and scan progress using strict PRAGMA query_only."""
    health = _read_health_file(config.health_file)
    readers_meta = _build_reader_descriptors(config)
    playlist_url = f"https://open.spotify.com/playlist/{config.playlist_id}"
    now_ts = time.time()
    interval_sec = config.scan_interval_hours * 3600.0

    base_health = {
        "heartbeat_ts": health.get("heartbeat_ts"),
        "last_scan_status": health.get("last_scan_status", "initializing"),
        "last_scan_ts": health.get("last_scan_ts"),
        "last_success_ts": health.get("last_success_ts"),
        "last_error": health.get("last_error"),
        "scan_progress": health.get("scan_progress"),
        "blocked_until": 0.0,
        "run_time": config.run_time,
        "market": config.spotify_market or "global",
    }

    empty_queue = {
        "artists_total": 0,
        "artists_due": 0,
        "artists_fresh": 0,
        "scan_interval_hours": config.scan_interval_hours,
        "appears_on_interval_days": config.appears_on_interval_days,
        "next_up": [],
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
            "queue": empty_queue,
            "readers": [{**r, "blocked_until": 0.0} for r in readers_meta],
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

        readers = [
            {
                **r,
                "blocked_until": _meta_float(f"reader_blocked_until:{r['slot_id']}"),
            }
            for r in readers_meta
        ]
        oauth_readers = [r for r in readers if r["role"] in {"primary", "oauth_relay"}]
        if oauth_readers and any(now_ts >= r["blocked_until"] for r in oauth_readers):
            base_health["blocked_until"] = 0.0
        elif oauth_readers:
            base_health["blocked_until"] = min(r["blocked_until"] for r in oauth_readers)
        else:
            base_health["blocked_until"] = max(
                _meta_float("blocked_until"),
                _meta_float("reader_blocked_until:primary"),
            )

        artists_total = int(
            conn.execute("SELECT COUNT(*) AS cnt FROM artists").fetchone()["cnt"]
        )
        artists_seeded = int(
            conn.execute(
                "SELECT COUNT(*) AS cnt FROM artists WHERE is_fully_seeded = 1"
            ).fetchone()["cnt"]
        )
        due_cutoff = now_ts - interval_sec
        artists_due = int(
            conn.execute(
                "SELECT COUNT(*) AS cnt FROM artists WHERE is_fully_seeded = 0 OR last_scanned_at <= ?",
                (due_cutoff,),
            ).fetchone()["cnt"]
        )
        artists_fresh = max(0, artists_total - artists_due)

        next_up_rows = conn.execute(
            """
            SELECT artist_id, artist_name, is_fully_seeded, last_scanned_at
            FROM artists
            ORDER BY is_fully_seeded ASC, last_scanned_at ASC, artist_name COLLATE NOCASE ASC
            LIMIT 15
            """
        ).fetchall()
        next_up = [
            {
                "artist_id": row["artist_id"],
                "artist_name": row["artist_name"],
                "is_fully_seeded": bool(row["is_fully_seeded"]),
                "last_scanned_at": float(row["last_scanned_at"]),
                "is_due": (not bool(row["is_fully_seeded"]))
                or (float(row["last_scanned_at"]) <= due_cutoff),
            }
            for row in next_up_rows
        ]

        seen_total = int(
            conn.execute("SELECT COUNT(*) AS cnt FROM seen_releases").fetchone()["cnt"]
        )
        tracks_total = int(
            conn.execute("SELECT COUNT(*) AS cnt FROM added_tracks").fetchone()["cnt"]
        )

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
            "queue": {
                "artists_total": artists_total,
                "artists_due": artists_due,
                "artists_fresh": artists_fresh,
                "scan_interval_hours": config.scan_interval_hours,
                "appears_on_interval_days": config.appears_on_interval_days,
                "next_up": next_up,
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
