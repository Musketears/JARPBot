"""SQLite storage for plays, stats, playlists and track metadata.

The table layout matches musicBot2's ``bot_data.db``, so the old database file can be copied
into ``data/`` and used directly (the games tables in it are simply ignored).
"""
from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from typing import Any

import aiosqlite

from .source import TrackInfo

log = logging.getLogger(__name__)

# Each entry runs once, in order; PRAGMA user_version records how many have run.
MIGRATIONS = [
    # 1: the music tables from musicBot2 (IF NOT EXISTS so an old database passes through).
    """
    CREATE TABLE IF NOT EXISTS song_plays (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id TEXT,
        song_title TEXT,
        song_artist TEXT,
        song_url TEXT,
        played_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE IF NOT EXISTS song_stats (
        song_title TEXT,
        song_artist TEXT,
        song_url TEXT,
        play_count INTEGER DEFAULT 0,
        first_played TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        last_played TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (song_title, song_artist)
    );
    CREATE TABLE IF NOT EXISTS playlists (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id TEXT,
        name TEXT,
        description TEXT,
        is_public BOOLEAN DEFAULT 0,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(user_id, name)
    );
    CREATE TABLE IF NOT EXISTS playlist_songs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        playlist_id INTEGER,
        song_title TEXT,
        song_artist TEXT,
        song_url TEXT,
        youtube_id TEXT,
        position INTEGER,
        added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    CREATE INDEX IF NOT EXISTS idx_song_plays_user_id ON song_plays(user_id);
    CREATE INDEX IF NOT EXISTS idx_song_plays_song ON song_plays(song_title, song_artist);
    CREATE INDEX IF NOT EXISTS idx_song_plays_date ON song_plays(played_at);
    CREATE INDEX IF NOT EXISTS idx_playlists_user_id ON playlists(user_id);
    CREATE INDEX IF NOT EXISTS idx_playlists_public ON playlists(is_public);
    CREATE INDEX IF NOT EXISTS idx_playlist_songs_playlist_id ON playlist_songs(playlist_id);
    CREATE INDEX IF NOT EXISTS idx_playlist_songs_position ON playlist_songs(playlist_id, position);
    """,
    # 2: metadata for songs we've seen, so a known link needs no lookup before queueing.
    """
    CREATE TABLE IF NOT EXISTS tracks (
        key TEXT PRIMARY KEY,
        url TEXT NOT NULL,
        title TEXT NOT NULL,
        duration INTEGER DEFAULT 0,
        thumbnail TEXT,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """,
]

# musicBot2 recorded every play with this artist; keep it so old and new stats line up.
DEFAULT_ARTIST = "YouTube"


class Database:
    def __init__(self, path: Path):
        self.path = path
        self.conn: aiosqlite.Connection | None = None

    async def connect(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = await aiosqlite.connect(self.path)
        self.conn.row_factory = aiosqlite.Row
        await self.conn.execute("PRAGMA journal_mode=WAL")
        await self._migrate()

    async def close(self) -> None:
        if self.conn:
            await self.conn.close()
            self.conn = None

    async def _migrate(self) -> None:
        assert self.conn
        (version,) = await (await self.conn.execute("PRAGMA user_version")).fetchone()
        for i, sql in enumerate(MIGRATIONS[version:], start=version + 1):
            log.info("Applying database migration %d", i)
            await self.conn.executescript(sql)
            await self.conn.execute(f"PRAGMA user_version = {i}")
            await self.conn.commit()

    async def _all(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        assert self.conn
        async with self.conn.execute(sql, args) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def _one(self, sql: str, *args: Any) -> dict[str, Any] | None:
        rows = await self._all(sql, *args)
        return rows[0] if rows else None

    async def _scalar(self, sql: str, *args: Any) -> Any:
        assert self.conn
        async with self.conn.execute(sql, args) as cur:
            row = await cur.fetchone()
            return row[0] if row else None

    async def _write(self, sql: str, *args: Any) -> int:
        assert self.conn
        cur = await self.conn.execute(sql, args)
        await self.conn.commit()
        return cur.lastrowid

    # ---- tracks ------------------------------------------------------------------------
    async def get_track(self, key: str) -> TrackInfo | None:
        row = await self._one("SELECT key, url, title, duration, thumbnail FROM tracks WHERE key = ?", key)
        return TrackInfo(**row) if row else None

    async def upsert_track(self, t: TrackInfo) -> None:
        await self._write(
            """INSERT INTO tracks (key, url, title, duration, thumbnail) VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(key) DO UPDATE SET url=excluded.url, title=excluded.title,
               duration=excluded.duration, thumbnail=excluded.thumbnail, updated_at=CURRENT_TIMESTAMP""",
            t.key, t.url, t.title, t.duration, t.thumbnail,
        )

    # ---- plays & stats -----------------------------------------------------------------
    async def record_play(self, user_id: int, title: str, url: str, artist: str = DEFAULT_ARTIST) -> None:
        assert self.conn
        await self.conn.execute(
            "INSERT INTO song_plays (user_id, song_title, song_artist, song_url) VALUES (?, ?, ?, ?)",
            (str(user_id), title, artist, url),
        )
        await self.conn.execute(
            """INSERT INTO song_stats (song_title, song_artist, song_url, play_count) VALUES (?, ?, ?, 1)
               ON CONFLICT(song_title, song_artist) DO UPDATE SET
               play_count = play_count + 1, last_played = CURRENT_TIMESTAMP""",
            (title, artist, url),
        )
        await self.conn.commit()

    async def user_history(self, user_id: int, limit: int = 5) -> list[dict]:
        return await self._all(
            "SELECT song_title, song_artist, song_url, played_at FROM song_plays "
            "WHERE user_id = ? ORDER BY played_at DESC LIMIT ?", str(user_id), limit)

    async def user_favorites(self, user_id: int, limit: int = 10) -> list[dict]:
        return await self._all(
            "SELECT song_title, song_artist, song_url, COUNT(*) AS play_count FROM song_plays "
            "WHERE user_id = ? GROUP BY song_title, song_artist ORDER BY play_count DESC LIMIT ?",
            str(user_id), limit)

    async def user_summary(self, user_id: int) -> dict:
        uid = str(user_id)
        return {
            "total_plays": await self._scalar("SELECT COUNT(*) FROM song_plays WHERE user_id = ?", uid),
            "unique_songs": await self._scalar(
                "SELECT COUNT(DISTINCT song_title || ' - ' || song_artist) FROM song_plays WHERE user_id = ?", uid),
            "today_plays": await self._scalar(
                "SELECT COUNT(*) FROM song_plays WHERE user_id = ? AND DATE(played_at) = DATE('now')", uid),
        }

    async def top_songs(self, limit: int = 10) -> list[dict]:
        return await self._all(
            "SELECT song_title, song_artist, song_url, play_count FROM song_stats "
            "ORDER BY play_count DESC LIMIT ?", limit)

    async def recent_plays(self, hours: int = 24, limit: int = 15) -> list[dict]:
        return await self._all(
            "SELECT song_title, song_artist, song_url, user_id, played_at FROM song_plays "
            "WHERE played_at >= datetime('now', ?) ORDER BY played_at DESC LIMIT ?",
            f"-{int(hours)} hours", limit)

    async def totals(self) -> dict:
        return {
            "total_plays": await self._scalar("SELECT COUNT(*) FROM song_plays"),
            "unique_songs": await self._scalar("SELECT COUNT(*) FROM song_stats"),
        }

    async def wrapped_stats(self, user_id: int) -> dict:
        uid = str(user_id)
        summary = await self.user_summary(user_id)
        top_songs = await self._all(
            "SELECT song_title, song_artist, COUNT(*) AS play_count FROM song_plays WHERE user_id = ? "
            "GROUP BY song_title, song_artist ORDER BY play_count DESC LIMIT 10", uid)
        first = await self._one(
            "SELECT song_title, song_artist, played_at FROM song_plays WHERE user_id = ? "
            "ORDER BY played_at ASC LIMIT 1", uid)
        hour = await self._scalar(
            "SELECT strftime('%H', played_at) AS hour FROM song_plays WHERE user_id = ? "
            "GROUP BY hour ORDER BY COUNT(*) DESC LIMIT 1", uid)
        top_artists = await self._all(
            "SELECT song_artist AS artist, COUNT(*) AS play_count FROM song_plays "
            "WHERE user_id = ? AND song_artist != ? GROUP BY song_artist ORDER BY play_count DESC LIMIT 5",
            uid, DEFAULT_ARTIST)
        return {
            "total_plays": summary["total_plays"],
            "unique_songs": summary["unique_songs"],
            "top_songs": top_songs,
            "first_song": first,
            "favorite_hour": int(hour) if hour is not None else None,
            "days_with_music": await self._scalar(
                "SELECT COUNT(DISTINCT DATE(played_at)) FROM song_plays WHERE user_id = ?", uid),
            "top_artists": top_artists,
            "plays_this_year": await self._scalar(
                "SELECT COUNT(*) FROM song_plays WHERE user_id = ? AND strftime('%Y', played_at) = ?",
                uid, str(datetime.now().year)),
        }

    # ---- playlists ---------------------------------------------------------------------
    _PLAYLIST_COLS = ("id, user_id, name, description, is_public, created_at, updated_at, "
                      "(SELECT COUNT(*) FROM playlist_songs WHERE playlist_id = playlists.id) AS song_count")

    async def create_playlist(self, user_id: int, name: str, description: str = "") -> int:
        return await self._write(
            "INSERT INTO playlists (user_id, name, description, is_public) VALUES (?, ?, ?, 0)",
            str(user_id), name, description)

    async def get_playlist(self, playlist_id: int) -> dict | None:
        row = await self._one(f"SELECT {self._PLAYLIST_COLS} FROM playlists WHERE id = ?", playlist_id)
        if row:
            row["is_public"] = bool(row["is_public"])
        return row

    async def user_playlists(self, user_id: int) -> list[dict]:
        return await self._all(
            f"SELECT {self._PLAYLIST_COLS} FROM playlists WHERE user_id = ? ORDER BY updated_at DESC",
            str(user_id))

    async def public_playlists(self, limit: int = 10) -> list[dict]:
        return await self._all(
            f"SELECT {self._PLAYLIST_COLS} FROM playlists WHERE is_public = 1 ORDER BY updated_at DESC LIMIT ?",
            limit)

    async def playlist_songs(self, playlist_id: int) -> list[dict]:
        return await self._all(
            "SELECT id, song_title, song_artist, song_url, youtube_id, position, added_at "
            "FROM playlist_songs WHERE playlist_id = ? ORDER BY position", playlist_id)

    async def add_playlist_song(self, playlist_id: int, t: TrackInfo) -> None:
        assert self.conn
        pos = await self._scalar("SELECT COALESCE(MAX(position), 0) + 1 FROM playlist_songs WHERE playlist_id = ?",
                                 playlist_id)
        yt_id = t.key.removeprefix("youtube_") if t.key.startswith("youtube_") else None
        await self.conn.execute(
            "INSERT INTO playlist_songs (playlist_id, song_title, song_artist, song_url, youtube_id, position) "
            "VALUES (?, ?, ?, ?, ?, ?)", (playlist_id, t.title, DEFAULT_ARTIST, t.url, yt_id, pos))
        await self.conn.execute("UPDATE playlists SET updated_at = CURRENT_TIMESTAMP WHERE id = ?", (playlist_id,))
        await self.conn.commit()

    async def remove_playlist_song(self, playlist_id: int, song_id: int) -> bool:
        assert self.conn
        pos = await self._scalar("SELECT position FROM playlist_songs WHERE id = ? AND playlist_id = ?",
                                 song_id, playlist_id)
        if pos is None:
            return False
        await self.conn.execute("DELETE FROM playlist_songs WHERE id = ?", (song_id,))
        await self.conn.execute(
            "UPDATE playlist_songs SET position = position - 1 WHERE playlist_id = ? AND position > ?",
            (playlist_id, pos))
        await self.conn.execute("UPDATE playlists SET updated_at = CURRENT_TIMESTAMP WHERE id = ?", (playlist_id,))
        await self.conn.commit()
        return True

    async def delete_playlist(self, playlist_id: int, user_id: int) -> bool:
        assert self.conn
        owner = await self._scalar("SELECT user_id FROM playlists WHERE id = ?", playlist_id)
        if owner != str(user_id):
            return False
        await self.conn.execute("DELETE FROM playlist_songs WHERE playlist_id = ?", (playlist_id,))
        await self.conn.execute("DELETE FROM playlists WHERE id = ?", (playlist_id,))
        await self.conn.commit()
        return True

    async def update_playlist(self, playlist_id: int, user_id: int, *, name: str | None = None,
                              description: str | None = None, is_public: bool | None = None) -> bool:
        owner = await self._scalar("SELECT user_id FROM playlists WHERE id = ?", playlist_id)
        if owner != str(user_id):
            return False
        sets, args = [], []
        for col, val in (("name", name), ("description", description), ("is_public", is_public)):
            if val is not None:
                sets.append(f"{col} = ?")
                args.append(val)
        if sets:
            await self._write(
                f"UPDATE playlists SET {', '.join(sets)}, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                *args, playlist_id)
        return True
