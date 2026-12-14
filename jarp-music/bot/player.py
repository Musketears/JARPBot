"""Per-server playback: one ordered queue and one background loop that plays it.

How it works:
- ``queue`` is the single list of upcoming songs. What ``!queue`` shows is exactly what plays.
- One task (``_run``) takes the next entry, waits for its file, plays it, waits for it to end.
  Nothing chains through discord.py's ``after`` callback except setting an event.
- Only the playing song and the next ``prefetch`` songs are ever downloaded. Any change to
  the queue (add, remove, shuffle, clear) re-checks that window and cancels downloads that
  fell out of it before they started.
"""
from __future__ import annotations

import asyncio
import enum
import logging
import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Protocol

from .source import Downloader, TrackInfo

log = logging.getLogger(__name__)

LOAD_TIMEOUT = 300  # seconds to wait for one song to download before giving up on it


class State(enum.Enum):
    QUEUED = "queued"
    LOADING = "loading"
    READY = "ready"
    FAILED = "failed"


@dataclass(eq=False)
class Entry:
    requester_id: int
    requester_name: str
    info: TrackInfo | None = None
    query: str | None = None  # a search not yet run (playlist songs saved without a link)
    state: State = State.QUEUED
    error: str | None = None
    path: Path | None = None
    task: asyncio.Task | None = field(default=None, repr=False)

    @property
    def title(self) -> str:
        return self.info.title if self.info else (self.query or "Unknown")

    @property
    def duration(self) -> int:
        return self.info.duration if self.info else 0


class QueueFull(Exception):
    pass


class Voice(Protocol):
    """The parts of discord.VoiceClient the player uses (so tests can fake it)."""

    source: Any

    def is_connected(self) -> bool: ...
    def is_playing(self) -> bool: ...
    def is_paused(self) -> bool: ...
    def play(self, source: Any, *, after: Callable[[Exception | None], None]) -> None: ...
    def stop(self) -> None: ...
    def pause(self) -> None: ...
    def resume(self) -> None: ...


# notify(event, entry, detail): events are "playing", "failed", "finished", "idle", "disconnected"
Notify = Callable[[str, Entry | None, str | None], Awaitable[None]]


def _default_source(path: Path, volume: float) -> Any:
    import discord

    return discord.PCMVolumeTransformer(discord.FFmpegPCMAudio(str(path)), volume=volume)


class GuildPlayer:
    def __init__(
        self,
        guild_id: int,
        downloader: Downloader,
        *,
        notify: Notify,
        on_play: Callable[[Entry], Awaitable[None]] | None = None,
        on_idle: Callable[[], Awaitable[None]] | None = None,
        prefetch: int = 2,
        max_queue: int = 500,
        idle_timeout: float = 300,
        volume: float = 0.5,
        make_source: Callable[[Path, float], Any] = _default_source,
    ):
        self.guild_id = guild_id
        self.downloader = downloader
        self.notify = notify
        self.on_play = on_play
        self.on_idle = on_idle
        self.prefetch = prefetch
        self.max_queue = max_queue
        self.idle_timeout = idle_timeout
        self.volume = volume
        self.make_source = make_source

        self.voice: Voice | None = None
        self.queue: list[Entry] = []
        self.current: Entry | None = None

        self._runner: asyncio.Task | None = None
        self._wake = asyncio.Event()
        self._done = asyncio.Event()
        self._skip = asyncio.Event()
        self._play_error: Exception | None = None

    # ---- queue changes -----------------------------------------------------------------
    def add(self, entries: list[Entry], *, front: bool = False) -> int:
        """Add entries; returns the 1-based queue position of the first one."""
        if len(self.queue) + len(entries) > self.max_queue:
            raise QueueFull(f"The queue is full (max {self.max_queue}).")
        if front:
            self.queue[0:0] = entries
            pos = 1
        else:
            pos = len(self.queue) + 1
            self.queue.extend(entries)
        self._sync_prefetch()
        self._wake.set()
        self.start()
        return pos

    def remove(self, position: int) -> Entry:
        """Remove by 1-based position."""
        if not 1 <= position <= len(self.queue):
            raise IndexError(position)
        entry = self.queue.pop(position - 1)
        self._drop(entry)
        self._sync_prefetch()
        return entry

    def clear(self) -> int:
        n = len(self.queue)
        for e in self.queue:
            self._drop(e)
        self.queue.clear()
        return n

    def shuffle(self) -> None:
        random.shuffle(self.queue)
        self._sync_prefetch()

    def skip(self) -> bool:
        """Skip the current song (whether it is playing or still downloading)."""
        if self.current is None:
            return False
        self._skip.set()
        if self.voice and (self.voice.is_playing() or self.voice.is_paused()):
            self.voice.stop()
        return True

    def pause(self) -> bool:
        if self.voice and self.voice.is_playing():
            self.voice.pause()
            return True
        return False

    def resume(self) -> bool:
        if self.voice and self.voice.is_paused():
            self.voice.resume()
            return True
        return False

    def set_volume(self, volume: float) -> None:
        self.volume = volume
        source = getattr(self.voice, "source", None)
        if source is not None and hasattr(source, "volume"):
            source.volume = volume

    @property
    def is_paused(self) -> bool:
        return bool(self.voice and self.voice.is_paused())

    def keys_in_use(self) -> set[str]:
        entries = ([self.current] if self.current else []) + self.queue
        return {e.info.key for e in entries if e.info}

    # ---- lifecycle ---------------------------------------------------------------------
    def start(self) -> None:
        if self._runner is None or self._runner.done():
            self._runner = asyncio.create_task(self._run(), name=f"player {self.guild_id}")

    async def stop(self) -> None:
        """Stop playback and forget the queue. Does not disconnect voice."""
        self.clear()
        if self._runner and not self._runner.done() and self._runner is not asyncio.current_task():
            self._runner.cancel()
            try:
                await self._runner
            except (asyncio.CancelledError, Exception):
                pass
        self._runner = None
        if self.current:
            self._drop(self.current)
            self.current = None
        if self.voice and (self.voice.is_playing() or self.voice.is_paused()):
            self.voice.stop()

    # ---- downloads ---------------------------------------------------------------------
    def _sync_prefetch(self) -> None:
        wanted = ([self.current] if self.current else []) + self.queue[: self.prefetch]
        for e in wanted:
            self._ensure(e)
        for e in self.queue[self.prefetch :]:
            if e.task and not e.task.done():
                e.task.cancel()
                e.task = None
                e.state = State.QUEUED

    def _ensure(self, entry: Entry) -> asyncio.Task:
        if entry.task is None or entry.task.cancelled():
            entry.task = asyncio.create_task(self._prepare(entry), name=f"prepare {entry.title}")
            entry.task.add_done_callback(_consume_exception)
        return entry.task

    async def _prepare(self, entry: Entry) -> Path:
        entry.state = State.LOADING
        try:
            if entry.info is None:
                entry.info = await self.downloader.search(entry.query or "")
            entry.path = await self.downloader.fetch(entry.info)
        except asyncio.CancelledError:
            entry.state = State.QUEUED
            raise
        except Exception as e:
            entry.state = State.FAILED
            entry.error = str(e)
            raise
        entry.state = State.READY
        return entry.path

    @staticmethod
    def _drop(entry: Entry) -> None:
        if entry.task and not entry.task.done():
            entry.task.cancel()
        entry.task = None

    # ---- the playback loop -------------------------------------------------------------
    async def _run(self) -> None:
        while True:
            if not self.queue:
                self._wake.clear()
                try:
                    await asyncio.wait_for(self._wake.wait(), self.idle_timeout)
                except asyncio.TimeoutError:
                    await self._safe_notify("idle", None, None)
                    if self.on_idle:
                        await self.on_idle()
                    return
                continue

            if not (self.voice and self.voice.is_connected()):
                await self._safe_notify("disconnected", None, None)
                return

            entry = self.queue.pop(0)
            self.current = entry
            self._skip.clear()
            self._sync_prefetch()

            try:
                path = await self._wait_ready(entry)
                if path is not None:
                    await self._play(entry, path)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # never let one bad song kill the loop
                log.exception("Unexpected error playing %s", entry.title)
                await self._safe_notify("failed", entry, str(e))
            finally:
                self.current = None

            if not self.queue:
                await self._safe_notify("finished", None, None)

    async def _wait_ready(self, entry: Entry) -> Path | None:
        task = self._ensure(entry)
        skip = asyncio.ensure_future(self._skip.wait())
        try:
            done, _ = await asyncio.wait({task, skip}, timeout=LOAD_TIMEOUT,
                                         return_when=asyncio.FIRST_COMPLETED)
        finally:
            skip.cancel()
        if task not in done:
            self._drop(entry)
            if not self._skip.is_set():
                await self._safe_notify("failed", entry, "Timed out downloading.")
            return None
        if task.cancelled():
            return None
        if task.exception() is not None:
            await self._safe_notify("failed", entry, str(task.exception()))
            return None
        return task.result()

    async def _play(self, entry: Entry, path: Path) -> None:
        if self._skip.is_set() or not (self.voice and self.voice.is_connected()):
            return
        loop = asyncio.get_running_loop()
        self._done.clear()
        self._play_error = None

        def after(err: Exception | None) -> None:  # called from discord's audio thread
            self._play_error = err
            loop.call_soon_threadsafe(self._done.set)

        try:
            self.voice.play(self.make_source(path, self.volume), after=after)
        except Exception as e:
            log.exception("Could not start playback")
            await self._safe_notify("failed", entry, str(e))
            return
        await self._safe_notify("playing", entry, None)
        if self.on_play:
            try:
                await self.on_play(entry)
            except Exception:
                log.exception("on_play hook failed")
        await self._done.wait()
        if self._play_error:
            await self._safe_notify("failed", entry, str(self._play_error))

    async def _safe_notify(self, event: str, entry: Entry | None, detail: str | None) -> None:
        try:
            await self.notify(event, entry, detail)
        except Exception:
            log.exception("notify(%s) failed", event)


def _consume_exception(task: asyncio.Task) -> None:
    # Failures are reported when the song comes up; don't also log "exception never retrieved".
    if not task.cancelled():
        task.exception()
