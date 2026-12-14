import asyncio
import os
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path

import pytest

from bot import source as source_mod
from bot.audio import to_normalized_opus
from bot.cache import AudioCache
from bot.config import parse_proxies
from bot.db import Database
from bot.source import Downloader, TrackInfo, youtube_id

HAS_FFMPEG = shutil.which("ffmpeg") is not None


# ---- config ------------------------------------------------------------------------------
def test_parse_proxies():
    assert parse_proxies("") == {}
    assert parse_proxies("http://vpn:8888") == {"default": "http://vpn:8888"}
    assert parse_proxies("US=http://vpn:8888, se=http://vpn-se:8888") == {
        "us": "http://vpn:8888", "se": "http://vpn-se:8888"}


def test_youtube_id():
    for url in ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "https://youtu.be/dQw4w9WgXcQ?t=3",
                "https://www.youtube.com/watch?list=x&v=dQw4w9WgXcQ", "https://youtube.com/shorts/dQw4w9WgXcQ",
                "https://music.youtube.com/watch?v=dQw4w9WgXcQ"):
        assert youtube_id(url) == "dQw4w9WgXcQ", url
    assert youtube_id("https://soundcloud.com/a/b") is None


# ---- cache -------------------------------------------------------------------------------
def test_cache_evicts_least_recently_used_but_not_in_use(tmp_path):
    cache = AudioCache(tmp_path, max_bytes=250)
    for i, key in enumerate(["old", "mid", "new"]):
        p = cache.path(key)
        p.write_bytes(b"x" * 100)
        os.utime(p, (time.time() - 100 + i, time.time() - 100 + i))
    cache.in_use = lambda: {"old"}
    removed, freed = cache.evict()
    assert (removed, freed) == (1, 100)
    assert cache.get("old") and not cache.get("mid") and cache.get("new")


def test_cache_cleans_tmp_on_start(tmp_path):
    (tmp_path / "tmp" / "leftover").mkdir(parents=True)
    AudioCache(tmp_path, 1000)
    assert list((tmp_path / "tmp").iterdir()) == []


# ---- downloader --------------------------------------------------------------------------
@pytest.fixture
def downloader(tmp_path, monkeypatch):
    cache = AudioCache(tmp_path, 10**9)
    dl = Downloader(cache, proxies={"us": "http://vpn:8888"}, region="us",
                    max_concurrent=1, max_duration=600, data_dir=tmp_path)
    calls = []

    async def fake_extract(target, *, download=False, **extra):
        calls.append((target, dl._opts(**extra)["proxy"]))
        await asyncio.sleep(0.05)
        out = Path(extra["outtmpl"].replace("%(id)s", "vid").replace("%(ext)s", "webm"))
        out.write_bytes(b"audio")
        return {"id": "vid", "requested_downloads": [{"filepath": str(out)}]}

    async def fake_convert(src, dst, ffmpeg="ffmpeg"):
        dst.write_bytes(src.read_bytes())
        return True

    monkeypatch.setattr(dl, "_extract", fake_extract)
    monkeypatch.setattr(source_mod, "to_normalized_opus", fake_convert)
    dl.calls = calls
    return dl


def info(key):
    return TrackInfo(key=key, url=f"https://www.youtube.com/watch?v={key}", title=key, duration=100)


async def test_same_song_downloads_once(downloader):
    a, b = await asyncio.gather(downloader.fetch(info("k1")), downloader.fetch(info("k1")))
    assert a == b and a.exists()
    assert len(downloader.calls) == 1
    await downloader.fetch(info("k1"))  # now cached: no new download
    assert len(downloader.calls) == 1


async def test_downloads_use_the_selected_proxy(downloader):
    await downloader.fetch(info("k1"))
    assert downloader.calls[0][1] == "http://vpn:8888"
    downloader.proxies["se"] = "http://vpn-se:8888"
    downloader.set_region("se")
    await downloader.fetch(info("k2"))
    assert downloader.calls[1][1] == "http://vpn-se:8888"


async def test_no_proxy_means_direct(tmp_path):
    dl = Downloader(AudioCache(tmp_path, 1), proxies={}, region=None, max_concurrent=1,
                    max_duration=0, data_dir=tmp_path)
    assert dl._opts()["proxy"] == ""


async def test_cancel_before_start_never_downloads(downloader):
    first = asyncio.create_task(downloader.fetch(info("busy")))  # holds the only slot
    await asyncio.sleep(0.01)
    waiting = asyncio.create_task(downloader.fetch(info("unwanted")))
    await asyncio.sleep(0.01)
    waiting.cancel()
    await first
    await asyncio.sleep(0.1)
    assert [c[0] for c in downloader.calls] == [info("busy").url]
    assert not downloader.cache.path("unwanted").exists()


async def test_too_long_is_refused(downloader):
    long = TrackInfo(key="long", url="u", title="Long", duration=10_000)
    with pytest.raises(source_mod.SourceError):
        await downloader.fetch(long)


# ---- database ----------------------------------------------------------------------------
async def test_new_database(tmp_path):
    db = Database(tmp_path / "bot.db")
    await db.connect()
    await db.record_play(42, "Song", "https://www.youtube.com/watch?v=abcdefghijk")
    await db.record_play(42, "Song", "https://www.youtube.com/watch?v=abcdefghijk")
    assert (await db.user_summary(42))["total_plays"] == 2
    assert (await db.top_songs())[0]["play_count"] == 2
    w = await db.wrapped_stats(42)
    assert w["top_songs"][0]["song_title"] == "Song"
    pid = await db.create_playlist(42, "mix")
    await db.add_playlist_song(pid, info("youtube_abcdefghijk"))
    songs = await db.playlist_songs(pid)
    assert songs[0]["youtube_id"] == "abcdefghijk"
    assert await db.delete_playlist(pid, 7) is False
    assert await db.delete_playlist(pid, 42) is True
    assert await db.playlist_songs(pid) == []
    await db.close()


async def test_opens_musicbot2_database(tmp_path):
    """An old bot_data.db (with games tables and a FK to user_balances) works unchanged."""
    path = tmp_path / "bot_data.db"
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            CREATE TABLE user_balances (user_id TEXT PRIMARY KEY, balance INTEGER DEFAULT 100);
            CREATE TABLE song_plays (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, song_title TEXT,
                song_artist TEXT, song_url TEXT, played_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES user_balances (user_id));
            CREATE TABLE song_stats (song_title TEXT, song_artist TEXT, song_url TEXT, play_count INTEGER DEFAULT 0,
                first_played TIMESTAMP DEFAULT CURRENT_TIMESTAMP, last_played TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (song_title, song_artist));
            CREATE TABLE playlists (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, name TEXT, description TEXT,
                is_public BOOLEAN DEFAULT 0, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, UNIQUE(user_id, name));
            CREATE TABLE playlist_songs (id INTEGER PRIMARY KEY AUTOINCREMENT, playlist_id INTEGER, song_title TEXT,
                song_artist TEXT, song_url TEXT, youtube_id TEXT, position INTEGER,
                added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
            INSERT INTO song_plays (user_id, song_title, song_artist) VALUES ('1', 'Old Song', 'YouTube');
            INSERT INTO playlists (user_id, name) VALUES ('1', 'old list');
        """)
    db = Database(path)
    await db.connect()
    await db.record_play(999, "New Song", "u")  # user with no user_balances row
    assert (await db.totals())["total_plays"] == 2
    assert (await db.user_playlists(1))[0]["name"] == "old list"
    await db.close()


# ---- audio -------------------------------------------------------------------------------
@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
async def test_normalizes_to_opus(tmp_path):
    src = tmp_path / "in.wav"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                    "-af", "volume=-30dB", str(src)], check=True)
    dst = tmp_path / "out.opus"
    assert await to_normalized_opus(src, dst) is True
    out = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(dst), "-af", "ebur128", "-f", "null", "-"],
                         capture_output=True, text=True).stderr
    integrated = float(out.rsplit("I:", 1)[1].split("LUFS")[0])
    assert -18 < integrated < -14  # brought up from about -33 LUFS to the -16 target
    assert not dst.with_suffix(".partial.opus").exists()
