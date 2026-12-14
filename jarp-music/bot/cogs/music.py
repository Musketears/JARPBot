"""Playback commands. All queue logic lives in bot.player; this file only talks to Discord."""
from __future__ import annotations

import logging

import discord
from discord.ext import commands, tasks

from .. import ui
from ..player import Entry, GuildPlayer, QueueFull, State
from ..source import SourceError, is_url

log = logging.getLogger(__name__)

STATE_ICON = {State.READY: "✅", State.LOADING: "⏬", State.QUEUED: "", State.FAILED: "⚠️"}
PAGE = 10


class Music(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.players: dict[int, GuildPlayer] = {}
        self.channels: dict[int, discord.abc.Messageable] = {}  # where to post "Now playing"
        bot.cache.in_use = self.keys_in_use
        # deploy/update.sh holds back restarts while this file is fresh (see _heartbeat).
        self.busy_file = bot.settings.data_dir / "playing"
        self.busy_file.unlink(missing_ok=True)
        self._heartbeat.start()

    def keys_in_use(self) -> set[str]:
        keys: set[str] = set()
        for p in self.players.values():
            keys |= p.keys_in_use()
        return keys

    # ---- player lifecycle --------------------------------------------------------------
    def player(self, guild: discord.Guild) -> GuildPlayer:
        p = self.players.get(guild.id)
        if p is None:
            s = self.bot.settings
            p = GuildPlayer(
                guild.id, self.bot.downloader,
                notify=lambda ev, e, d, gid=guild.id: self._notify(gid, ev, e, d),
                on_play=self._record_play,
                on_idle=lambda g=guild: self._leave(g),
                prefetch=s.prefetch, max_queue=s.max_queue, idle_timeout=s.idle_timeout,
            )
            self.players[guild.id] = p
        p.voice = guild.voice_client
        return p

    async def _leave(self, guild: discord.Guild) -> None:
        p = self.players.pop(guild.id, None)
        if p:
            await p.stop()
        if guild.voice_client:
            await guild.voice_client.disconnect(force=True)

    async def _record_play(self, entry: Entry) -> None:
        if entry.info:
            await self.bot.db.record_play(entry.requester_id, entry.info.title, entry.info.url)

    async def _notify(self, guild_id: int, event: str, entry: Entry | None, detail: str | None) -> None:
        channel = self.channels.get(guild_id)
        if channel is None:
            return
        if event == "playing" and entry:
            embed = discord.Embed(title="🎵 Now Playing", description=f"**{entry.title}**", color=ui.GREEN,
                                  url=entry.info.url if entry.info else None)
            embed.add_field(name="Duration", value=ui.duration(entry.duration))
            embed.add_field(name="Requested by", value=entry.requester_name)
            p = self.players.get(guild_id)
            if p and p.queue:
                embed.add_field(name="Up next", value=ui.clip(p.queue[0].title, 50))
            if entry.info and entry.info.thumbnail:
                embed.set_thumbnail(url=entry.info.thumbnail)
            await channel.send(embed=embed)
        elif event == "failed" and entry:
            await channel.send(embed=ui.err(f"Skipping **{ui.clip(entry.title)}**: {detail}"))
        elif event == "finished":
            await channel.send(embed=ui.info("Queue finished", f"Add more with `{self.bot.settings.prefix}play`."))
        elif event == "idle":
            await channel.send(embed=ui.info("👋 Leaving", "Nothing played for a while."))

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before, after) -> None:
        # The bot was disconnected (kicked, moved out, or channel deleted): drop the player.
        if member.id == self.bot.user.id and before.channel and after.channel is None:
            p = self.players.pop(member.guild.id, None)
            if p:
                await p.stop()

    @tasks.loop(seconds=30)
    async def _heartbeat(self) -> None:
        """Touch data/playing while any server has a song on; remove it when all are quiet."""
        try:
            if any(p.current for p in self.players.values()):
                self.busy_file.touch()
            else:
                self.busy_file.unlink(missing_ok=True)
        except OSError:
            log.exception("Could not update %s", self.busy_file)

    async def cog_unload(self) -> None:
        self._heartbeat.cancel()
        self.busy_file.unlink(missing_ok=True)
        for p in self.players.values():
            await p.stop()

    async def cog_check(self, ctx: commands.Context) -> bool:
        if ctx.guild is None:
            raise commands.NoPrivateMessage("Music commands only work in a server.")
        return True

    async def _connect(self, ctx: commands.Context) -> GuildPlayer:
        if not ctx.author.voice or not ctx.author.voice.channel:
            raise commands.CheckFailure("Join a voice channel first.")
        target = ctx.author.voice.channel
        vc = ctx.guild.voice_client
        if vc is None or not vc.is_connected():
            try:
                await target.connect(timeout=20, self_deaf=True)
            except TimeoutError:
                raise commands.CheckFailure("Timed out connecting to voice. Try again.")
        elif vc.channel != target and not vc.is_playing():
            await vc.move_to(target)
        self.channels[ctx.guild.id] = ctx.channel
        return self.player(ctx.guild)

    def _existing(self, ctx: commands.Context) -> GuildPlayer:
        p = self.players.get(ctx.guild.id)
        if p is None:
            raise commands.CheckFailure("Nothing is playing.")
        p.voice = ctx.guild.voice_client
        return p

    # ---- commands ----------------------------------------------------------------------
    @commands.command(help="Join your voice channel")
    async def join(self, ctx: commands.Context):
        await self._connect(ctx)
        await ctx.send(embed=ui.ok(f"Joined **{ctx.author.voice.channel.name}**"))

    @commands.command(aliases=["disconnect", "dc"], help="Leave voice and clear the queue")
    async def leave(self, ctx: commands.Context):
        if not ctx.guild.voice_client:
            raise commands.CheckFailure("I'm not in a voice channel.")
        await self._leave(ctx.guild)
        await ctx.send(embed=ui.ok("Left the voice channel."))

    @commands.command(aliases=["p"], help="Play a song: a search, a link, or a playlist link")
    async def play(self, ctx: commands.Context, *, query: str):
        await self._enqueue(ctx, query, front=False)

    @commands.command(aliases=["playnext", "pn"], help="Put a song at the front of the queue")
    async def play_first(self, ctx: commands.Context, *, query: str):
        await self._enqueue(ctx, query, front=True)

    async def _enqueue(self, ctx: commands.Context, query: str, *, front: bool) -> None:
        player = await self._connect(ctx)
        async with ctx.typing():
            try:
                if is_url(query):
                    infos = await self.bot.downloader.resolve(query.strip("<> "))
                else:
                    infos = [await self.bot.downloader.search(query)]
            except SourceError as e:
                await ctx.send(embed=ui.err(str(e)))
                return
        entries = [Entry(ctx.author.id, ctx.author.display_name, info=i) for i in infos]
        was_idle = player.current is None and not player.queue
        try:
            pos = player.add(entries, front=front)
        except QueueFull as e:
            await ctx.send(embed=ui.err(str(e)))
            return
        if len(entries) > 1:
            await ctx.send(embed=ui.ok(f"Queued **{len(entries)}** songs.", title="📋 Playlist added"))
        elif not was_idle:
            await ctx.send(embed=ui.ok(f"**{entries[0].title}** — position {pos}", title="➕ Queued"))

    @commands.command(aliases=["s", "next"], help="Skip the current song")
    async def skip(self, ctx: commands.Context):
        p = self._existing(ctx)
        title = p.current.title if p.current else None
        if not p.skip():
            raise commands.CheckFailure("Nothing is playing.")
        await ctx.send(embed=ui.ok(f"Skipped **{ui.clip(title)}**", title="⏭️ Skipped"))

    @commands.command(help="Pause playback")
    async def pause(self, ctx: commands.Context):
        if not self._existing(ctx).pause():
            raise commands.CheckFailure("Nothing is playing.")
        await ctx.send(embed=ui.ok("Paused.", title="⏸️ Paused"))

    @commands.command(help="Resume playback")
    async def resume(self, ctx: commands.Context):
        if not self._existing(ctx).resume():
            raise commands.CheckFailure("Nothing is paused.")
        await ctx.send(embed=ui.ok("Resumed.", title="▶️ Resumed"))

    @commands.command(aliases=["np", "now"], help="Show the current song")
    async def nowplaying(self, ctx: commands.Context):
        p = self._existing(ctx)
        if not p.current:
            raise commands.CheckFailure("Nothing is playing.")
        e = p.current
        status = "⏸️ Paused" if p.is_paused else ("▶️ Playing" if e.state == State.READY else "⏬ Downloading")
        await ctx.send(embed=ui.info("🎵 Now Playing",
                                     f"**{e.title}**\n{status} · {ui.duration(e.duration)} · {e.requester_name}"))

    @commands.command(aliases=["q"], help="Show the queue (optionally a page number)")
    async def queue(self, ctx: commands.Context, page: int = 1):
        p = self.players.get(ctx.guild.id)
        if p is None or (not p.current and not p.queue):
            await ctx.send(embed=ui.info("📋 Queue", "The queue is empty."))
            return
        pages = max(1, -(-len(p.queue) // PAGE))
        page = min(max(1, page), pages)
        lines = []
        if p.current:
            lines.append(f"**Now:** {ui.clip(p.current.title)} `{ui.duration(p.current.duration)}`\n")
        start = (page - 1) * PAGE
        for i, e in enumerate(p.queue[start:start + PAGE], start=start + 1):
            icon = STATE_ICON[e.state]
            lines.append(f"`{i}.` {ui.clip(e.title, 55)} `{ui.duration(e.duration)}` {icon}")
        total = sum(e.duration for e in p.queue)
        embed = ui.info("📋 Queue", "\n".join(lines))
        embed.set_footer(text=f"{len(p.queue)} upcoming · {ui.duration(total)} · page {page}/{pages}"
                              f" · volume {int(p.volume * 100)}%")
        await ctx.send(embed=embed)

    @commands.command(aliases=["rm"], help="Remove a song by its queue number")
    async def remove(self, ctx: commands.Context, position: int):
        p = self._existing(ctx)
        try:
            e = p.remove(position)
        except IndexError:
            raise commands.BadArgument(f"There is no song #{position} in the queue.")
        await ctx.send(embed=ui.ok(f"Removed **{ui.clip(e.title)}**"))

    @commands.command(help="Shuffle the queue")
    async def shuffle(self, ctx: commands.Context):
        p = self._existing(ctx)
        p.shuffle()
        await ctx.send(embed=ui.ok(f"Shuffled {len(p.queue)} songs.", title="🔀 Shuffled"))

    @commands.command(help="Clear the queue (keeps the current song playing)")
    async def clear(self, ctx: commands.Context):
        n = self._existing(ctx).clear()
        await ctx.send(embed=ui.ok(f"Cleared {n} songs from the queue.", title="🗑️ Cleared"))

    @commands.command(aliases=["vol"], help="Set volume 0-100, or show it")
    async def volume(self, ctx: commands.Context, volume: int | None = None):
        p = self.player(ctx.guild)
        if volume is None:
            await ctx.send(embed=ui.info("🔊 Volume", f"{int(p.volume * 100)}%"))
            return
        if not 0 <= volume <= 100:
            raise commands.BadArgument("Volume must be between 0 and 100.")
        p.set_volume(volume / 100)
        await ctx.send(embed=ui.ok(f"Volume set to {volume}%", title="🔊 Volume"))


async def setup(bot):
    await bot.add_cog(Music(bot))
