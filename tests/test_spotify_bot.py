"""Unit test suite for spotify-tracker (zero live Spotify API calls)."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest
from spotipy.oauth2 import SpotifyOauthError

import spotify_bot
from state_store import StateStore, write_health_atomic

VALID_PLAYLIST_ID = "0123456789abcdefghijkl"


class FakeHttpError(Exception):
    def __init__(self, status: int, headers: dict[str, str] | None = None, msg: str = "err"):
        super().__init__(msg)
        self.http_status = status
        self.headers = headers or {}


class FakeCacheHandler:
    def __init__(self, token: dict[str, Any] | None):
        self._token = token

    def get_cached_token(self) -> dict[str, Any] | None:
        return self._token


class FakeAuthManager:
    def __init__(self, token: dict[str, Any] | None = None, fail_exc: Exception | None = None):
        self.cache_handler = FakeCacheHandler(token)
        self._fail_exc = fail_exc

    def validate_token(self, token_info: dict[str, Any]) -> dict[str, Any]:
        if self._fail_exc is not None:
            raise self._fail_exc
        return token_info


class FakeSpotify:
    """Controllable in-memory Spotify client stub."""

    def __init__(
        self,
        *,
        followed_pages: list[dict[str, Any]] | None = None,
        releases_by_artist: dict[tuple[str, str], list[dict[str, Any]]] | None = None,
        tracks_by_album: dict[str, list[dict[str, Any]]] | None = None,
        auth_manager: Any = None,
    ) -> None:
        self.auth_manager = auth_manager or FakeAuthManager({"access_token": "tok"})
        self.followed_pages = followed_pages or [
            {"artists": {"items": [], "cursors": {"after": None}}}
        ]
        self.releases_by_artist = releases_by_artist or {}
        self.tracks_by_album = tracks_by_album or {}
        self.followed_calls = 0
        self.artist_album_calls: list[dict[str, Any]] = []
        self.posted_batches: list[tuple[str, list[str]]] = []
        self.album_error_plan: dict[tuple[str, str], list[Exception | None]] = {}
        self.post_error_plan: list[Exception | None] = []
        self.followed_error_plan: list[Exception | None] = []

    def current_user_followed_artists(self, limit: int = 50, after: str | None = None) -> dict[str, Any]:
        if self.followed_error_plan:
            err = self.followed_error_plan.pop(0)
            if err is not None:
                raise err
        idx = self.followed_calls
        self.followed_calls += 1
        return self.followed_pages[idx]

    def artist_albums(
        self,
        artist_id: str,
        include_groups: str = "album",
        limit: int = 10,
        offset: int = 0,
        country: str | None = None,
    ) -> dict[str, Any]:
        self.artist_album_calls.append(
            {
                "artist_id": artist_id,
                "include_groups": include_groups,
                "limit": limit,
                "offset": offset,
                "country": country,
            }
        )
        plan = self.album_error_plan.get((artist_id, include_groups))
        if plan:
            err = plan.pop(0)
            if err is not None:
                raise err

        items = self.releases_by_artist.get((artist_id, include_groups), [])
        sliced = items[offset : offset + limit]
        has_next = (offset + len(sliced)) < len(items)
        return {"items": sliced, "next": "next_url" if has_next else None}

    def album_tracks(
        self, album_id: str, limit: int = 50, market: str | None = None
    ) -> dict[str, Any]:
        all_tracks = self.tracks_by_album.get(album_id, [])
        first = all_tracks[:limit]
        has_next = len(all_tracks) > limit
        return {
            "items": first,
            "next": f"{album_id}:{limit}" if has_next else None,
            "_album_id": album_id,
            "_offset": limit,
            "_limit": limit,
        }

    def next(self, page: dict[str, Any]) -> dict[str, Any]:
        album_id = page["_album_id"]
        offset = page["_offset"]
        limit = page["_limit"]
        all_tracks = self.tracks_by_album.get(album_id, [])
        chunk = all_tracks[offset : offset + limit]
        next_offset = offset + len(chunk)
        return {
            "items": chunk,
            "next": f"{album_id}:{next_offset}" if next_offset < len(all_tracks) else None,
            "_album_id": album_id,
            "_offset": next_offset,
            "_limit": limit,
        }

    def _post(self, url: str, payload: dict[str, Any]) -> dict[str, Any]:
        if self.post_error_plan:
            err = self.post_error_plan.pop(0)
            if err is not None:
                raise err
        self.posted_batches.append((url, list(payload["uris"])))
        return {"snapshot_id": "snap"}


def make_config(tmp_path: Path, **overrides: Any) -> spotify_bot.Config:
    base: dict[str, Any] = {
        "client_id": "cid",
        "client_secret": "csecret",
        "redirect_uri": "http://127.0.0.1:8888/callback",
        "playlist_id": VALID_PLAYLIST_ID,
        "data_dir": tmp_path,
        "state_db": tmp_path / "state.db",
        "legacy_state_json": tmp_path / "bot_state.json",
        "cache_path": tmp_path / ".cache",
        "health_file": tmp_path / "health.json",
        "safe_delay": 0.0,
        "request_delay": 0.0,
    }
    base.update(overrides)
    return spotify_bot.Config(**base)


# ==================== 1. CONFIG & PURE HELPERS ====================


def test_import_without_env_does_not_exit() -> None:
    assert callable(spotify_bot.load_config)


@pytest.mark.parametrize(
    "missing_key",
    ["SPOTIPY_CLIENT_ID", "SPOTIPY_CLIENT_SECRET", "SPOTIPY_REDIRECT_URI", "PLAYLIST_ID"],
)
def test_load_config_missing_required_var(missing_key: str) -> None:
    env = {
        "SPOTIPY_CLIENT_ID": "abc",
        "SPOTIPY_CLIENT_SECRET": "def",
        "SPOTIPY_REDIRECT_URI": "http://127.0.0.1:8888/callback",
        "PLAYLIST_ID": VALID_PLAYLIST_ID,
    }
    env.pop(missing_key)
    with pytest.raises(ValueError, match=missing_key):
        spotify_bot.load_config(env)


def test_load_config_rejects_placeholder_values() -> None:
    env = {
        "SPOTIPY_CLIENT_ID": "your_spotify_client_id",
        "SPOTIPY_CLIENT_SECRET": "secret",
        "SPOTIPY_REDIRECT_URI": "http://127.0.0.1:8888/callback",
        "PLAYLIST_ID": VALID_PLAYLIST_ID,
    }
    with pytest.raises(ValueError, match="SPOTIPY_CLIENT_ID"):
        spotify_bot.load_config(env)


def test_normalize_playlist_id_formats() -> None:
    assert spotify_bot.normalize_playlist_id(VALID_PLAYLIST_ID) == VALID_PLAYLIST_ID
    assert (
        spotify_bot.normalize_playlist_id(f"spotify:playlist:{VALID_PLAYLIST_ID}")
        == VALID_PLAYLIST_ID
    )
    assert (
        spotify_bot.normalize_playlist_id(
            f"https://open.spotify.com/playlist/{VALID_PLAYLIST_ID}?si=12345"
        )
        == VALID_PLAYLIST_ID
    )
    with pytest.raises(ValueError):
        spotify_bot.normalize_playlist_id("not-a-playlist")


def test_load_config_defaults_and_overrides() -> None:
    env = {
        "SPOTIPY_CLIENT_ID": '"abc"',
        "SPOTIPY_CLIENT_SECRET": "def",
        "SPOTIPY_REDIRECT_URI": "http://127.0.0.1:8888/callback",
        "PLAYLIST_ID": VALID_PLAYLIST_ID,
        "SPOTIFY_MARKET": "none",
        "NEW_ARTIST_POLICY": "days:14",
        "RUN_TIME": "05:30",
        "TELEGRAM_BOT_TOKEN": "tg_tok",
        "TELEGRAM_CHAT_ID": "12345",
    }
    cfg = spotify_bot.load_config(env)
    assert cfg.client_id == "abc"
    assert cfg.spotify_market is None
    assert cfg.new_artist_policy == "days:14"
    assert cfg.run_time == "05:30"
    assert cfg.telegram_bot_token == "tg_tok"
    assert cfg.telegram_chat_id == "12345"


def test_load_config_invalid_run_time_and_negative_delay() -> None:
    base = {
        "SPOTIPY_CLIENT_ID": "abc",
        "SPOTIPY_CLIENT_SECRET": "def",
        "SPOTIPY_REDIRECT_URI": "http://127.0.0.1:8888/callback",
        "PLAYLIST_ID": VALID_PLAYLIST_ID,
    }
    with pytest.raises(ValueError, match="RUN_TIME"):
        spotify_bot.load_config({**base, "RUN_TIME": "25:99"})
    with pytest.raises(ValueError, match="SAFE_DELAY"):
        spotify_bot.load_config({**base, "SAFE_DELAY": "-1"})
    with pytest.raises(ValueError, match="NEW_ARTIST_POLICY"):
        spotify_bot.load_config({**base, "NEW_ARTIST_POLICY": "bogus"})


def test_parse_retry_after_variants() -> None:
    assert spotify_bot.parse_retry_after({"Retry-After": "120"}) == 125
    assert spotify_bot.parse_retry_after({"retry-after": "12.5"}) == 17
    assert spotify_bot.parse_retry_after({"RETRY-AFTER": "invalid"}) == 65
    assert spotify_bot.parse_retry_after(None) == 65
    # RFC-9110 HTTP-date 30 seconds in the future
    now_ts = 1798156800.0  # 2026-12-25T00:00:00Z
    http_date = "Fri, 25 Dec 2026 00:00:30 GMT"
    assert spotify_bot.parse_retry_after({"Retry-After": http_date}, now_ts=now_ts) == 35


def test_normalize_release_date_precisions() -> None:
    assert spotify_bot.normalize_release_date("2026-05-14", "day") == ("2026-05-14", "2026-05-14")
    assert spotify_bot.normalize_release_date("2026-02", "month") == ("2026-02-01", "2026-02-28")
    assert spotify_bot.normalize_release_date("2026", "year") == ("2026-01-01", "2026-12-31")
    assert spotify_bot.normalize_release_date(None) == ("0000-00-00", "0000-00-00")
    assert spotify_bot.normalize_release_date("bad-date") == ("0000-00-00", "0000-00-00")


def test_select_release_tracks_respects_source_group_when_album_group_omitted() -> None:
    """Regression test: Spotify omitting album_group must NOT bypass appears_on filter."""
    release = {"id": "rel1", "album_type": "album"}  # album_group intentionally absent!
    tracks = [
        {"uri": "spotify:track:t1", "artists": [{"id": "other"}]},
        {"uri": "spotify:track:t2", "artists": [{"id": "other"}, {"id": "a1"}]},
        {"uri": "spotify:local:foo", "artists": [{"id": "a1"}]},
        {"uri": None, "artists": [{"id": "a1"}]},
        {"uri": "spotify:track:t3", "artists": [{}]},  # missing id key
    ]
    assert spotify_bot.select_release_track_uris("appears_on", release, tracks, "a1") == [
        "spotify:track:t2"
    ]
    # Compilation always skipped
    comp = {"id": "rel2", "album_type": "compilation"}
    assert spotify_bot.select_release_track_uris("album", comp, tracks, "a1") == []
    # Own album keeps all valid spotify:track: URIs
    assert spotify_bot.select_release_track_uris("album", release, tracks, "a1") == [
        "spotify:track:t1",
        "spotify:track:t2",
        "spotify:track:t3",
    ]


def test_chunk_uris() -> None:
    uris = [f"spotify:track:{i}" for i in range(120)]
    chunks = spotify_bot.chunk_uris(uris, 50)
    assert [len(c) for c in chunks] == [50, 50, 20]


# ==================== 2. SQLITE STATE STORE & MIGRATION ====================


def test_state_store_migration_from_legacy_json(tmp_path: Path) -> None:
    legacy = tmp_path / "bot_state.json"
    legacy.write_text(
        json.dumps(
            {
                "initial_scan_done": True,
                "last_run_timestamp": 1791850439.0,
                "monitoring_index": 0,
                "artists_processed": {"a1": "2026-10-09", "a2": "2026-09-25"},
            }
        ),
        encoding="utf-8",
    )
    with StateStore(tmp_path / "state.db") as store:
        migrated = store.migrate_from_json(legacy)
        assert migrated == 2
        assert not legacy.exists()
        assert (tmp_path / "bot_state.json.migrated").exists()
        assert store.get_bool_meta("initial_scan_done") is True
        rec1 = store.get_artist("a1")
        assert rec1 is not None
        assert rec1.baseline_date == "2026-10-09"
        assert rec1.legacy_cutoff_date == "2026-10-09"
        assert rec1.is_fully_seeded is True


def test_state_store_corrupt_legacy_json_does_not_crash(tmp_path: Path) -> None:
    legacy = tmp_path / "bot_state.json"
    legacy.write_text("{corrupt", encoding="utf-8")
    with StateStore(tmp_path / "state.db") as store:
        assert store.migrate_from_json(legacy) == 0
        assert not legacy.exists()
        backups = list(tmp_path.glob("bot_state.json.corrupt.*"))
        assert len(backups) == 1


def test_write_health_atomic_leaves_no_tmp_file(tmp_path: Path) -> None:
    health_file = tmp_path / "health.json"
    write_health_atomic(health_file, {"heartbeat_ts": 123.0, "last_scan_status": "ok"})
    assert json.loads(health_file.read_text(encoding="utf-8"))["last_scan_status"] == "ok"
    assert list(tmp_path.glob("*.tmp.*")) == []


# ==================== 3. RATE LIMIT & PAGINATION ====================


def test_handle_rate_limit_retry_stop_and_shutdown() -> None:
    waited: list[float] = []
    action, sec = spotify_bot.handle_rate_limit(
        FakeHttpError(429, {"Retry-After": "10"}),
        wait_fn=waited.append,
    )
    assert action == spotify_bot.RateLimitAction.RETRY
    assert sec == 15
    assert waited == [15]

    waited.clear()
    action, sec = spotify_bot.handle_rate_limit(
        FakeHttpError(429, {"Retry-After": "5000"}),
        max_retry_after_sec=3600,
        wait_fn=waited.append,
    )
    assert action == spotify_bot.RateLimitAction.STOP
    assert sec == 5005
    assert waited == []

    ev = threading.Event()
    ev.set()
    action, _ = spotify_bot.handle_rate_limit(
        FakeHttpError(429, {"Retry-After": "100"}),
        shutdown_event=ev,
    )
    assert action == spotify_bot.RateLimitAction.SHUTDOWN

    action, _ = spotify_bot.handle_rate_limit(ValueError("not 429"))
    assert action == spotify_bot.RateLimitAction.NOT_RATE_LIMIT


def test_get_artist_releases_respects_limit_per_type_and_propagates_errors() -> None:
    sp = FakeSpotify(
        releases_by_artist={
            ("a1", "album"): [{"id": f"alb{i}"} for i in range(12)],
            ("a1", "single"): [{"id": f"sng{i}"} for i in range(3)],
            ("a1", "appears_on"): [{"id": "alb0"}, {"id": "feat1"}],  # alb0 duplicate
        }
    )
    rels = spotify_bot.get_artist_releases(sp, "a1", limit_per_type=5, market="UA")
    # alb0..alb4 (5), sng0..sng2 (3), feat1 (1) -> 9 unique; alb0 keeps primary 'album' group
    by_id = {r["id"]: g for g, r in rels}
    assert len(by_id) == 9
    assert by_id["alb0"] == "album"
    assert by_id["feat1"] == "appears_on"
    assert sp.artist_album_calls[0]["limit"] == 5

    # Propagates non-429 errors instead of swallowing them
    sp.album_error_plan[("a1", "single")] = [RuntimeError("boom")]
    with pytest.raises(RuntimeError, match="boom"):
        spotify_bot.get_artist_releases(sp, "a1", limit_per_type=5)


def test_get_all_album_tracks_paginates_past_50() -> None:
    tracks = [{"uri": f"spotify:track:{i}"} for i in range(125)]
    sp = FakeSpotify(tracks_by_album={"alb1": tracks})
    fetched = spotify_bot.get_all_album_tracks(sp, "alb1")
    assert len(fetched) == 125
    assert fetched[-1]["uri"] == "spotify:track:124"


# ==================== 4. END-TO-END SCAN SCENARIOS ====================


def test_new_artist_policy_all_adds_full_discography_and_resumes_after_429(tmp_path: Path) -> None:
    """Newly followed artist under NEW_ARTIST_POLICY=all adds all tracks, resuming mid-artist."""
    cfg = make_config(tmp_path, new_artist_policy="all")
    with StateStore(cfg.state_db) as store:
        store.set_meta("initial_scan_done", "true")

    tracks_rel1 = [{"uri": f"spotify:track:r1_{i}"} for i in range(60)]  # 2 chunks (50 + 10)
    tracks_rel2 = [{"uri": f"spotify:track:r2_{i}"} for i in range(3)]
    sp = FakeSpotify(
        followed_pages=[
            {"artists": {"items": [{"id": "a_new", "name": "NewArtist"}], "cursors": {"after": None}}}
        ],
        releases_by_artist={
            ("a_new", "album"): [
                {"id": "rel1", "name": "Old Album", "album_type": "album", "release_date": "2020-01-01"},
            ],
            ("a_new", "single"): [
                {"id": "rel2", "name": "New Single", "album_type": "single", "release_date": "2026-12-20"},
            ],
            ("a_new", "appears_on"): [],
        },
        tracks_by_album={"rel1": tracks_rel1, "rel2": tracks_rel2},
    )
    # Fail 2nd chunk of rel1 with short 429 -> must NOT duplicate chunk 1 (first 50 tracks)!
    sp.post_error_plan = [None, FakeHttpError(429, {"Retry-After": "10"})]

    waited: list[float] = []
    outcome = spotify_bot.run_daily_safe_scan(
        sp, cfg, now_fn=lambda: 1798156800.0, wait_fn=waited.append, alert_fn=lambda *_: None
    )
    assert outcome == "OK"
    assert waited == [15]
    all_posted = [uri for _, batch in sp.posted_batches for uri in batch]
    assert len(all_posted) == 63
    assert len(set(all_posted)) == 63  # zero duplicates!
    assert all(url == f"playlists/{VALID_PLAYLIST_ID}/items" for url, _ in sp.posted_batches)


def test_cross_artist_collab_deduplication_and_same_day_release(tmp_path: Path) -> None:
    """Two followed artists on the same collab track add it once; same-day 2nd release caught."""
    cfg = make_config(tmp_path, new_artist_policy="all")
    t0 = 1798156800.0  # 2026-12-25
    with StateStore(cfg.state_db) as store:
        store.set_meta("initial_scan_done", "true")
        store.upsert_artist("a1", baseline_date="2026-12-20", is_fully_seeded=True, last_scanned_at=0.0)
        store.upsert_artist("a2", baseline_date="2026-12-20", is_fully_seeded=True, last_scanned_at=0.0)

    collab_rel = {"id": "rel_collab", "name": "Collab", "album_type": "single", "release_date": "2026-12-25"}
    collab_track = {"uri": "spotify:track:collab_1", "artists": [{"id": "a1"}, {"id": "a2"}]}
    sp = FakeSpotify(
        followed_pages=[
            {
                "artists": {
                    "items": [{"id": "a1", "name": "A1"}, {"id": "a2", "name": "A2"}],
                    "cursors": {"after": None},
                }
            }
        ],
        releases_by_artist={
            ("a1", "single"): [collab_rel],
            ("a2", "appears_on"): [collab_rel],
        },
        tracks_by_album={"rel_collab": [collab_track]},
    )

    assert (
        spotify_bot.run_daily_safe_scan(
            sp, cfg, now_fn=lambda: t0, wait_fn=lambda _: None, alert_fn=lambda *_: None
        )
        == "OK"
    )
    assert [u for _, b in sp.posted_batches for u in b] == ["spotify:track:collab_1"]

    # Later the same day, A1 drops a 2nd release on 2026-12-25 -> next scan picks it up!
    second_rel = {"id": "rel_same_day_2", "name": "Drop 2", "album_type": "single", "release_date": "2026-12-25"}
    sp.releases_by_artist[("a1", "single")].append(second_rel)
    sp.tracks_by_album["rel_same_day_2"] = [{"uri": "spotify:track:drop_2", "artists": [{"id": "a1"}]}]
    sp.followed_calls = 0

    assert (
        spotify_bot.run_daily_safe_scan(
            sp,
            cfg,
            now_fn=lambda: t0 + 21 * 3600,
            wait_fn=lambda _: None,
            alert_fn=lambda *_: None,
        )
        == "OK"
    )
    assert [u for _, b in sp.posted_batches for u in b] == [
        "spotify:track:collab_1",
        "spotify:track:drop_2",
    ]


def test_fair_share_queue_and_blocked_until_prevent_tail_starvation(tmp_path: Path) -> None:
    """After hard 429 STOP, restart respects blocked_until and next run resumes tail artists first."""
    cfg = make_config(tmp_path, new_artist_policy="baseline")
    t0 = 1798156800.0
    with StateStore(cfg.state_db) as store:
        store.set_meta("initial_scan_done", "true")
        store.upsert_artist("a1", baseline_date="2026-12-20", is_fully_seeded=True, last_scanned_at=t0 - 90000)
        store.upsert_artist("a2", baseline_date="2026-12-20", is_fully_seeded=True, last_scanned_at=t0 - 89000)

    sp = FakeSpotify(
        followed_pages=[
            {
                "artists": {
                    "items": [{"id": "a1", "name": "A1"}, {"id": "a2", "name": "A2"}],
                    "cursors": {"after": None},
                }
            }
        ],
        releases_by_artist={
            ("a1", "single"): [],
            ("a2", "single"): [
                {"id": "rel_a2", "name": "A2 New", "album_type": "single", "release_date": "2026-12-25"}
            ],
        },
        tracks_by_album={"rel_a2": [{"uri": "spotify:track:a2_1", "artists": [{"id": "a2"}]}]},
    )
    # Hard 429 (>3600s) hits on a2
    sp.album_error_plan[("a2", "album")] = [FakeHttpError(429, {"Retry-After": "4000"})]

    alerts: list[tuple[str, str]] = []
    out1 = spotify_bot.run_daily_safe_scan(
        sp,
        cfg,
        now_fn=lambda: t0,
        wait_fn=lambda _: None,
        alert_fn=lambda _c, sev, title, _m: alerts.append((sev, title)),
    )
    assert out1 == "RATE_LIMITED"
    assert alerts and alerts[0][0] == "WARNING"

    # Immediate restart during cooldown is blocked (zero API calls)
    sp.followed_calls = 0
    out2 = spotify_bot.run_daily_safe_scan(
        sp, cfg, now_fn=lambda: t0 + 100, wait_fn=lambda _: None, alert_fn=lambda *_: None
    )
    assert out2 == "BLOCKED_COOLDOWN"
    assert sp.followed_calls == 0

    # After cooldown expires (even next calendar day!), a2 is scanned FIRST (a1 already fresh)
    sp.followed_calls = 0
    out3 = spotify_bot.run_daily_safe_scan(
        sp, cfg, now_fn=lambda: t0 + 4100, wait_fn=lambda _: None, alert_fn=lambda *_: None
    )
    assert out3 == "OK"
    assert [u for _, b in sp.posted_batches for u in b] == ["spotify:track:a2_1"]


def test_oauth_failure_alerts_once_per_24h_and_marks_health_unhealthy(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    sp = FakeSpotify(
        auth_manager=FakeAuthManager(
            token={"access_token": "old", "refresh_token": "revoked"},
            fail_exc=SpotifyOauthError("Refresh token revoked"),
        )
    )
    alerts: list[str] = []
    t0 = 1798156800.0
    out1 = spotify_bot.run_daily_safe_scan(
        sp,
        cfg,
        now_fn=lambda: t0,
        alert_fn=lambda _c, sev, title, _m: alerts.append(f"{sev}:{title}"),
    )
    out2 = spotify_bot.run_daily_safe_scan(
        sp,
        cfg,
        now_fn=lambda: t0 + 3600,  # within 24h cooldown
        alert_fn=lambda _c, sev, title, _m: alerts.append(f"{sev}:{title}"),
    )
    assert out1 == "AUTH_ERROR"
    assert out2 == "AUTH_ERROR"
    assert len(alerts) == 1  # deduplicated!
    health = json.loads(cfg.health_file.read_text(encoding="utf-8"))
    assert health["last_scan_status"] == "auth_error"


def test_followed_artists_handles_none_cursors_and_429_retry(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    sp = FakeSpotify(
        followed_pages=[{"artists": {"items": [], "cursors": None}}],
    )
    sp.followed_error_plan = [FakeHttpError(429, {"Retry-After": "1"})]
    waited: list[float] = []
    artists, action, _ = spotify_bot.get_followed_artists(
        sp, config=cfg, wait_fn=waited.append, now_fn=lambda: 1000.0
    )
    assert artists == []
    assert action is None
    assert waited == [6]


def test_sigterm_shutdown_exits_cleanly(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    sp = FakeSpotify(
        followed_pages=[
            {"artists": {"items": [{"id": "a1", "name": "A1"}], "cursors": {"after": None}}}
        ]
    )
    ev = threading.Event()
    ev.set()
    outcome = spotify_bot.run_daily_safe_scan(
        sp, cfg, now_fn=lambda: 1798156800.0, shutdown_event=ev, alert_fn=lambda *_: None
    )
    assert outcome == "SHUTDOWN"


def test_consecutive_errors_abort_and_alert(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, max_consecutive_errors=2)
    with StateStore(cfg.state_db) as store:
        store.set_meta("initial_scan_done", "true")
    sp = FakeSpotify(
        followed_pages=[
            {
                "artists": {
                    "items": [{"id": "a1", "name": "A1"}, {"id": "a2", "name": "A2"}],
                    "cursors": {"after": None},
                }
            }
        ]
    )
    sp.album_error_plan[("a1", "album")] = [RuntimeError("net1")]
    sp.album_error_plan[("a2", "album")] = [RuntimeError("net2")]
    alerts: list[str] = []
    outcome = spotify_bot.run_daily_safe_scan(
        sp,
        cfg,
        now_fn=lambda: 1798156800.0,
        wait_fn=lambda _: None,
        alert_fn=lambda _c, sev, title, _m: alerts.append(f"{sev}:{title}"),
    )
    assert outcome == "ABORTED_ERRORS"
    assert len(alerts) == 1 and alerts[0].startswith("ERROR:")


def test_send_alert_redacts_secrets_from_exception_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    cfg = make_config(
        tmp_path,
        telegram_bot_token="SECRET_TG_TOKEN_123",
        telegram_chat_id="723550550",
        alert_webhook_url="https://hooks.example.com/secret-hook-xyz",
    )

    def _boom(url: str, **_kwargs: Any) -> Any:
        raise RuntimeError(f"Connection failed for {url}")

    monkeypatch.setattr(spotify_bot.requests, "post", _boom)
    with caplog.at_level("WARNING"):
        spotify_bot.send_alert(cfg, "CRITICAL", "Auth", "Token expired")

    combined = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "SECRET_TG_TOKEN_123" not in combined
    assert "secret-hook-xyz" not in combined
    assert "<redacted>" in combined


# ==================== 429 QUOTA_EXCEEDED, READER POOL & DASHBOARD TESTS ====================


def test_raw_session_preserves_429_retry_after_and_quota_exceeded_over_real_http() -> None:
    """Prove via real loopback HTTPServer that urllib3 does NOT strip Retry-After or QUOTA_EXCEEDED."""
    from http.server import BaseHTTPRequestHandler, HTTPServer

    import spotipy

    class _QuotaHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass

        def do_GET(self) -> None:
            body = json.dumps(
                {
                    "error": {
                        "status": 429,
                        "message": "Too many requests",
                        "reason": "QUOTA_EXCEEDED",
                    }
                }
            ).encode("utf-8")
            self.send_response(429)
            self.send_header("Content-Type", "application/json")
            self.send_header("Retry-After", "86164")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = HTTPServer(("127.0.0.1", 0), _QuotaHandler)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        sp = spotipy.Spotify(
            auth="dummy-token",
            requests_session=spotify_bot._create_raw_session(),
            retries=0,
            status_retries=0,
            requests_timeout=5,
        )
        sp.prefix = f"http://127.0.0.1:{port}/v1/"

        with pytest.raises(spotipy.SpotifyException) as exc_info:
            sp.artist_albums("artist123", include_groups="album", limit=10)

        exc = exc_info.value
        assert exc.http_status == 429
        assert exc.headers.get("Retry-After") == "86164"
        assert spotify_bot.is_quota_exceeded(exc) is True

        slept: list[float] = []
        action, retry_after = spotify_bot.handle_rate_limit(
            exc, wait_fn=slept.append
        )
        assert action == spotify_bot.RateLimitAction.STOP
        assert retry_after == 86169  # 86164 + 5s buffer
        assert slept == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_quota_exceeded_without_retry_after_defaults_to_86400() -> None:
    class _QuotaErr(Exception):
        http_status = 429
        headers: dict[str, str] = {}
        reason = "QUOTA_EXCEEDED"
        msg = "Too many requests"

    slept: list[float] = []
    action, retry_after = spotify_bot.handle_rate_limit(_QuotaErr(), wait_fn=slept.append)
    assert action == spotify_bot.RateLimitAction.STOP
    assert retry_after == 86405  # 86400 + 5s buffer
    assert slept == []


def test_reader_pool_failover_on_quota_exceeded(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    with StateStore(cfg.state_db) as store:
        store.set_meta("initial_scan_done", "true")

    primary_sp = FakeSpotify(
        followed_pages=[
            {"artists": {"items": [{"id": "a1", "name": "Artist One"}], "cursors": {"after": None}}}
        ],
        releases_by_artist={
            ("a1", "album"): [
                {"id": "rel1", "name": "New Album", "album_type": "album", "release_date": "2026-12-27"}
            ]
        },
        tracks_by_album={
            "rel1": [{"uri": "spotify:track:t1", "name": "Track One", "artists": [{"id": "a1"}]}]
        },
    )

    class _QuotaErr(Exception):
        http_status = 429
        headers = {"Retry-After": "86400"}
        reason = "QUOTA_EXCEEDED"
        msg = "Too many requests"

    reader_sp = FakeSpotify()
    reader_sp.album_error_plan[("a1", "album")] = [_QuotaErr()]

    pool = spotify_bot.CatalogReaderPool(
        [
            spotify_bot.ReaderSlot(
                slot_id="reader_1631e480",
                label="reader-1 (1631...f2bb)",
                client=reader_sp,  # type: ignore[arg-type]
                is_primary=False,
                has_user_oauth=False,
            ),
            spotify_bot.ReaderSlot(
                slot_id="primary",
                label="primary (cid)",
                client=primary_sp,  # type: ignore[arg-type]
                is_primary=True,
                has_user_oauth=True,
            ),
        ]
    )

    now = 1798370000.0
    outcome = spotify_bot.run_daily_safe_scan(
        primary_sp,
        cfg,
        reader_pool=pool,
        now_fn=lambda: now,
        wait_fn=lambda _: None,
        alert_fn=lambda *_: None,
    )
    assert outcome == "OK"
    assert len(primary_sp.posted_batches) == 1
    assert primary_sp.posted_batches[0][1] == ["spotify:track:t1"]

    with StateStore(cfg.state_db) as store:
        assert store.get_float_meta("reader_blocked_until:reader_1631e480") > now + 80000
        assert store.get_float_meta("blocked_until") == 0.0
        run_row = store.conn.execute("SELECT * FROM scan_runs ORDER BY id DESC LIMIT 1").fetchone()
        assert run_row is not None
        assert run_row["outcome"] == "OK"
        assert run_row["tracks_added"] == 1
        track_row = store.conn.execute("SELECT track_name FROM added_tracks WHERE track_uri='spotify:track:t1'").fetchone()
        assert track_row["track_name"] == "Track One"


def test_secondary_reader_oauth_error_does_not_poison_primary_auth(tmp_path: Path) -> None:
    from spotipy.oauth2 import SpotifyOauthError

    cfg = make_config(tmp_path)
    with StateStore(cfg.state_db) as store:
        store.set_meta("initial_scan_done", "true")

    primary_sp = FakeSpotify(
        followed_pages=[
            {"artists": {"items": [{"id": "a1", "name": "Artist One"}], "cursors": {"after": None}}}
        ],
        releases_by_artist={("a1", "album"): []},
    )
    broken_reader = FakeSpotify()
    broken_reader.album_error_plan[("a1", "album")] = [SpotifyOauthError("invalid_client")]

    pool = spotify_bot.CatalogReaderPool(
        [
            spotify_bot.ReaderSlot(
                slot_id="reader_bad",
                label="reader-1 (bad)",
                client=broken_reader,  # type: ignore[arg-type]
                is_primary=False,
                has_user_oauth=False,
            ),
            spotify_bot.ReaderSlot(
                slot_id="primary",
                label="primary (cid)",
                client=primary_sp,  # type: ignore[arg-type]
                is_primary=True,
                has_user_oauth=True,
            ),
        ]
    )

    outcome = spotify_bot.run_daily_safe_scan(
        primary_sp,
        cfg,
        reader_pool=pool,
        now_fn=lambda: 1798370000.0,
        wait_fn=lambda _: None,
        alert_fn=lambda *_: None,
    )
    assert outcome == "OK"
    health = json.loads(cfg.health_file.read_text(encoding="utf-8"))
    assert health["last_scan_status"] == "ok"


def test_dashboard_endpoints_security_and_pwa_assets(tmp_path: Path) -> None:
    import urllib.error
    import urllib.request

    import web_dashboard

    cfg = make_config(
        tmp_path,
        client_id="aaaaaaaaaaaaaaaaaaaaaa",
        client_secret="SUPER_SECRET_SHOULD_NEVER_LEAK",
        playlist_id="3xJaoilpfaFJmnxZdKkkmr",
        reader_apps=(("1631e480ad8f402f95fd96412e80f2bb", "READER_SECRET_NEVER_LEAK"),),
        dashboard_host="127.0.0.1",
        dashboard_port=0,
    )

    server, thread = web_dashboard.start_dashboard_background(cfg)
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        # 1. Missing DB returns 200 initializing state (not 500)
        with urllib.request.urlopen(f"{base}/api/stats", timeout=5) as resp:
            assert resp.status == 200
            body_text = resp.read().decode("utf-8")
            assert "SUPER_SECRET_SHOULD_NEVER_LEAK" not in body_text
            assert "READER_SECRET_NEVER_LEAK" not in body_text
            data = json.loads(body_text)
            assert data["health"]["last_scan_status"] == "initializing"
            assert data["summary"]["playlist_url"] == "https://open.spotify.com/playlist/3xJaoilpfaFJmnxZdKkkmr"
            assert len(data["readers"]) == 2

        # 2. Populate DB and verify live stats
        with StateStore(cfg.state_db) as store:
            store.upsert_artist("6GhcI55xfZf5vqmmNqYzxW", artist_name="The Paradox", baseline_date="2026-12-23", is_fully_seeded=True, last_scanned_at=1798370000.0)
            store.mark_release_seen("4GpCWUYCFhE8ZelUvMsCob", "6GhcI55xfZf5vqmmNqYzxW", source_group="single", release_date="2026-12-23", precision="day", status="completed", processed_at=1798370000.0, release_name="A Thousand Miles")
            store.record_added_tracks(["spotify:track:7dH5ZE4SqM75UtoRwVputr"], release_id="4GpCWUYCFhE8ZelUvMsCob", artist_id="6GhcI55xfZf5vqmmNqYzxW", added_at=1798370000.0, track_names={"spotify:track:7dH5ZE4SqM75UtoRwVputr": "A Thousand Miles"})
            store.record_scan_run(started_at=1798369900.0, finished_at=1798370000.0, outcome="OK", artists_total=1, artists_checked=1, new_releases=1, tracks_added=1, rate_limits_429=0, errors=0, duration_sec=100.0)

        with urllib.request.urlopen(f"{base}/api/stats", timeout=5) as resp:
            stats = json.loads(resp.read().decode("utf-8"))
            assert stats["summary"]["artists_total"] == 1
            assert stats["summary"]["added_tracks_total"] == 1
            assert stats["recent_releases"][0]["release_name"] == "A Thousand Miles"
            assert stats["recent_runs"][0]["outcome"] == "OK"

        # 3. HTML + CSP + PWA manifest & iOS icon
        with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
            assert resp.status == 200
            assert "script-src 'self'" in resp.headers.get("Content-Security-Policy", "")
            assert resp.headers.get("X-Frame-Options") == "DENY"
            html = resp.read().decode("utf-8")
            assert "apple-mobile-web-app-capable" in html
            assert "manifest.webmanifest" in html

        with urllib.request.urlopen(f"{base}/manifest.webmanifest", timeout=5) as resp:
            manifest = json.loads(resp.read().decode("utf-8"))
            assert manifest["display"] == "standalone"

        with urllib.request.urlopen(f"{base}/apple-touch-icon.png", timeout=5) as resp:
            png = resp.read()
            assert png.startswith(b"\x89PNG\r\n\x1a\n")

        with urllib.request.urlopen(f"{base}/healthz", timeout=5) as resp:
            assert resp.status == 200

        # 4. POST rejected with 405 Method Not Allowed
        req = urllib.request.Request(f"{base}/", method="POST", data=b"{}")
        with pytest.raises(urllib.error.HTTPError) as http_err:
            urllib.request.urlopen(req, timeout=5)
        assert http_err.value.code == 405
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_dual_oauth_relay_runs_when_primary_is_in_cooldown(tmp_path: Path) -> None:
    """When primary is blocked by 429, a secondary OAuth slot runs the entire scan & playlist write."""
    now = 1798480000.0
    cfg = make_config(tmp_path)
    with StateStore(cfg.state_db) as store:
        store.set_meta("initial_scan_done", "true")
        store.set_meta("reader_blocked_until:primary", str(now + 60000))
        store.set_meta("blocked_until", str(now + 60000))

    primary_sp = FakeSpotify()
    relay_sp = FakeSpotify(
        followed_pages=[
            {"artists": {"items": [{"id": "a1", "name": "Relay Artist"}], "cursors": {"after": None}}}
        ],
        releases_by_artist={
            ("a1", "single"): [
                {"id": "rel9", "name": "Relay Single", "album_type": "single", "release_date": "2026-12-28"}
            ]
        },
        tracks_by_album={
            "rel9": [{"uri": "spotify:track:relay1", "name": "Relay Track", "artists": [{"id": "a1"}]}]
        },
    )

    pool = spotify_bot.CatalogReaderPool(
        [
            spotify_bot.ReaderSlot(
                slot_id="reader_1631e480",
                label="reader-1 (1631...f2bb)",
                client=relay_sp,  # type: ignore[arg-type]
                is_primary=False,
                has_user_oauth=True,
            ),
            spotify_bot.ReaderSlot(
                slot_id="primary",
                label="primary (cid)",
                client=primary_sp,  # type: ignore[arg-type]
                is_primary=True,
                has_user_oauth=True,
            ),
        ]
    )

    outcome = spotify_bot.run_daily_safe_scan(
        primary_sp,
        cfg,
        reader_pool=pool,
        now_fn=lambda: now,
        wait_fn=lambda _: None,
        alert_fn=lambda *_: None,
    )
    assert outcome == "OK"
    assert len(primary_sp.posted_batches) == 0
    assert len(relay_sp.posted_batches) == 1
    assert relay_sp.posted_batches[0][1] == ["spotify:track:relay1"]
