"""Small embed helpers shared by the cogs."""
from __future__ import annotations

import discord

GREEN = 0x1DB954
RED = 0xE74C3C
BLUE = 0x3498DB


def ok(text: str, title: str = "✅ Done") -> discord.Embed:
    return discord.Embed(title=title, description=text, color=GREEN)


def err(text: str, title: str = "❌ Error") -> discord.Embed:
    return discord.Embed(title=title, description=text, color=RED)


def info(title: str, text: str = "") -> discord.Embed:
    return discord.Embed(title=title, description=text, color=BLUE)


def duration(seconds: int | None) -> str:
    if not seconds:
        return "?:??"
    h, rem = divmod(int(seconds), 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def clip(text: str, n: int = 60) -> str:
    return text if len(text) <= n else text[: n - 1] + "…"
