"""All settings come from environment variables (or a .env file next to compose.yaml)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    return int(raw) if raw else default


def parse_proxies(raw: str) -> dict[str, str]:
    """Parse VPN_PROXIES like "us=http://vpn:8888,se=http://vpn-se:8888".

    A bare URL with no name is called "default". Empty means no VPN: downloads go direct.
    """
    proxies: dict[str, str] = {}
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if "=" in part and not part.split("=", 1)[0].startswith("http"):
            name, url = part.split("=", 1)
            proxies[name.strip().lower()] = url.strip()
        else:
            proxies["default"] = part
    return proxies


@dataclass
class Settings:
    token: str
    prefix: str = "!"
    data_dir: Path = Path("data")
    # Proxies yt-dlp may download through, by region name. Empty = no VPN.
    proxies: dict[str, str] = field(default_factory=dict)
    default_region: str | None = None
    cache_max_mb: int = 2048
    # How many upcoming songs to have downloaded ahead of the one playing.
    prefetch: int = 2
    max_concurrent_downloads: int = 2
    max_queue: int = 500
    max_duration: int = 3 * 60 * 60  # refuse songs longer than this (seconds)
    idle_timeout: int = 300  # leave voice after this long with nothing to play
    admin_ids: set[int] = field(default_factory=set)
    timezone: str = "America/New_York"
    log_level: str = "INFO"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "bot_data.db"

    @property
    def cache_dir(self) -> Path:
        return self.data_dir / "cache"

    @classmethod
    def from_env(cls) -> "Settings":
        proxies = parse_proxies(os.getenv("VPN_PROXIES", ""))
        region = os.getenv("VPN_DEFAULT_REGION", "").strip().lower() or None
        if region and region not in proxies:
            raise SystemExit(f"VPN_DEFAULT_REGION={region!r} is not one of VPN_PROXIES {list(proxies)}")
        if proxies and region is None:
            region = next(iter(proxies))
        return cls(
            token=os.getenv("DISCORD_TOKEN", ""),
            prefix=os.getenv("COMMAND_PREFIX", "!"),
            data_dir=Path(os.getenv("DATA_DIR", "data")),
            proxies=proxies,
            default_region=region,
            cache_max_mb=_int("CACHE_MAX_MB", 2048),
            prefetch=_int("PREFETCH", 2),
            max_concurrent_downloads=_int("MAX_CONCURRENT_DOWNLOADS", 2),
            max_queue=_int("MAX_QUEUE", 500),
            max_duration=_int("MAX_DURATION", 3 * 60 * 60),
            idle_timeout=_int("IDLE_TIMEOUT", 300),
            admin_ids={int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x},
            timezone=os.getenv("TIMEZONE", "America/New_York"),
            log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
        )
