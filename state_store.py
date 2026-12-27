"""SQLite WAL state store, legacy bot_state.json migrator, and atomic health writer."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

logger = logging.getLogger("spotify_tracker")


@dataclass(frozen=True)
class ArtistRecord:
    artist_id: str
    artist_name: str
    baseline_date: str
    legacy_cutoff_date: str | None
    is_fully_seeded: bool
    last_scanned_at: float
    last_appears_on_at: float
    first_seen_at: float


class StateStore:
    """Crash-safe SQLite WAL ledger for artist scan state, seen releases, and added tracks."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        self.conn.row_factory = sqlite3.Row
        self._configure()
        self._init_schema()

    def _configure(self) -> None:
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA synchronous=FULL;")
        self.conn.execute("PRAGMA foreign_keys=ON;")
        self.conn.execute("PRAGMA busy_timeout=5000;")

    def _init_schema(self) -> None:
        with self.conn:
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS artists (
                    artist_id TEXT PRIMARY KEY,
                    artist_name TEXT NOT NULL DEFAULT '',
                    baseline_date TEXT NOT NULL DEFAULT '0000-00-00',
                    legacy_cutoff_date TEXT,
                    is_fully_seeded INTEGER NOT NULL DEFAULT 0,
                    last_scanned_at REAL NOT NULL DEFAULT 0.0,
                    last_appears_on_at REAL NOT NULL DEFAULT 0.0,
                    first_seen_at REAL NOT NULL DEFAULT 0.0
                );

                CREATE TABLE IF NOT EXISTS seen_releases (
                    release_id TEXT NOT NULL,
                    artist_id TEXT NOT NULL,
                    source_group TEXT NOT NULL,
                    release_date TEXT NOT NULL,
                    release_date_precision TEXT NOT NULL DEFAULT 'day',
                    status TEXT NOT NULL DEFAULT 'completed',
                    processed_at REAL NOT NULL,
                    release_name TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (release_id, artist_id)
                );

                CREATE TABLE IF NOT EXISTS added_tracks (
                    track_uri TEXT PRIMARY KEY,
                    release_id TEXT NOT NULL,
                    artist_id TEXT NOT NULL,
                    added_at REAL NOT NULL,
                    track_name TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS scan_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    started_at REAL NOT NULL,
                    finished_at REAL NOT NULL,
                    outcome TEXT NOT NULL,
                    artists_total INTEGER NOT NULL DEFAULT 0,
                    artists_checked INTEGER NOT NULL DEFAULT 0,
                    new_releases INTEGER NOT NULL DEFAULT 0,
                    tracks_added INTEGER NOT NULL DEFAULT 0,
                    rate_limits_429 INTEGER NOT NULL DEFAULT 0,
                    errors INTEGER NOT NULL DEFAULT 0,
                    duration_sec REAL NOT NULL DEFAULT 0.0
                );

                CREATE INDEX IF NOT EXISTS idx_artists_last_scanned
                    ON artists (last_scanned_at ASC);

                CREATE INDEX IF NOT EXISTS idx_seen_releases_artist
                    ON seen_releases (artist_id);

                CREATE INDEX IF NOT EXISTS idx_seen_releases_processed
                    ON seen_releases (processed_at DESC);

                CREATE INDEX IF NOT EXISTS idx_added_tracks_added_at
                    ON added_tracks (added_at DESC);

                CREATE INDEX IF NOT EXISTS idx_added_tracks_artist
                    ON added_tracks (artist_id);

                CREATE INDEX IF NOT EXISTS idx_added_tracks_release
                    ON added_tracks (release_id);

                CREATE INDEX IF NOT EXISTS idx_scan_runs_started
                    ON scan_runs (started_at DESC);
                """
            )
            self._ensure_column("seen_releases", "release_name", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column("added_tracks", "track_name", "TEXT NOT NULL DEFAULT ''")

    def _ensure_column(self, table: str, column: str, definition: str) -> None:
        cols = {
            row["name"] for row in self.conn.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if column not in cols:
            self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> StateStore:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    # ---------- Metadata helpers ----------

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute(
            "SELECT value FROM metadata WHERE key = ?", (key,)
        ).fetchone()
        return row["value"] if row is not None else default

    def set_meta(self, key: str, value: str) -> None:
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO metadata (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, str(value)),
            )

    def get_float_meta(self, key: str, default: float = 0.0) -> float:
        raw = self.get_meta(key)
        if raw is None:
            return default
        try:
            return float(raw)
        except ValueError:
            return default

    def get_bool_meta(self, key: str, default: bool = False) -> bool:
        raw = self.get_meta(key)
        if raw is None:
            return default
        return raw.lower() in {"1", "true", "yes"}

    # ---------- Artist operations ----------

    @staticmethod
    def _row_to_artist(row: sqlite3.Row) -> ArtistRecord:
        return ArtistRecord(
            artist_id=row["artist_id"],
            artist_name=row["artist_name"],
            baseline_date=row["baseline_date"],
            legacy_cutoff_date=row["legacy_cutoff_date"],
            is_fully_seeded=bool(row["is_fully_seeded"]),
            last_scanned_at=float(row["last_scanned_at"]),
            last_appears_on_at=float(row["last_appears_on_at"]),
            first_seen_at=float(row["first_seen_at"]),
        )

    def get_artist(self, artist_id: str) -> ArtistRecord | None:
        row = self.conn.execute(
            "SELECT * FROM artists WHERE artist_id = ?", (artist_id,)
        ).fetchone()
        return self._row_to_artist(row) if row is not None else None

    def get_all_artists(self) -> dict[str, ArtistRecord]:
        rows = self.conn.execute("SELECT * FROM artists").fetchall()
        return {row["artist_id"]: self._row_to_artist(row) for row in rows}

    def sync_artist_names(self, pairs: list[tuple[str, str]]) -> int:
        """Update artist_name for already-tracked artists in a single transaction (0 API calls)."""
        cleaned = [(name.strip(), aid) for aid, name in pairs if aid and name and name.strip()]
        if not cleaned:
            return 0
        with self.conn:
            cursor = self.conn.executemany(
                "UPDATE artists SET artist_name = ? WHERE artist_id = ? AND artist_name != ?",
                [(name, aid, name) for name, aid in cleaned],
            )
        return cursor.rowcount if cursor.rowcount is not None and cursor.rowcount >= 0 else 0

    def upsert_artist(
        self,
        artist_id: str,
        *,
        artist_name: str = "",
        baseline_date: str = "0000-00-00",
        legacy_cutoff_date: str | None = None,
        is_fully_seeded: bool = False,
        last_scanned_at: float = 0.0,
        last_appears_on_at: float = 0.0,
        first_seen_at: float | None = None,
    ) -> ArtistRecord:
        now = time.time() if first_seen_at is None else first_seen_at
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO artists (
                    artist_id, artist_name, baseline_date, legacy_cutoff_date,
                    is_fully_seeded, last_scanned_at, last_appears_on_at, first_seen_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(artist_id) DO UPDATE SET
                    artist_name = CASE WHEN excluded.artist_name != '' THEN excluded.artist_name ELSE artists.artist_name END,
                    baseline_date = CASE WHEN excluded.baseline_date > artists.baseline_date THEN excluded.baseline_date ELSE artists.baseline_date END,
                    legacy_cutoff_date = excluded.legacy_cutoff_date,
                    is_fully_seeded = MAX(artists.is_fully_seeded, excluded.is_fully_seeded),
                    last_scanned_at = MAX(artists.last_scanned_at, excluded.last_scanned_at),
                    last_appears_on_at = MAX(artists.last_appears_on_at, excluded.last_appears_on_at)
                """,
                (
                    artist_id,
                    artist_name,
                    baseline_date,
                    legacy_cutoff_date,
                    int(is_fully_seeded),
                    float(last_scanned_at),
                    float(last_appears_on_at),
                    float(now),
                ),
            )
        rec = self.get_artist(artist_id)
        assert rec is not None
        return rec

    def mark_artist_scanned(
        self,
        artist_id: str,
        *,
        artist_name: str,
        baseline_date: str,
        is_fully_seeded: bool,
        scanned_at: float,
        checked_appears_on: bool,
        clear_legacy_cutoff: bool = True,
    ) -> None:
        existing = self.get_artist(artist_id)
        effective_baseline = baseline_date
        if existing is not None and existing.baseline_date > effective_baseline:
            effective_baseline = existing.baseline_date

        legacy_cutoff = (
            None
            if clear_legacy_cutoff
            else (existing.legacy_cutoff_date if existing else None)
        )
        appears_on_ts = (
            scanned_at
            if checked_appears_on
            else (existing.last_appears_on_at if existing else 0.0)
        )
        first_seen = existing.first_seen_at if existing else scanned_at

        with self.conn:
            self.conn.execute(
                """
                INSERT INTO artists (
                    artist_id, artist_name, baseline_date, legacy_cutoff_date,
                    is_fully_seeded, last_scanned_at, last_appears_on_at, first_seen_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(artist_id) DO UPDATE SET
                    artist_name = excluded.artist_name,
                    baseline_date = excluded.baseline_date,
                    legacy_cutoff_date = excluded.legacy_cutoff_date,
                    is_fully_seeded = excluded.is_fully_seeded,
                    last_scanned_at = excluded.last_scanned_at,
                    last_appears_on_at = excluded.last_appears_on_at
                """,
                (
                    artist_id,
                    artist_name,
                    effective_baseline,
                    legacy_cutoff,
                    int(is_fully_seeded),
                    float(scanned_at),
                    float(appears_on_ts),
                    float(first_seen),
                ),
            )

    # ---------- Release & Track idempotency ----------

    def is_release_seen(self, release_id: str, artist_id: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM seen_releases WHERE release_id = ? AND artist_id = ?",
            (release_id, artist_id),
        ).fetchone()
        return row is not None

    def mark_release_seen(
        self,
        release_id: str,
        artist_id: str,
        *,
        source_group: str,
        release_date: str,
        precision: str,
        status: str,
        processed_at: float,
        release_name: str = "",
    ) -> None:
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO seen_releases (
                    release_id, artist_id, source_group, release_date,
                    release_date_precision, status, processed_at, release_name
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(release_id, artist_id) DO UPDATE SET
                    status = excluded.status,
                    processed_at = excluded.processed_at,
                    release_name = CASE
                        WHEN excluded.release_name != '' THEN excluded.release_name
                        ELSE seen_releases.release_name
                    END
                """,
                (
                    release_id,
                    artist_id,
                    source_group,
                    release_date,
                    precision,
                    status,
                    float(processed_at),
                    str(release_name or ""),
                ),
            )

    def filter_new_track_uris(self, track_uris: list[str]) -> list[str]:
        """Return unique URIs preserving order, excluding any already recorded in added_tracks."""
        deduped = list(dict.fromkeys(track_uris))
        if not deduped:
            return []

        existing: set[str] = set()
        # Query in chunks to stay well below SQLite's bind parameter limit (999)
        for i in range(0, len(deduped), 500):
            chunk = deduped[i : i + 500]
            placeholders = ",".join("?" for _ in chunk)
            rows = self.conn.execute(
                f"SELECT track_uri FROM added_tracks WHERE track_uri IN ({placeholders})",
                chunk,
            ).fetchall()
            existing.update(row["track_uri"] for row in rows)

        return [uri for uri in deduped if uri not in existing]

    def record_added_tracks(
        self,
        track_uris: list[str],
        *,
        release_id: str,
        artist_id: str,
        added_at: float,
        track_names: Mapping[str, str] | None = None,
    ) -> int:
        if not track_uris:
            return 0
        names_map = track_names or {}
        with self.conn:
            cursor = self.conn.executemany(
                """
                INSERT OR IGNORE INTO added_tracks (
                    track_uri, release_id, artist_id, added_at, track_name
                )
                VALUES (?, ?, ?, ?, ?)
                """,
                [
                    (uri, release_id, artist_id, float(added_at), str(names_map.get(uri) or ""))
                    for uri in track_uris
                ],
            )
        return cursor.rowcount if cursor.rowcount is not None and cursor.rowcount >= 0 else len(track_uris)

    def record_scan_run(
        self,
        *,
        started_at: float,
        finished_at: float,
        outcome: str,
        artists_total: int,
        artists_checked: int,
        new_releases: int,
        tracks_added: int,
        rate_limits_429: int,
        errors: int,
        duration_sec: float,
    ) -> None:
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO scan_runs (
                    started_at, finished_at, outcome, artists_total,
                    artists_checked, new_releases, tracks_added,
                    rate_limits_429, errors, duration_sec
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    float(started_at),
                    float(finished_at),
                    str(outcome),
                    int(artists_total),
                    int(artists_checked),
                    int(new_releases),
                    int(tracks_added),
                    int(rate_limits_429),
                    int(errors),
                    float(duration_sec),
                ),
            )

    def count_added_tracks(self) -> int:
        row = self.conn.execute("SELECT COUNT(*) AS cnt FROM added_tracks").fetchone()
        return int(row["cnt"]) if row is not None else 0

    def get_stats(self) -> dict[str, Any]:
        artists_cnt = self.conn.execute("SELECT COUNT(*) AS cnt FROM artists").fetchone()["cnt"]
        seeded_cnt = self.conn.execute(
            "SELECT COUNT(*) AS cnt FROM artists WHERE is_fully_seeded = 1"
        ).fetchone()["cnt"]
        releases_cnt = self.conn.execute(
            "SELECT COUNT(*) AS cnt FROM seen_releases"
        ).fetchone()["cnt"]
        tracks_cnt = self.count_added_tracks()
        return {
            "db_path": str(self.db_path),
            "initial_scan_done": self.get_bool_meta("initial_scan_done", False),
            "artists_tracked": int(artists_cnt),
            "artists_fully_seeded": int(seeded_cnt),
            "seen_releases": int(releases_cnt),
            "added_tracks": int(tracks_cnt),
            "blocked_until": self.get_float_meta("blocked_until", 0.0),
            "last_completed_scan_ts": self.get_float_meta("last_completed_scan_ts", 0.0),
        }

    # ---------- One-time migration from legacy bot_state.json ----------

    def migrate_from_json(self, json_path: Path) -> int:
        """Import legacy bot_state.json into SQLite if the artists table is empty."""
        if not json_path.exists():
            return 0

        existing_cnt = self.conn.execute("SELECT COUNT(*) AS cnt FROM artists").fetchone()["cnt"]
        if existing_cnt > 0:
            return 0

        try:
            with open(json_path, "r", encoding="utf-8") as fh:
                legacy = json.load(fh)
        except (OSError, json.JSONDecodeError) as exc:
            backup = json_path.with_name(f"{json_path.name}.corrupt.{int(time.time())}")
            logger.error(
                "legacy_state_corrupt path=%s backup=%s error=%s",
                json_path,
                backup,
                exc,
            )
            try:
                os.replace(json_path, backup)
            except OSError:
                pass
            return 0

        if not isinstance(legacy, dict):
            return 0

        initial_done = bool(legacy.get("initial_scan_done", False))
        last_run_ts = float(legacy.get("last_run_timestamp", 0.0) or 0.0)
        monitoring_index = int(legacy.get("monitoring_index", 0) or 0)
        artists_processed = legacy.get("artists_processed") or {}

        # If monitoring_index > 0, the legacy scan was interrupted, so set last_scanned_at=0
        # so the next run picks up safely without skipping anyone.
        migrated_scanned_at = last_run_ts if monitoring_index == 0 else 0.0
        now_ts = time.time()

        migrated = 0
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO metadata (key, value) VALUES ('initial_scan_done', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                ("true" if initial_done else "false",),
            )
            if last_run_ts > 0 and monitoring_index == 0:
                self.conn.execute(
                    """
                    INSERT INTO metadata (key, value) VALUES ('last_completed_scan_ts', ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (str(last_run_ts),),
                )

            if isinstance(artists_processed, dict):
                for artist_id, last_date in artists_processed.items():
                    if not isinstance(artist_id, str) or not artist_id.strip():
                        continue
                    safe_date = str(last_date or "0000-00-00").strip()
                    self.conn.execute(
                        """
                        INSERT OR IGNORE INTO artists (
                            artist_id, artist_name, baseline_date, legacy_cutoff_date,
                            is_fully_seeded, last_scanned_at, last_appears_on_at, first_seen_at
                        ) VALUES (?, '', ?, ?, 1, ?, ?, ?)
                        """,
                        (
                            artist_id,
                            safe_date,
                            safe_date,
                            migrated_scanned_at,
                            migrated_scanned_at,
                            now_ts,
                        ),
                    )
                    migrated += 1

        migrated_backup = json_path.with_name(f"{json_path.name}.migrated")
        try:
            os.replace(json_path, migrated_backup)
        except OSError as exc:
            logger.warning(
                "legacy_state_rename_failed path=%s target=%s error=%s",
                json_path,
                migrated_backup,
                exc,
            )

        logger.info(
            "legacy_state_migrated source=%s artists=%d initial_scan_done=%s",
            json_path,
            migrated,
            initial_done,
        )
        return migrated


def write_health_atomic(health_file: Path, payload: dict[str, Any]) -> None:
    """Atomically write health JSON using temp file + fsync + os.replace."""
    health_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = health_file.with_name(f".{health_file.name}.tmp.{os.getpid()}")
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, health_file)
    except OSError:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise
