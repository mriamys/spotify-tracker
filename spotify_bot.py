"""Spotify Tracker — automated daily monitor for new releases from followed artists."""

from __future__ import annotations

import argparse
import calendar
import email.utils
import json
import logging
import os
import re
import signal
import sys
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Mapping

import requests
import schedule
import spotipy
from dotenv import load_dotenv
from spotipy.oauth2 import SpotifyOAuth, SpotifyOauthError

from state_store import ArtistRecord, StateStore, write_health_atomic

SCOPE = "user-follow-read playlist-modify-public playlist-modify-private"
ALL_RELEASE_GROUPS: tuple[str, ...] = ("album", "single", "appears_on")
PRIMARY_RELEASE_GROUPS: tuple[str, ...] = ("album", "single")
SPOTIFY_MAX_ALBUMS_PAGE_LIMIT = 10  # Spotify Feb 2026 Dev Mode max page size
SPOTIFY_MAX_TRACKS_PAGE_LIMIT = 50
PLAYLIST_ADD_CHUNK_SIZE = 50  # Spotify API allows up to 100 URIs/request; 50 is conservative
LOOKBACK_WINDOW_DAYS = 30
AUTH_ALERT_COOLDOWN_SEC = 86400
PLAYLIST_LIMIT_ALERT_COOLDOWN_SEC = 7 * 86400

_PLAYLIST_ID_RE = re.compile(r"^[A-Za-z0-9]{22}$")
_PLAYLIST_URL_RE = re.compile(r"playlist[/:]([A-Za-z0-9]{22})")
_RUN_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_PLACEHOLDER_MARKERS = (
    "your_spotify_",
    "сюда_вставь_",
    "ваш_spotify_",
    "id_вашего_",
    "placeholder",
)

logger = logging.getLogger("spotify_tracker")


class AuthError(RuntimeError):
    """Raised when Spotify OAuth token is missing, expired, or revoked."""


class RateLimitAction(str, Enum):
    RETRY = "RETRY"
    STOP = "STOP"
    SHUTDOWN = "SHUTDOWN"
    NOT_RATE_LIMIT = "NOT_RATE_LIMIT"


@dataclass(frozen=True)
class Config:
    client_id: str
    client_secret: str
    redirect_uri: str
    playlist_id: str
    data_dir: Path
    state_db: Path
    legacy_state_json: Path
    cache_path: Path
    health_file: Path
    run_time: str = "04:15"
    safe_delay: float = 5.0
    request_delay: float = 0.5
    scan_interval_hours: float = 20.0
    max_scan_duration_sec: int = 14400
    max_retry_after_sec: int = 3600
    max_rate_limits_per_run: int = 30
    max_consecutive_errors: int = 10
    spotify_market: str | None = "UA"
    monitor_limit_per_type: int = 10
    new_artist_policy: str = "all"
    appears_on_interval_days: int = 1
    playlist_warn_threshold: int = 9000
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None
    alert_webhook_url: str | None = None
    log_level: str = "INFO"


def _clean_env_value(raw: str | None) -> str:
    if raw is None:
        return ""
    val = raw.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in {'"', "'"}:
        val = val[1:-1].strip()
    return val


def _is_placeholder(value: str) -> bool:
    lower = value.lower()
    return any(marker in lower for marker in _PLACEHOLDER_MARKERS)


def normalize_playlist_id(raw: str) -> str:
    """Extract and validate a 22-character Spotify playlist ID from raw ID, URI, or URL."""
    cleaned = _clean_env_value(raw)
    if _PLAYLIST_ID_RE.match(cleaned):
        return cleaned
    match = _PLAYLIST_URL_RE.search(cleaned)
    if match:
        return match.group(1)
    raise ValueError(
        f"Invalid PLAYLIST_ID '{cleaned}': expected 22-character Spotify ID, URI, or share URL."
    )


def _validate_new_artist_policy(policy: str) -> str:
    lower = policy.strip().lower()
    if lower in {"all", "baseline", "latest"}:
        return lower
    if lower.startswith("days:"):
        days_str = lower.split(":", 1)[1]
        if days_str.isdigit() and int(days_str) >= 1:
            return lower
    raise ValueError(
        f"Invalid NEW_ARTIST_POLICY '{policy}': expected 'all', 'baseline', 'latest', or 'days:<N>'."
    )


def load_config(env: Mapping[str, str] | None = None) -> Config:
    """Load and strictly validate runtime configuration from environment variables."""
    source = os.environ if env is None else env

    required_keys = (
        "SPOTIPY_CLIENT_ID",
        "SPOTIPY_CLIENT_SECRET",
        "SPOTIPY_REDIRECT_URI",
        "PLAYLIST_ID",
    )
    missing: list[str] = []
    values: dict[str, str] = {}
    for key in required_keys:
        val = _clean_env_value(source.get(key))
        if not val or _is_placeholder(val):
            missing.append(key)
        else:
            values[key] = val

    if missing:
        raise ValueError(
            f"Missing or placeholder environment variables: {', '.join(missing)}"
        )

    playlist_id = normalize_playlist_id(values["PLAYLIST_ID"])

    run_time = _clean_env_value(source.get("RUN_TIME")) or "04:15"
    if not _RUN_TIME_RE.match(run_time):
        raise ValueError(f"Invalid RUN_TIME '{run_time}': expected HH:MM (00:00-23:59).")

    def _parse_float(key: str, default: float, min_val: float = 0.0) -> float:
        raw = _clean_env_value(source.get(key))
        val = default if not raw else float(raw)
        if val < min_val:
            raise ValueError(f"{key} must be >= {min_val}, got {val}")
        return val

    def _parse_int(key: str, default: int, min_val: int = 1) -> int:
        raw = _clean_env_value(source.get(key))
        val = default if not raw else int(raw)
        if val < min_val:
            raise ValueError(f"{key} must be >= {min_val}, got {val}")
        return val

    data_dir = Path(_clean_env_value(source.get("DATA_DIR")) or ".")
    state_db = Path(_clean_env_value(source.get("STATE_DB")) or str(data_dir / "state.db"))
    legacy_state_json = Path(
        _clean_env_value(source.get("STATE_FILE")) or str(data_dir / "bot_state.json")
    )
    cache_path = Path(
        _clean_env_value(source.get("SPOTIFY_CACHE_PATH")) or str(data_dir / ".cache")
    )
    health_file = Path(
        _clean_env_value(source.get("HEALTH_FILE")) or str(data_dir / "health.json")
    )

    raw_market = source.get("SPOTIFY_MARKET")
    if raw_market is None:
        spotify_market: str | None = "UA"
    else:
        cleaned_market = _clean_env_value(raw_market)
        spotify_market = None if cleaned_market.lower() in {"", "none", "null"} else cleaned_market

    new_artist_policy = _validate_new_artist_policy(
        _clean_env_value(source.get("NEW_ARTIST_POLICY")) or "all"
    )

    tg_token = _clean_env_value(source.get("TELEGRAM_BOT_TOKEN")) or None
    tg_chat = _clean_env_value(source.get("TELEGRAM_CHAT_ID")) or None
    webhook_url = _clean_env_value(source.get("ALERT_WEBHOOK_URL")) or None
    log_level = (_clean_env_value(source.get("LOG_LEVEL")) or "INFO").upper()

    return Config(
        client_id=values["SPOTIPY_CLIENT_ID"],
        client_secret=values["SPOTIPY_CLIENT_SECRET"],
        redirect_uri=values["SPOTIPY_REDIRECT_URI"],
        playlist_id=playlist_id,
        data_dir=data_dir,
        state_db=state_db,
        legacy_state_json=legacy_state_json,
        cache_path=cache_path,
        health_file=health_file,
        run_time=run_time,
        safe_delay=_parse_float("SAFE_DELAY", 5.0, 0.0),
        request_delay=_parse_float("REQUEST_DELAY", 0.5, 0.0),
        scan_interval_hours=_parse_float("SCAN_INTERVAL_HOURS", 20.0, 0.0),
        max_scan_duration_sec=_parse_int("MAX_SCAN_DURATION_SEC", 14400, 60),
        max_retry_after_sec=_parse_int("MAX_RETRY_AFTER_SEC", 3600, 60),
        max_rate_limits_per_run=_parse_int("MAX_RATE_LIMITS_PER_RUN", 30, 1),
        max_consecutive_errors=_parse_int("MAX_CONSECUTIVE_ERRORS", 10, 1),
        spotify_market=spotify_market,
        monitor_limit_per_type=_parse_int("MONITOR_LIMIT_PER_TYPE", 10, 1),
        new_artist_policy=new_artist_policy,
        appears_on_interval_days=_parse_int("APPEARS_ON_INTERVAL_DAYS", 1, 1),
        playlist_warn_threshold=_parse_int("PLAYLIST_WARN_THRESHOLD", 9000, 100),
        telegram_bot_token=tg_token,
        telegram_chat_id=tg_chat,
        alert_webhook_url=webhook_url,
        log_level=log_level,
    )


def configure_logging(level: str = "INFO") -> None:
    """Configure structured single-line logging to stdout."""
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    logging.basicConfig(
        level=numeric_level,
        stream=sys.stdout,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
        force=True,
    )


# ==================== PURE HELPERS ====================


def parse_retry_after(
    headers: Mapping[str, Any] | None,
    *,
    default: int = 60,
    buffer_sec: int = 5,
    now_ts: float | None = None,
) -> int:
    """Parse HTTP Retry-After header (int, float, or RFC-9110 HTTP-date) defensively."""
    raw: Any = None
    if headers:
        for key, value in headers.items():
            if str(key).lower() == "retry-after":
                raw = value
                break

    if raw is None or str(raw).strip() == "":
        return max(0, default) + buffer_sec

    text = str(raw).strip()
    try:
        seconds = int(float(text))
        return max(0, seconds) + buffer_sec
    except (TypeError, ValueError):
        pass

    try:
        dt = email.utils.parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        current = time.time() if now_ts is None else now_ts
        delta = int(dt.timestamp() - current)
        return max(0, delta) + buffer_sec
    except (TypeError, ValueError, OverflowError):
        return max(0, default) + buffer_sec


def normalize_release_date(
    release_date: str | None, precision: str | None = None
) -> tuple[str, str]:
    """
    Normalize Spotify release_date into (floor_iso, ceil_iso) YYYY-MM-DD bounds.

    Handles 'day' ('2026-05-14'), 'month' ('2026-05'), 'year' ('2026'), and missing/invalid dates.
    """
    if not release_date or not isinstance(release_date, str):
        return "0000-00-00", "0000-00-00"

    cleaned = release_date.strip()
    parts = cleaned.split("-")
    prec = (precision or "").strip().lower()

    try:
        year = int(parts[0])
        if not (1 <= year <= 9999):
            return "0000-00-00", "0000-00-00"

        if prec == "year" or len(parts) == 1:
            return f"{year:04d}-01-01", f"{year:04d}-12-31"

        month = int(parts[1])
        if not (1 <= month <= 12):
            return f"{year:04d}-01-01", f"{year:04d}-12-31"

        last_day = calendar.monthrange(year, month)[1]
        if prec == "month" or len(parts) == 2:
            return f"{year:04d}-{month:02d}-01", f"{year:04d}-{month:02d}-{last_day:02d}"

        day = int(parts[2])
        if not (1 <= day <= last_day):
            return f"{year:04d}-{month:02d}-01", f"{year:04d}-{month:02d}-{last_day:02d}"

        iso = f"{year:04d}-{month:02d}-{day:02d}"
        return iso, iso
    except (ValueError, IndexError):
        return "0000-00-00", "0000-00-00"


def subtract_days_iso(iso_date: str, days: int) -> str:
    """Subtract `days` from an ISO YYYY-MM-DD date string safely."""
    try:
        parsed = date.fromisoformat(iso_date)
        return (parsed - timedelta(days=days)).isoformat()
    except ValueError:
        return "0000-00-00"


def chunk_uris(track_uris: list[str], chunk_size: int = PLAYLIST_ADD_CHUNK_SIZE) -> list[list[str]]:
    """Split a list of track URIs into fixed-size chunks."""
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")
    return [track_uris[i : i + chunk_size] for i in range(0, len(track_uris), chunk_size)]


def select_release_track_uris(
    source_group: str,
    release: Mapping[str, Any],
    tracks: list[Mapping[str, Any]],
    artist_id: str,
) -> list[str]:
    """
    Filter release tracks according to release type and source group rules.

    - Skips compilations unconditionally.
    - For appears_on (detected via authoritative source_group OR album_group), keeps only tracks
      where artist_id is explicitly credited.
    - Drops None and non-Spotify track URIs (e.g. spotify:local:).
    """
    album_type = (release.get("album_type") or "").lower()
    if album_type == "compilation":
        return []

    album_group = (release.get("album_group") or "").lower()
    is_appears_on = source_group == "appears_on" or album_group == "appears_on"

    selected: list[str] = []
    for track in tracks:
        if not isinstance(track, Mapping):
            continue
        uri = track.get("uri")
        if not isinstance(uri, str) or not uri.startswith("spotify:track:"):
            continue
        if is_appears_on:
            artists = track.get("artists") or []
            if not any(
                isinstance(a, Mapping) and a.get("id") == artist_id for a in artists
            ):
                continue
        selected.append(uri)

    return list(dict.fromkeys(selected))


# ==================== ALERTING & WAIT HELPERS ====================


def wait_interruptible(
    seconds: float,
    shutdown_event: threading.Event | None = None,
    *,
    wait_fn: Callable[[float], Any] | None = None,
) -> bool:
    """
    Sleep up to `seconds`, waking immediately if `shutdown_event` is set.

    Returns True if interrupted by shutdown, False otherwise.
    """
    if seconds <= 0:
        return bool(shutdown_event and shutdown_event.is_set())
    if shutdown_event is not None:
        return shutdown_event.wait(timeout=seconds)
    if wait_fn is not None:
        wait_fn(seconds)
        return False
    time.sleep(seconds)
    return False


def send_alert(config: Config, severity: str, title: str, message: str) -> None:
    """Send out-of-band failure alert to Telegram and/or generic webhook without raising."""
    timestamp = datetime.now(timezone.utc).isoformat()
    if config.telegram_bot_token and config.telegram_chat_id:
        tg_url = f"https://api.telegram.org/bot{config.telegram_bot_token}/sendMessage"
        text = f"[{severity}] Spotify Tracker — {title}\n{message}"
        try:
            resp = requests.post(
                tg_url,
                json={"chat_id": config.telegram_chat_id, "text": text},
                timeout=10,
            )
            if resp.status_code >= 400:
                logger.warning(
                    "telegram_alert_failed status=%d body=%s",
                    resp.status_code,
                    resp.text[:200],
                )
        except Exception as exc:
            safe_err = str(exc).replace(config.telegram_bot_token, "<redacted>")
            logger.warning("telegram_alert_exception error=%s", safe_err)

    if config.alert_webhook_url:
        try:
            resp = requests.post(
                config.alert_webhook_url,
                json={
                    "service": "spotify-tracker",
                    "severity": severity,
                    "title": title,
                    "message": message,
                    "timestamp": timestamp,
                },
                timeout=10,
            )
            if resp.status_code >= 400:
                logger.warning(
                    "webhook_alert_failed status=%d body=%s",
                    resp.status_code,
                    resp.text[:200],
                )
        except Exception as exc:
            safe_err = str(exc).replace(config.alert_webhook_url, "<redacted>")
            logger.warning("webhook_alert_exception error=%s", safe_err)


# ==================== SPOTIFY CLIENT & API WRAPPERS ====================


def create_spotify_client(config: Config) -> spotipy.Spotify:
    """Create Spotipy client with internal retries disabled so we control rate-limit behavior."""
    config.cache_path.parent.mkdir(parents=True, exist_ok=True)
    auth_manager = SpotifyOAuth(
        client_id=config.client_id,
        client_secret=config.client_secret,
        redirect_uri=config.redirect_uri,
        scope=SCOPE,
        open_browser=False,
        cache_handler=spotipy.cache_handler.CacheFileHandler(
            cache_path=str(config.cache_path)
        ),
    )
    return spotipy.Spotify(
        auth_manager=auth_manager,
        retries=0,
        status_retries=0,
        requests_timeout=30,
    )


def ensure_authenticated(sp: spotipy.Spotify, config: Config) -> None:
    """
    Validate or refresh cached Spotify OAuth token without blocking on interactive stdin.

    Raises AuthError if the cache file is missing, unreadable, or the refresh token is revoked.
    """
    auth_manager = sp.auth_manager
    if auth_manager is None:
        return

    cache_handler = getattr(auth_manager, "cache_handler", None)
    if cache_handler is not None:
        cached = cache_handler.get_cached_token()
        if not cached:
            raise AuthError(
                f"Spotify OAuth cache missing or empty at '{config.cache_path}'. "
                "Run `python spotify_bot.py --reauth` to authorize."
            )
        try:
            validated = auth_manager.validate_token(cached)
        except Exception as exc:
            raise AuthError(f"OAuth token refresh failed: {exc}") from exc
        if not validated:
            raise AuthError("OAuth token validation returned empty token.")
        return

    # Fallback for custom auth managers in tests
    try:
        auth_manager.get_access_token(as_dict=False)
    except Exception as exc:
        raise AuthError(f"OAuth token refresh failed: {exc}") from exc


def handle_rate_limit(
    exc: Exception,
    *,
    max_retry_after_sec: int = 3600,
    shutdown_event: threading.Event | None = None,
    wait_fn: Callable[[float], Any] | None = None,
    heartbeat_fn: Callable[[], None] | None = None,
    now_ts: float | None = None,
) -> tuple[RateLimitAction, int]:
    """Handle Spotify HTTP 429 rate-limit exceptions."""
    if getattr(exc, "http_status", None) != 429:
        return RateLimitAction.NOT_RATE_LIMIT, 0

    retry_after = parse_retry_after(
        getattr(exc, "headers", None),
        default=60,
        buffer_sec=5,
        now_ts=now_ts,
    )
    if retry_after > max_retry_after_sec:
        logger.warning(
            "rate_limit_hard_stop retry_after_sec=%d max_allowed=%d",
            retry_after,
            max_retry_after_sec,
        )
        return RateLimitAction.STOP, retry_after

    logger.warning("rate_limit_sleep retry_after_sec=%d", retry_after)
    if heartbeat_fn is None or wait_fn is not None:
        interrupted = wait_interruptible(retry_after, shutdown_event, wait_fn=wait_fn)
        if interrupted:
            return RateLimitAction.SHUTDOWN, retry_after
        return RateLimitAction.RETRY, retry_after

    # Sleep in 30s increments while refreshing health heartbeat so Docker HEALTHCHECK stays green
    remaining = float(retry_after)
    while remaining > 0:
        chunk = min(30.0, remaining)
        if wait_interruptible(chunk, shutdown_event):
            return RateLimitAction.SHUTDOWN, retry_after
        heartbeat_fn()
        remaining -= chunk
    return RateLimitAction.RETRY, retry_after


def _pace_request(
    request_delay: float,
    shutdown_event: threading.Event | None,
    wait_fn: Callable[[float], Any] | None,
) -> None:
    if request_delay > 0:
        wait_interruptible(request_delay, shutdown_event, wait_fn=wait_fn)


def get_followed_artists(
    sp: spotipy.Spotify,
    *,
    config: Config,
    shutdown_event: threading.Event | None = None,
    wait_fn: Callable[[float], Any] | None = None,
    heartbeat_fn: Callable[[], None] | None = None,
    now_fn: Callable[[], float] = time.time,
) -> tuple[list[dict[str, Any]], RateLimitAction | None, int]:
    """Fetch all followed artists with safe cursor handling and bounded 429 retry."""
    artists: list[dict[str, Any]] = []
    after: str | None = None
    retries = 0

    while True:
        if shutdown_event and shutdown_event.is_set():
            return artists, RateLimitAction.SHUTDOWN, 0

        try:
            _pace_request(config.request_delay, shutdown_event, wait_fn)
            results = sp.current_user_followed_artists(limit=50, after=after)
        except Exception as exc:
            action, retry_after = handle_rate_limit(
                exc,
                max_retry_after_sec=config.max_retry_after_sec,
                shutdown_event=shutdown_event,
                wait_fn=wait_fn,
                heartbeat_fn=heartbeat_fn,
                now_ts=now_fn(),
            )
            if action == RateLimitAction.RETRY and retries < 3:
                retries += 1
                continue
            if action in {RateLimitAction.STOP, RateLimitAction.SHUTDOWN, RateLimitAction.RETRY}:
                return artists, action, retry_after
            raise

        retries = 0
        artists_obj = (results or {}).get("artists") or {}
        items = artists_obj.get("items") or []
        artists.extend(items)
        cursors = artists_obj.get("cursors") or {}
        after = cursors.get("after")
        if not after:
            break

    return artists, None, 0


def get_artist_releases(
    sp: spotipy.Spotify,
    artist_id: str,
    *,
    groups: tuple[str, ...] = ALL_RELEASE_GROUPS,
    limit_per_type: int | None = 10,
    market: str | None = "UA",
    request_delay: float = 0.0,
    shutdown_event: threading.Event | None = None,
    wait_fn: Callable[[float], Any] | None = None,
) -> list[tuple[str, dict[str, Any]]]:
    """
    Fetch artist releases querying each include_group separately (avoids Spotify's
    combined-group pagination bug) and preserving authoritative `source_group`.

    Propagates exceptions instead of swallowing them silently.
    """
    by_id: dict[str, tuple[str, dict[str, Any]]] = {}

    for group in groups:
        offset = 0
        group_count = 0

        while limit_per_type is None or group_count < limit_per_type:
            if shutdown_event and shutdown_event.is_set():
                return list(by_id.values())

            remaining = (
                SPOTIFY_MAX_ALBUMS_PAGE_LIMIT
                if limit_per_type is None
                else min(SPOTIFY_MAX_ALBUMS_PAGE_LIMIT, limit_per_type - group_count)
            )
            if remaining <= 0:
                break

            _pace_request(request_delay, shutdown_event, wait_fn)
            kwargs: dict[str, Any] = {
                "include_groups": group,
                "limit": remaining,
                "offset": offset,
            }
            if market is not None:
                kwargs["country"] = market

            results = sp.artist_albums(artist_id, **kwargs)
            items = (results or {}).get("items") or []
            if not items:
                break

            for item in items:
                if not isinstance(item, dict):
                    continue
                rel_id = item.get("id")
                if not rel_id:
                    continue
                # Prefer primary group (album/single) over appears_on if a release appears in both
                if rel_id not in by_id or (
                    by_id[rel_id][0] == "appears_on" and group != "appears_on"
                ):
                    by_id[rel_id] = (group, item)

            group_count += len(items)
            if not (results or {}).get("next"):
                break
            offset += len(items)

    return list(by_id.values())


def get_all_album_tracks(
    sp: spotipy.Spotify,
    album_id: str,
    *,
    market: str | None = "UA",
    request_delay: float = 0.0,
    shutdown_event: threading.Event | None = None,
    wait_fn: Callable[[float], Any] | None = None,
) -> list[dict[str, Any]]:
    """Fetch ALL tracks of an album/release, paginating past the 50-track page limit."""
    all_tracks: list[dict[str, Any]] = []
    _pace_request(request_delay, shutdown_event, wait_fn)
    kwargs: dict[str, Any] = {"limit": SPOTIFY_MAX_TRACKS_PAGE_LIMIT}
    if market is not None:
        kwargs["market"] = market

    page = sp.album_tracks(album_id, **kwargs)
    while page:
        items = (page or {}).get("items") or []
        all_tracks.extend(item for item in items if isinstance(item, dict))
        if not (page or {}).get("next"):
            break
        if shutdown_event and shutdown_event.is_set():
            break
        _pace_request(request_delay, shutdown_event, wait_fn)
        page = sp.next(page)

    return all_tracks


def add_tracks_to_playlist(
    sp: spotipy.Spotify,
    playlist_id: str,
    track_uris: list[str],
    *,
    store: StateStore,
    release_id: str,
    artist_id: str,
    now_fn: Callable[[], float] = time.time,
    request_delay: float = 0.0,
    shutdown_event: threading.Event | None = None,
    wait_fn: Callable[[float], Any] | None = None,
) -> int:
    """
    Append only unseen tracks to the Spotify playlist in chunks of 50, committing each
    chunk immediately to SQLite for crash- and retry-idempotency.

    Uses Spotify's `POST playlists/{id}/items` endpoint (required by Spotify's 2026 Web API
    migration while Spotipy 2.25.2's `playlist_add_items` still posts to `/tracks`).
    Spotify permits up to 100 URIs per request; chunking at 50 keeps payloads conservative.
    """
    new_uris = store.filter_new_track_uris(track_uris)
    if not new_uris:
        return 0

    added_total = 0
    for chunk in chunk_uris(new_uris, PLAYLIST_ADD_CHUNK_SIZE):
        if shutdown_event and shutdown_event.is_set():
            break
        _pace_request(request_delay, shutdown_event, wait_fn)
        url = f"playlists/{playlist_id}/items"
        sp._post(url, payload={"uris": chunk})
        store.record_added_tracks(
            chunk,
            release_id=release_id,
            artist_id=artist_id,
            added_at=now_fn(),
        )
        added_total += len(chunk)

    return added_total


# ==================== CORE SCAN ORCHESTRATION ====================


def _process_single_artist(
    sp: spotipy.Spotify,
    store: StateStore,
    config: Config,
    artist: dict[str, Any],
    existing: ArtistRecord | None,
    *,
    initial_global_mode: bool,
    now_fn: Callable[[], float],
    shutdown_event: threading.Event | None,
    wait_fn: Callable[[float], Any] | None,
    heartbeat_fn: Callable[[], None] | None = None,
) -> tuple[int, int, bool]:
    """
    Scan one artist and add eligible tracks.

    Returns (new_releases_added, tracks_added, interrupted_by_shutdown).
    """
    artist_id = artist["id"]
    artist_name = str(artist.get("name") or "")
    now_ts = now_fn()
    today_iso = datetime.fromtimestamp(now_ts).date().isoformat()

    is_unseeded = existing is None or not existing.is_fully_seeded
    policy = config.new_artist_policy

    if initial_global_mode and is_unseeded:
        # Initial baseline scan on brand-new database: add 1 track from latest valid release
        # (unless user explicitly configured baseline-only).
        effective_policy = "baseline" if policy == "baseline" else "latest"
        groups = ALL_RELEASE_GROUPS
        limit_per_type: int | None = config.monitor_limit_per_type
        checked_appears_on = True
    elif is_unseeded:
        # Newly followed artist after initial scan
        effective_policy = policy
        groups = ALL_RELEASE_GROUPS
        # "all" paginates full discography; bounded policies only need recent page
        limit_per_type = None if effective_policy == "all" else config.monitor_limit_per_type
        checked_appears_on = True
    else:
        effective_policy = "monitor"
        appears_on_due = (
            existing is None
            or (now_ts - existing.last_appears_on_at)
            >= (config.appears_on_interval_days * 86400 - 3600)
        )
        groups = ALL_RELEASE_GROUPS if appears_on_due else PRIMARY_RELEASE_GROUPS
        limit_per_type = config.monitor_limit_per_type
        checked_appears_on = appears_on_due

    # Ensure artist row exists immediately so interrupted full-discography seeding can resume
    if existing is None:
        existing = store.upsert_artist(
            artist_id,
            artist_name=artist_name,
            baseline_date="0000-00-00",
            legacy_cutoff_date=None,
            is_fully_seeded=False,
            last_scanned_at=0.0,
            last_appears_on_at=0.0,
            first_seen_at=now_ts,
        )

    releases = get_artist_releases(
        sp,
        artist_id,
        groups=groups,
        limit_per_type=limit_per_type,
        market=config.spotify_market,
        request_delay=config.request_delay,
        shutdown_event=shutdown_event,
        wait_fn=wait_fn,
    )
    if shutdown_event and shutdown_event.is_set():
        return 0, 0, True

    # Normalize & sort releases oldest -> newest so partial runs/retries never skip older releases
    enriched: list[tuple[str, str, str, dict[str, Any]]] = []
    for source_group, release in releases:
        floor_d, ceil_d = normalize_release_date(
            release.get("release_date"),
            release.get("release_date_precision"),
        )
        enriched.append((floor_d, ceil_d, source_group, release))
    enriched.sort(key=lambda item: (item[1], item[0], item[3].get("id", "")))

    max_release_date = existing.baseline_date
    for _, ceil_d, _, _ in enriched:
        if ceil_d > max_release_date:
            max_release_date = ceil_d

    new_releases_added = 0
    tracks_added = 0

    if effective_policy == "latest":
        # Pick the single newest valid non-compilation release with at least 1 matching track
        added_one = False
        for _, ceil_d, source_group, release in reversed(enriched):
            if shutdown_event and shutdown_event.is_set():
                return new_releases_added, tracks_added, True
            rel_id = release["id"]
            precision = str(release.get("release_date_precision") or "day")
            if store.is_release_seen(rel_id, artist_id):
                continue
            if (release.get("album_type") or "").lower() == "compilation":
                store.mark_release_seen(
                    rel_id,
                    artist_id,
                    source_group=source_group,
                    release_date=ceil_d,
                    precision=precision,
                    status="skipped_compilation",
                    processed_at=now_fn(),
                )
                continue
            if not added_one:
                tracks = get_all_album_tracks(
                    sp,
                    rel_id,
                    market=config.spotify_market,
                    request_delay=config.request_delay,
                    shutdown_event=shutdown_event,
                    wait_fn=wait_fn,
                )
                if shutdown_event and shutdown_event.is_set():
                    return new_releases_added, tracks_added, True
                uris = select_release_track_uris(source_group, release, tracks, artist_id)
                if uris:
                    added = add_tracks_to_playlist(
                        sp,
                        config.playlist_id,
                        [uris[0]],
                        store=store,
                        release_id=rel_id,
                        artist_id=artist_id,
                        now_fn=now_fn,
                        request_delay=config.request_delay,
                        shutdown_event=shutdown_event,
                        wait_fn=wait_fn,
                    )
                    if shutdown_event and shutdown_event.is_set():
                        return new_releases_added, tracks_added, True
                    tracks_added += added
                    if added > 0:
                        new_releases_added += 1
                    added_one = True
                    store.mark_release_seen(
                        rel_id,
                        artist_id,
                        source_group=source_group,
                        release_date=ceil_d,
                        precision=precision,
                        status="seeded_latest",
                        processed_at=now_fn(),
                    )
                    continue
            store.mark_release_seen(
                rel_id,
                artist_id,
                source_group=source_group,
                release_date=ceil_d,
                precision=precision,
                status="baseline",
                processed_at=now_fn(),
            )
    else:
        days_cutoff: str | None = None
        if effective_policy.startswith("days:"):
            days_n = int(effective_policy.split(":", 1)[1])
            days_cutoff = subtract_days_iso(today_iso, days_n)

        monitor_window_cutoff = (
            subtract_days_iso(existing.baseline_date, LOOKBACK_WINDOW_DAYS)
            if existing.baseline_date > "0000-00-00"
            else "0000-00-00"
        )

        for _, ceil_d, source_group, release in enriched:
            if shutdown_event and shutdown_event.is_set():
                return new_releases_added, tracks_added, True

            rel_id = release["id"]
            precision = str(release.get("release_date_precision") or "day")
            if store.is_release_seen(rel_id, artist_id):
                continue

            if (release.get("album_type") or "").lower() == "compilation":
                store.mark_release_seen(
                    rel_id,
                    artist_id,
                    source_group=source_group,
                    release_date=ceil_d,
                    precision=precision,
                    status="skipped_compilation",
                    processed_at=now_fn(),
                )
                continue

            # Determine whether to add tracks or only record as baseline
            should_add = True
            skip_status = "baseline"

            if effective_policy == "baseline":
                should_add = False
            elif days_cutoff is not None and ceil_d < days_cutoff:
                should_add = False
                skip_status = "older_than_days_policy"
            elif effective_policy == "monitor":
                if existing.legacy_cutoff_date is not None:
                    # First scan after migrating from bot_state.json: strict > avoids re-adding
                    # releases from the legacy watermark date that have no seen_releases entries.
                    if ceil_d <= existing.legacy_cutoff_date:
                        should_add = False
                        skip_status = "legacy_baseline"
                elif ceil_d < monitor_window_cutoff:
                    should_add = False
                    skip_status = "older_than_window"

            if not should_add:
                store.mark_release_seen(
                    rel_id,
                    artist_id,
                    source_group=source_group,
                    release_date=ceil_d,
                    precision=precision,
                    status=skip_status,
                    processed_at=now_fn(),
                )
                continue

            tracks = get_all_album_tracks(
                sp,
                rel_id,
                market=config.spotify_market,
                request_delay=config.request_delay,
                shutdown_event=shutdown_event,
                wait_fn=wait_fn,
            )
            if shutdown_event and shutdown_event.is_set():
                return new_releases_added, tracks_added, True

            uris = select_release_track_uris(source_group, release, tracks, artist_id)
            if not uris:
                store.mark_release_seen(
                    rel_id,
                    artist_id,
                    source_group=source_group,
                    release_date=ceil_d,
                    precision=precision,
                    status="no_matching_tracks",
                    processed_at=now_fn(),
                )
                continue

            added = add_tracks_to_playlist(
                sp,
                config.playlist_id,
                uris,
                store=store,
                release_id=rel_id,
                artist_id=artist_id,
                now_fn=now_fn,
                request_delay=config.request_delay,
                shutdown_event=shutdown_event,
                wait_fn=wait_fn,
            )
            if shutdown_event and shutdown_event.is_set():
                return new_releases_added, tracks_added, True

            tracks_added += added
            if added > 0:
                new_releases_added += 1
                logger.info(
                    "release_added artist=%s release=%s group=%s date=%s tracks=%d",
                    artist_name,
                    release.get("name", rel_id),
                    source_group,
                    ceil_d,
                    added,
                )

            store.mark_release_seen(
                rel_id,
                artist_id,
                source_group=source_group,
                release_date=ceil_d,
                precision=precision,
                status="completed",
                processed_at=now_fn(),
            )
            if heartbeat_fn is not None:
                heartbeat_fn()

    store.mark_artist_scanned(
        artist_id,
        artist_name=artist_name,
        baseline_date=max_release_date,
        is_fully_seeded=True,
        scanned_at=now_fn(),
        checked_appears_on=checked_appears_on,
        clear_legacy_cutoff=True,
    )
    return new_releases_added, tracks_added, False


def _update_health(
    config: Config,
    *,
    status: str,
    now_ts: float,
    last_success_ts: float | None = None,
    last_error: str | None = None,
) -> None:
    payload: dict[str, Any] = {
        "heartbeat_ts": now_ts,
        "last_scan_status": status,
        "last_scan_ts": now_ts,
        "last_error": last_error,
    }
    if last_success_ts is not None:
        payload["last_success_ts"] = last_success_ts
    try:
        write_health_atomic(config.health_file, payload)
    except OSError as exc:
        logger.warning("health_write_failed path=%s error=%s", config.health_file, exc)


def _maybe_send_auth_alert(
    store: StateStore,
    config: Config,
    error_msg: str,
    *,
    now_ts: float,
    alert_fn: Callable[[Config, str, str, str], None],
) -> None:
    last_alert = store.get_float_meta("last_auth_alert_ts", 0.0)
    if now_ts - last_alert >= AUTH_ALERT_COOLDOWN_SEC:
        alert_fn(
            config,
            "CRITICAL",
            "Spotify OAuth Failure",
            f"Authorization failed: {error_msg}\n"
            "Run `docker compose run --rm -it spotify-tracker python spotify_bot.py --reauth` "
            "to re-authenticate.",
        )
        store.set_meta("last_auth_alert_ts", str(now_ts))


def run_daily_safe_scan(
    sp: spotipy.Spotify,
    config: Config,
    *,
    store: StateStore | None = None,
    now_fn: Callable[[], float] = time.time,
    shutdown_event: threading.Event | None = None,
    wait_fn: Callable[[float], Any] | None = None,
    alert_fn: Callable[[Config, str, str, str], None] = send_alert,
) -> str:
    """
    Execute one crash-idempotent, rate-limit-resilient scan pass.

    Returns an outcome code:
    - "OK"
    - "SKIPPED_UP_TO_DATE"
    - "BLOCKED_COOLDOWN"
    - "AUTH_ERROR"
    - "RATE_LIMITED"
    - "ABORTED_ERRORS"
    - "TIME_BUDGET_EXCEEDED"
    - "SHUTDOWN"
    """
    owns_store = store is None
    active_store = StateStore(config.state_db) if store is None else store
    scan_started_at = now_fn()
    last_success = active_store.get_float_meta("last_completed_scan_ts", 0.0)

    artists_checked = 0
    new_releases_total = 0
    tracks_added_total = 0
    rate_limits_hit = 0
    errors_hit = 0
    artists_total = 0
    outcome = "OK"

    try:
        # One-time migration from legacy bot_state.json if present
        active_store.migrate_from_json(config.legacy_state_json)

        blocked_until = active_store.get_float_meta("blocked_until", 0.0)
        if scan_started_at < blocked_until:
            remaining_sec = int(blocked_until - scan_started_at)
            logger.info("scan_skipped_rate_limit_cooldown remaining_sec=%d", remaining_sec)
            _update_health(
                config,
                status="rate_limited",
                now_ts=scan_started_at,
                last_success_ts=last_success,
                last_error=f"Rate-limit cooldown active ({remaining_sec}s remaining)",
            )
            outcome = "BLOCKED_COOLDOWN"
            return outcome

        # Validate/refresh OAuth token before starting
        try:
            ensure_authenticated(sp, config)
        except AuthError as exc:
            logger.error("auth_failed error=%s", exc)
            _maybe_send_auth_alert(
                active_store, config, str(exc), now_ts=now_fn(), alert_fn=alert_fn
            )
            _update_health(
                config,
                status="auth_error",
                now_ts=now_fn(),
                last_success_ts=last_success,
                last_error=str(exc),
            )
            outcome = "AUTH_ERROR"
            return outcome

        def _running_heartbeat() -> None:
            _update_health(
                config,
                status="running",
                now_ts=now_fn(),
                last_success_ts=last_success,
                last_error=None,
            )

        _running_heartbeat()

        # Fetch followed artists with 429 retry
        artists, rl_action, retry_after = get_followed_artists(
            sp,
            config=config,
            shutdown_event=shutdown_event,
            wait_fn=wait_fn,
            heartbeat_fn=_running_heartbeat,
            now_fn=now_fn,
        )
        if rl_action == RateLimitAction.SHUTDOWN:
            outcome = "SHUTDOWN"
            return outcome
        if rl_action in {RateLimitAction.STOP, RateLimitAction.RETRY}:
            cooldown_until = now_fn() + max(retry_after, 60)
            active_store.set_meta("blocked_until", str(cooldown_until))
            alert_fn(
                config,
                "WARNING",
                "Rate Limit During Followed Artists Fetch",
                f"Spotify 429 blocked artist list fetch; deferring for {retry_after}s.",
            )
            _update_health(
                config,
                status="rate_limited",
                now_ts=now_fn(),
                last_success_ts=last_success,
                last_error=f"429 during followed_artists ({retry_after}s)",
            )
            outcome = "RATE_LIMITED"
            return outcome

        artists_total = len(artists)
        existing_map = active_store.get_all_artists()
        initial_global_mode = not active_store.get_bool_meta("initial_scan_done", False)
        interval_sec = config.scan_interval_hours * 3600.0
        now_ts = now_fn()

        due_artists: list[tuple[dict[str, Any], ArtistRecord | None]] = []
        for artist in artists:
            if not isinstance(artist, dict) or not artist.get("id"):
                continue
            rec = existing_map.get(artist["id"])
            if (
                rec is None
                or not rec.is_fully_seeded
                or (now_ts - rec.last_scanned_at) >= interval_sec
            ):
                due_artists.append((artist, rec))

        if not due_artists:
            logger.info("scan_skipped_up_to_date artists_total=%d", artists_total)
            _update_health(
                config,
                status="ok",
                now_ts=now_fn(),
                last_success_ts=last_success or now_ts,
                last_error=None,
            )
            outcome = "SKIPPED_UP_TO_DATE"
            return outcome

        # Fair-share oldest-scanned queue: never-scanned & interrupted artists go first
        due_artists.sort(
            key=lambda pair: (
                0 if pair[1] is None or not pair[1].is_fully_seeded else 1,
                pair[1].last_scanned_at if pair[1] is not None else 0.0,
            )
        )

        logger.info(
            "scan_started mode=%s artists_total=%d artists_due=%d",
            "initial" if initial_global_mode else "monitor",
            artists_total,
            len(due_artists),
        )

        consecutive_errors = 0
        idx = 0
        while idx < len(due_artists):
            if shutdown_event and shutdown_event.is_set():
                outcome = "SHUTDOWN"
                return outcome

            if (now_fn() - scan_started_at) >= config.max_scan_duration_sec:
                logger.warning(
                    "scan_time_budget_exceeded elapsed_sec=%d remaining_artists=%d",
                    int(now_fn() - scan_started_at),
                    len(due_artists) - idx,
                )
                outcome = "TIME_BUDGET_EXCEEDED"
                return outcome

            artist, _ = due_artists[idx]
            artist_id = artist["id"]
            # Always re-read latest ArtistRecord from SQLite in case of retry
            current_rec = active_store.get_artist(artist_id)

            try:
                rel_added, trk_added, interrupted = _process_single_artist(
                    sp,
                    active_store,
                    config,
                    artist,
                    current_rec,
                    initial_global_mode=initial_global_mode,
                    now_fn=now_fn,
                    shutdown_event=shutdown_event,
                    wait_fn=wait_fn,
                    heartbeat_fn=_running_heartbeat,
                )
                new_releases_total += rel_added
                tracks_added_total += trk_added
                if interrupted:
                    outcome = "SHUTDOWN"
                    return outcome

                artists_checked += 1
                consecutive_errors = 0
                _update_health(
                    config,
                    status="running",
                    now_ts=now_fn(),
                    last_success_ts=last_success,
                    last_error=None,
                )

                # Warn if tracked playlist additions approach Spotify's 10,000-track ceiling
                if trk_added > 0:
                    total_tracked = active_store.count_added_tracks()
                    last_pl_alert = active_store.get_float_meta(
                        "last_playlist_limit_alert_ts", 0.0
                    )
                    if (
                        total_tracked >= config.playlist_warn_threshold
                        and (now_fn() - last_pl_alert) >= PLAYLIST_LIMIT_ALERT_COOLDOWN_SEC
                    ):
                        alert_fn(
                            config,
                            "WARNING",
                            "Playlist Approaching 10,000-Track Limit",
                            f"Recorded {total_tracked} tracks added to playlist {config.playlist_id}. "
                            "Consider rotating to a new playlist before hitting Spotify's 10,000-item ceiling.",
                        )
                        active_store.set_meta("last_playlist_limit_alert_ts", str(now_fn()))

                idx += 1
                if idx < len(due_artists):
                    if wait_interruptible(config.safe_delay, shutdown_event, wait_fn=wait_fn):
                        outcome = "SHUTDOWN"
                        return outcome

            except SpotifyOauthError as exc:
                logger.error("mid_scan_oauth_error artist=%s error=%s", artist_id, exc)
                _maybe_send_auth_alert(
                    active_store, config, str(exc), now_ts=now_fn(), alert_fn=alert_fn
                )
                _update_health(
                    config,
                    status="auth_error",
                    now_ts=now_fn(),
                    last_success_ts=last_success,
                    last_error=str(exc),
                )
                outcome = "AUTH_ERROR"
                return outcome

            except Exception as exc:
                action, retry_after = handle_rate_limit(
                    exc,
                    max_retry_after_sec=config.max_retry_after_sec,
                    shutdown_event=shutdown_event,
                    wait_fn=wait_fn,
                    heartbeat_fn=_running_heartbeat,
                    now_ts=now_fn(),
                )
                if action == RateLimitAction.SHUTDOWN:
                    outcome = "SHUTDOWN"
                    return outcome
                if action == RateLimitAction.RETRY:
                    rate_limits_hit += 1
                    consecutive_errors = 0
                    if rate_limits_hit > config.max_rate_limits_per_run:
                        cooldown_until = now_fn() + 3600
                        active_store.set_meta("blocked_until", str(cooldown_until))
                        alert_fn(
                            config,
                            "WARNING",
                            "Max 429 Retries Exceeded",
                            f"Hit {rate_limits_hit} rate limits in one run; deferring remaining "
                            f"{len(due_artists) - idx} artists for 1 hour.",
                        )
                        _update_health(
                            config,
                            status="rate_limited",
                            now_ts=now_fn(),
                            last_success_ts=last_success,
                            last_error="Max 429 retries per run exceeded",
                        )
                        outcome = "RATE_LIMITED"
                        return outcome
                    continue
                if action == RateLimitAction.STOP:
                    rate_limits_hit += 1
                    cooldown_until = now_fn() + retry_after
                    active_store.set_meta("blocked_until", str(cooldown_until))
                    alert_fn(
                        config,
                        "WARNING",
                        "Spotify Hard Rate Limit (429 STOP)",
                        f"Spotify requested {retry_after}s cooldown. Progress saved; remaining "
                        f"{len(due_artists) - idx} artists will resume automatically after cooldown.",
                    )
                    _update_health(
                        config,
                        status="rate_limited",
                        now_ts=now_fn(),
                        last_success_ts=last_success,
                        last_error=f"Hard 429 cooldown ({retry_after}s)",
                    )
                    outcome = "RATE_LIMITED"
                    return outcome

                # Non-429 transient error
                errors_hit += 1
                consecutive_errors += 1
                logger.error(
                    "artist_scan_error artist=%s attempt=%d/%d error=%s",
                    artist.get("name", artist_id),
                    consecutive_errors,
                    config.max_consecutive_errors,
                    exc,
                )
                if consecutive_errors >= config.max_consecutive_errors:
                    alert_fn(
                        config,
                        "ERROR",
                        "Scan Aborted After Consecutive Errors",
                        f"Stopped after {consecutive_errors} consecutive errors (last: {exc}).",
                    )
                    _update_health(
                        config,
                        status="error",
                        now_ts=now_fn(),
                        last_success_ts=last_success,
                        last_error=str(exc),
                    )
                    outcome = "ABORTED_ERRORS"
                    return outcome

                idx += 1
                if wait_interruptible(config.safe_delay, shutdown_event, wait_fn=wait_fn):
                    outcome = "SHUTDOWN"
                    return outcome

        # Full scan completed cleanly
        finished_ts = now_fn()
        active_store.set_meta("initial_scan_done", "true")
        active_store.set_meta("last_completed_scan_ts", str(finished_ts))
        active_store.set_meta("blocked_until", "0")
        _update_health(
            config,
            status="ok",
            now_ts=finished_ts,
            last_success_ts=finished_ts,
            last_error=None,
        )
        outcome = "OK"
        return outcome

    except Exception as exc:
        logger.exception("scan_unhandled_exception error=%s", exc)
        alert_fn(
            config,
            "ERROR",
            "Unhandled Scan Exception",
            f"Unexpected exception during scan: {exc}",
        )
        _update_health(
            config,
            status="error",
            now_ts=now_fn(),
            last_success_ts=last_success,
            last_error=str(exc),
        )
        outcome = "ABORTED_ERRORS"
        return outcome

    finally:
        duration_sec = round(now_fn() - scan_started_at, 2)
        logger.info(
            "scan_summary outcome=%s artists_total=%d artists_checked=%d "
            "new_releases=%d tracks_added=%d rate_limits_429=%d errors=%d duration_sec=%.2f",
            outcome,
            artists_total,
            artists_checked,
            new_releases_total,
            tracks_added_total,
            rate_limits_hit,
            errors_hit,
            duration_sec,
        )
        if owns_store:
            active_store.close()


# ==================== CLI MODES ====================


def run_reauth(config: Config) -> int:
    """Run interactive OAuth flow to generate or refresh `.cache` safely."""
    config.cache_path.parent.mkdir(parents=True, exist_ok=True)
    auth_manager = SpotifyOAuth(
        client_id=config.client_id,
        client_secret=config.client_secret,
        redirect_uri=config.redirect_uri,
        scope=SCOPE,
        open_browser=False,
        cache_handler=spotipy.cache_handler.CacheFileHandler(
            cache_path=str(config.cache_path)
        ),
    )
    auth_url = auth_manager.get_authorize_url()
    print(f"\nOpen this URL in your browser and approve access:\n{auth_url}\n")
    redirected = input("Paste the full redirected callback URL here: ").strip()
    code = auth_manager.parse_response_code(redirected)
    if not code:
        print("Error: could not extract authorization code from URL.", file=sys.stderr)
        return 1

    token_info = auth_manager.get_access_token(code, as_dict=True, check_cache=False)
    if not token_info:
        print("Error: failed to obtain OAuth token.", file=sys.stderr)
        return 1

    try:
        os.chmod(config.cache_path, 0o600)
    except OSError:
        pass

    print(f"OAuth token saved to {config.cache_path}")
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Spotify Tracker — daily new release monitor")
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--once",
        action="store_true",
        help="Run a single scan cycle and exit.",
    )
    group.add_argument(
        "--reauth",
        action="store_true",
        help="Interactively re-authorize Spotify OAuth and update .cache.",
    )
    group.add_argument(
        "--status",
        action="store_true",
        help="Print current SQLite state statistics as JSON and exit.",
    )
    return parser.parse_args(argv)


def run_daemon(config: Config, shutdown_event: threading.Event) -> int:
    """Run startup scan and keep scheduled daily scans alive with clean SIGTERM shutdown."""
    logger.info(
        "daemon_started run_time=%s market=%s new_artist_policy=%s data_dir=%s playlist_id=%s",
        config.run_time,
        config.spotify_market,
        config.new_artist_policy,
        config.data_dir,
        config.playlist_id,
    )

    def _job() -> None:
        try:
            sp = create_spotify_client(config)
            run_daily_safe_scan(sp, config, shutdown_event=shutdown_event)
        except Exception as exc:
            logger.exception("scheduled_job_exception error=%s", exc)
            send_alert(config, "ERROR", "Scheduled Job Crash", str(exc))

    # Immediate startup scan (respects blocked_until & freshness window)
    _job()

    scheduler = schedule.Scheduler()
    scheduler.every().day.at(config.run_time).do(_job)
    logger.info("scheduler_armed next_run=%s", scheduler.next_run)

    while not shutdown_event.is_set():
        try:
            scheduler.run_pending()
        except Exception as exc:
            logger.exception("scheduler_loop_error error=%s", exc)

        # Keep health heartbeat fresh while idle between daily runs
        now_ts = time.time()
        try:
            existing_health: dict[str, Any] = {}
            if config.health_file.exists():
                with open(config.health_file, "r", encoding="utf-8") as fh:
                    existing_health = json.load(fh)
            existing_health["heartbeat_ts"] = now_ts
            existing_health.setdefault("last_scan_status", "ok")
            write_health_atomic(config.health_file, existing_health)
        except (OSError, json.JSONDecodeError):
            _update_health(config, status="ok", now_ts=now_ts)

        shutdown_event.wait(timeout=60)

    logger.info("daemon_stopped_cleanly")
    return 0


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    args = parse_args(argv)

    try:
        config = load_config()
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 1

    configure_logging(config.log_level)

    if args.reauth:
        return run_reauth(config)

    if args.status:
        with StateStore(config.state_db) as store:
            store.migrate_from_json(config.legacy_state_json)
            print(json.dumps(store.get_stats(), indent=2, ensure_ascii=False))
        return 0

    shutdown_event = threading.Event()

    def _handle_signal(signum: int, _frame: Any) -> None:
        logger.info("shutdown_signal_received signal=%d", signum)
        shutdown_event.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    if args.once:
        sp = create_spotify_client(config)
        outcome = run_daily_safe_scan(sp, config, shutdown_event=shutdown_event)
        if outcome == "AUTH_ERROR":
            return 2
        if outcome == "ABORTED_ERRORS":
            return 1
        return 0

    return run_daemon(config, shutdown_event)


if __name__ == "__main__":
    sys.exit(main())
