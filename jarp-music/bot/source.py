"""Everything that talks to YouTube (via yt-dlp). This is the only network traffic that uses the VPN."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yt_dlp

from .audio import to_normalized_opus
from .cache import AudioCache

log = logging.getLogger(__name__)

_YT_ID = re.compile(
    r"(?:youtube\.com/(?:watch\?(?:.*&)?v=|embed/|shorts/|live/)|youtu\.be/|music\.youtube\.com/watch\?(?:.*&)?v=)"
    r"([A-Za-z0-9_-]{11})"
)
_URL = re.compile(r"^https?://", re.I)


class SourceError(Exception):
    """A user-facing problem: no results, video unavailable, too long..."""


@dataclass
class TrackInfo:
    key: str  # cache key, "<extractor>_<id>"
    url: str
    title: str
    duration: int = 0
    thumbnail: str | None = None


def is_url(text: str) -> bool:
    return bool(_URL.match(text.strip()))


def youtube_id(url: str) -> str | None:
    m = _YT_ID.search(url)
    return m.group(1) if m else None


def _info_from(data: dict[str, Any]) -> TrackInfo:
    extractor = (data.get("extractor_key") or data.get("ie_key") or "youtube").lower()
    vid = data["id"]
    if extractor == "youtube":
        url = f"https://www.youtube.com/watch?v={vid}"
    else:
        url = data.get("webpage_url") or data.get("url") or ""
    thumb = data.get("thumbnail")
    if not thumb and data.get("thumbnails"):
        thumb = data["thumbnails"][-1].get("url")
    return TrackInfo(
        key=f"{extractor}_{vid}",
        url=url,
        title=data.get("title") or url,
        duration=int(data.get("duration") or 0),
        thumbnail=thumb,
    )


class _Job:
    """One in-flight download, shared by every queue entry that wants the same song."""

    def __init__(self) -> None:
        self.task: asyncio.Task | None = None
        self.waiters = 0
        self.started = False


class Downloader:
    def __init__(self, cache: AudioCache, *, proxies: dict[str, str], region: str | None,
                 max_concurrent: int, max_duration: int, data_dir: Path, db=None):
        self.cache = cache
        self.proxies = proxies
        self.region = region
        self.max_duration = max_duration
        self.db = db
        self._yt_cache_dir = str(data_dir / "yt-dlp")
        self._sem = asyncio.Semaphore(max_concurrent)
        self._jobs: dict[str, _Job] = {}

    # ---- region / proxy ----------------------------------------------------------------
    @property
    def proxy(self) -> str | None:
        return self.proxies.get(self.region) if self.region else None

    def set_region(self, name: str) -> None:
        name = name.lower()
        if name not in self.proxies:
            raise SourceError(f"Unknown region `{name}`. Available: {', '.join(self.proxies) or 'none'}")
        self.region = name
        log.info("Download region switched to %s (%s)", name, self.proxies[name])

    def _opts(self, **extra: Any) -> dict[str, Any]:
        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "noprogress": True,
            "socket_timeout": 30,
            "retries": 3,
            "cachedir": self._yt_cache_dir,
            # Plain HTTP formats only, so every byte goes through the proxy via yt-dlp itself.
            "format": "bestaudio[protocol^=http]/bestaudio/best[protocol^=http]/best",
            # "" disables any proxy from the environment; downloads go direct when no VPN is set.
            "proxy": self.proxy or "",
        }
        opts.update(extra)
        return opts

    async def _extract(self, target: str, *, download: bool = False, **extra: Any) -> dict[str, Any]:
        def run() -> dict[str, Any]:
            with yt_dlp.YoutubeDL(self._opts(**extra)) as ydl:
                return ydl.extract_info(target, download=download)

        try:
            data = await asyncio.to_thread(run)
        except yt_dlp.utils.DownloadError as e:
            msg = str(e).removeprefix("ERROR: ")
            raise SourceError(msg[:300]) from e
        if not data:
            raise SourceError("Nothing found.")
        return data

    # ---- metadata ----------------------------------------------------------------------
    async def search(self, query: str) -> TrackInfo:
        data = await self._extract(f"ytsearch1:{query}", extract_flat=True)
        entries = [e for e in (data.get("entries") or []) if e]
        if not entries:
            raise SourceError(f"No results for **{query}**.")
        info = _info_from(entries[0])
        self._check_duration(info)
        await self._remember(info)
        return info

    async def resolve(self, url: str) -> list[TrackInfo]:
        """A link to a video gives one track; a link to a playlist gives all of its tracks."""
        vid = youtube_id(url)
        if vid and "list=" not in url and self.db is not None:
            known = await self.db.get_track(f"youtube_{vid}")
            if known:
                return [known]
        data = await self._extract(url, extract_flat="in_playlist")
        if data.get("_type") == "playlist" or "entries" in data:
            infos = [_info_from(e) for e in (data.get("entries") or []) if e and e.get("id")]
            if not infos:
                raise SourceError("That playlist is empty or private.")
            return infos
        info = _info_from(data)
        self._check_duration(info)
        await self._remember(info)
        return [info]

    async def resolve_cached(self, url: str, title: str) -> TrackInfo:
        """Build a TrackInfo for a saved link without any network request (for playlists)."""
        vid = youtube_id(url)
        key = f"youtube_{vid}" if vid else "url_" + hashlib.sha1(url.encode()).hexdigest()[:16]
        if self.db is not None:
            known = await self.db.get_track(key)
            if known:
                return known
        return TrackInfo(key=key, url=f"https://www.youtube.com/watch?v={vid}" if vid else url, title=title)

    def _check_duration(self, info: TrackInfo) -> None:
        if self.max_duration and info.duration > self.max_duration:
            raise SourceError(f"**{info.title}** is too long ({info.duration // 60} min).")

    async def _remember(self, info: TrackInfo) -> None:
        if self.db is not None:
            try:
                await self.db.upsert_track(info)
            except Exception:
                log.exception("Could not save track metadata")

    # ---- audio -------------------------------------------------------------------------
    async def fetch(self, info: TrackInfo) -> Path:
        """Return the cached, normalized file for a track, downloading it if needed.

        Concurrent calls for the same track share one download. If every caller gives up
        (cancels) before the download has started, the download never happens.
        """
        cached = self.cache.get(info.key)
        if cached:
            return cached
        job = self._jobs.get(info.key)
        if job is None:
            job = self._jobs[info.key] = _Job()
            job.task = asyncio.create_task(self._download(info, job), name=f"download {info.key}")
            job.task.add_done_callback(lambda _t, k=info.key: self._jobs.pop(k, None))
        job.waiters += 1
        try:
            return await asyncio.shield(job.task)
        finally:
            job.waiters -= 1
            if job.waiters == 0 and not job.started and not job.task.done():
                job.task.cancel()

    async def _download(self, info: TrackInfo, job: _Job) -> Path:
        async with self._sem:
            job.started = True
            dst = self.cache.path(info.key)
            if dst.exists():
                return dst
            self._check_duration(info)
            workdir = Path(tempfile.mkdtemp(dir=self.cache.tmp))
            try:
                log.info("Downloading %s (%s) via %s", info.title, info.key, self.region or "direct")
                data = await self._extract(
                    info.url, download=True,
                    outtmpl=str(workdir / "%(id)s.%(ext)s"),
                )
                if data.get("duration"):
                    info.duration = int(data["duration"])
                src = self._downloaded_file(data, workdir)
                normalized = await to_normalized_opus(src, dst)
                log.info("Cached %s (%s)", info.key, "normalized" if normalized else "not normalized")
            finally:
                shutil.rmtree(workdir, ignore_errors=True)
        self.cache.evict()
        return dst

    @staticmethod
    def _downloaded_file(data: dict[str, Any], workdir: Path) -> Path:
        for d in data.get("requested_downloads") or []:
            fp = d.get("filepath")
            if fp and Path(fp).exists():
                return Path(fp)
        files = [p for p in workdir.iterdir() if p.is_file()]
        if len(files) == 1:
            return files[0]
        raise SourceError("Download finished but no audio file was produced.")
