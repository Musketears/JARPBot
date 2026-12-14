"""On-disk audio cache. The files are the source of truth: a song is cached iff its file exists.

Each song is one normalized Opus file named after its key (e.g. ``youtube_dQw4w9WgXcQ.opus``).
File mtime is the "last used" time, so eviction is least-recently-used without any database.
"""
from __future__ import annotations

import logging
import os
import re
import shutil

from pathlib import Path
from typing import Callable

log = logging.getLogger(__name__)

_UNSAFE = re.compile(r"[^A-Za-z0-9_-]")


class AudioCache:
    def __init__(self, root: Path, max_bytes: int):
        self.dir = root / "audio"
        self.tmp = root / "tmp"
        self.max_bytes = max_bytes
        # Set by the bot: keys of songs queued or playing, which must never be evicted.
        self.in_use: Callable[[], set[str]] = set
        self.dir.mkdir(parents=True, exist_ok=True)
        # Anything left in tmp is from a download interrupted by a restart.
        shutil.rmtree(self.tmp, ignore_errors=True)
        self.tmp.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def safe(key: str) -> str:
        return _UNSAFE.sub("_", key)

    def path(self, key: str) -> Path:
        return self.dir / f"{self.safe(key)}.opus"

    def get(self, key: str) -> Path | None:
        """Return the cached file and mark it as recently used, or None."""
        p = self.path(key)
        try:
            os.utime(p)
        except FileNotFoundError:
            return None
        return p

    def _files(self) -> list[os.DirEntry]:
        return [e for e in os.scandir(self.dir) if e.is_file() and e.name.endswith(".opus")]

    def stats(self) -> tuple[int, int]:
        files = self._files()
        return len(files), sum(e.stat().st_size for e in files)

    def evict(self, max_bytes: int | None = None) -> tuple[int, int]:
        """Delete least-recently-used files until under the size limit. Returns (count, bytes freed)."""
        limit = self.max_bytes if max_bytes is None else max_bytes
        keep = {self.safe(k) for k in self.in_use()}
        files = sorted(self._files(), key=lambda e: e.stat().st_mtime)
        total = sum(e.stat().st_size for e in files)
        removed = freed = 0
        for entry in files:
            if total <= limit:
                break
            if entry.name[: -len(".opus")] in keep:
                continue
            size = entry.stat().st_size
            try:
                os.unlink(entry.path)
            except FileNotFoundError:
                continue
            total -= size
            freed += size
            removed += 1
        if removed:
            log.info("Cache evicted %d files (%.1f MB)", removed, freed / 1e6)
        return removed, freed

    def clear(self) -> tuple[int, int]:
        """Delete everything that is not queued or playing."""
        return self.evict(max_bytes=0)

