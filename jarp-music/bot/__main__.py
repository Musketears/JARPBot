"""Start the bot: python -m bot"""
from __future__ import annotations

import asyncio
import logging
import time

import discord
from discord.ext import commands

from .cache import AudioCache
from .config import Settings
from .db import Database
from .source import Downloader
from . import ui

log = logging.getLogger("bot")

COGS = ["bot.cogs.music", "bot.cogs.playlists", "bot.cogs.stats", "bot.cogs.admin"]


class MusicBot(commands.Bot):
    def __init__(self, settings: Settings):
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        super().__init__(command_prefix=settings.prefix, intents=intents, help_command=commands.DefaultHelpCommand())
        self.settings = settings
        self.started_at = time.time()
        self.db = Database(settings.db_path)
        self.cache = AudioCache(settings.cache_dir, settings.cache_max_mb * 1024 * 1024)
        self.downloader: Downloader | None = None

    async def setup_hook(self) -> None:
        await self.db.connect()
        self.downloader = Downloader(
            self.cache,
            proxies=self.settings.proxies,
            region=self.settings.default_region,
            max_concurrent=self.settings.max_concurrent_downloads,
            max_duration=self.settings.max_duration,
            data_dir=self.settings.data_dir,
            db=self.db,
        )
        for cog in COGS:
            await self.load_extension(cog)

    async def on_ready(self) -> None:
        log.info("Logged in as %s in %d servers; downloads via %s",
                 self.user, len(self.guilds), self.downloader.region or "direct (no VPN)")
        await self.change_presence(activity=discord.Activity(
            type=discord.ActivityType.listening, name=f"{self.settings.prefix}play"))

    async def on_command_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.CommandNotFound):
            return
        if isinstance(error, commands.CommandInvokeError):
            error = error.original
        if isinstance(error, (commands.UserInputError, commands.CheckFailure)):
            await ctx.send(embed=ui.err(f"{error}\nUsage: `{ctx.prefix}{ctx.command.qualified_name} {ctx.command.signature}`"
                                        if isinstance(error, commands.UserInputError) else str(error)))
            return
        log.error("Error in %s", ctx.command, exc_info=error)
        await ctx.send(embed=ui.err(f"Something went wrong: {str(error)[:300]}"))

    async def close(self) -> None:
        await self.db.close()
        await super().close()


def main() -> None:
    settings = Settings.from_env()
    logging.basicConfig(
        level=settings.log_level,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    logging.getLogger("discord").setLevel(logging.WARNING if settings.log_level != "DEBUG" else logging.DEBUG)
    if not settings.token:
        raise SystemExit("DISCORD_TOKEN is not set")
    bot = MusicBot(settings)
    # bot.run handles SIGINT/SIGTERM (docker stop) and closes cleanly.
    bot.run(settings.token, log_handler=None)


if __name__ == "__main__":
    main()
