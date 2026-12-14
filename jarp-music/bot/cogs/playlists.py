"""Per-user playlists. Same commands and data as musicBot2."""
from __future__ import annotations

import logging
import sqlite3

import discord
from discord.ext import commands

from .. import ui
from ..player import Entry, QueueFull
from ..source import SourceError, TrackInfo, is_url

log = logging.getLogger(__name__)


class Playlists(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @property
    def db(self):
        return self.bot.db

    async def _owned(self, ctx: commands.Context, playlist_id: int) -> dict:
        pl = await self.db.get_playlist(playlist_id)
        if not pl:
            raise commands.BadArgument("Playlist not found.")
        if pl["user_id"] != str(ctx.author.id):
            raise commands.CheckFailure("That's not your playlist.")
        return pl

    async def _viewable(self, ctx: commands.Context, playlist_id: int) -> dict:
        pl = await self.db.get_playlist(playlist_id)
        if not pl:
            raise commands.BadArgument("Playlist not found.")
        if not pl["is_public"] and pl["user_id"] != str(ctx.author.id):
            raise commands.CheckFailure("This playlist is private.")
        return pl

    @commands.command(help="Create a playlist: playlist_create <name> [description]")
    async def playlist_create(self, ctx: commands.Context, name: str, *, description: str = ""):
        try:
            pid = await self.db.create_playlist(ctx.author.id, name, description)
        except sqlite3.IntegrityError:
            raise commands.BadArgument("You already have a playlist with that name.")
        await ctx.send(embed=ui.ok(f"Created **{name}** (ID **{pid}**).\nAdd songs with "
                                   f"`{ctx.prefix}playlist_add {pid} <song or link>, <song>, ...`"))

    @commands.command(help="Add songs to a playlist (comma-separated searches or links)")
    async def playlist_add(self, ctx: commands.Context, playlist_id: int, *, query: str):
        pl = await self._owned(ctx, playlist_id)
        added: list[str] = []
        failed: list[str] = []
        async with ctx.typing():
            for q in (q.strip() for q in query.split(",")):
                if not q:
                    continue
                try:
                    infos: list[TrackInfo] = (await self.bot.downloader.resolve(q) if is_url(q)
                                              else [await self.bot.downloader.search(q)])
                except SourceError as e:
                    failed.append(f"{q} — {e}")
                    continue
                for info in infos:
                    await self.db.add_playlist_song(playlist_id, info)
                    added.append(info.title)
        embed = ui.ok(f"Added **{len(added)}** song(s) to **{pl['name']}**") if added else \
            ui.err("No songs were added.")
        if added:
            embed.add_field(name="Added", value=ui.clip("\n".join(f"• {t}" for t in added), 1000), inline=False)
        if failed:
            embed.add_field(name="Failed", value=ui.clip("\n".join(f"• {f}" for f in failed), 1000), inline=False)
        await ctx.send(embed=embed)

    @commands.command(help="Remove a song: playlist_remove <playlist_id> <song_id>")
    async def playlist_remove(self, ctx: commands.Context, playlist_id: int, song_id: int):
        pl = await self._owned(ctx, playlist_id)
        if not await self.db.remove_playlist_song(playlist_id, song_id):
            raise commands.BadArgument("That song isn't in the playlist.")
        await ctx.send(embed=ui.ok(f"Removed the song from **{pl['name']}**."))

    @commands.command(aliases=["pp"], help="Queue a playlist (yours or a public one)")
    async def playlist_play(self, ctx: commands.Context, playlist_id: int, shuffle: str | None = None):
        pl = await self._viewable(ctx, playlist_id)
        songs = await self.db.playlist_songs(playlist_id)
        if not songs:
            raise commands.BadArgument("This playlist is empty.")
        entries = []
        for s in songs:
            if s["song_url"]:
                info = await self.bot.downloader.resolve_cached(s["song_url"], s["song_title"])
                entries.append(Entry(ctx.author.id, ctx.author.display_name, info=info))
            else:  # very old rows: searched for only when they come up
                entries.append(Entry(ctx.author.id, ctx.author.display_name,
                                     query=f"{s['song_title']} {s['song_artist'] or ''}".strip()))
        if shuffle and shuffle.lower() in ("shuffle", "s", "random"):
            import random
            random.shuffle(entries)
        music = self.bot.get_cog("Music")
        player = await music._connect(ctx)
        try:
            player.add(entries)
        except QueueFull as e:
            raise commands.CheckFailure(str(e))
        await ctx.send(embed=ui.ok(f"Queued **{len(entries)}** songs from **{pl['name']}**.",
                                   title="📋 Playlist queued"))

    @commands.command(help="List your playlists")
    async def playlist_list(self, ctx: commands.Context):
        pls = await self.db.user_playlists(ctx.author.id)
        if not pls:
            await ctx.send(embed=ui.info("📋 Your Playlists", "You don't have any playlists yet."))
            return
        embed = ui.info("📋 Your Playlists")
        for pl in pls[:25]:
            status = "🌐 Public" if pl["is_public"] else "🔒 Private"
            embed.add_field(name=f"{pl['name']} (ID {pl['id']})",
                            value=f"{pl['song_count']} songs · {status}\n{pl['description'] or ''}", inline=False)
        await ctx.send(embed=embed)

    @commands.command(help="Show a playlist's songs: playlist_show <id> [page]")
    async def playlist_show(self, ctx: commands.Context, playlist_id: int, page: int = 1):
        pl = await self._viewable(ctx, playlist_id)
        songs = await self.db.playlist_songs(playlist_id)
        per = 15
        pages = max(1, -(-len(songs) // per))
        page = min(max(1, page), pages)
        chunk = songs[(page - 1) * per: page * per]
        body = "\n".join(f"`{s['id']}` {ui.clip(s['song_title'], 60)}" for s in chunk) or "This playlist is empty."
        embed = ui.info(f"📋 {pl['name']}", f"{pl['description'] or ''}\n\n{body}")
        embed.add_field(name="Owner", value=f"<@{pl['user_id']}>")
        embed.add_field(name="Status", value="🌐 Public" if pl["is_public"] else "🔒 Private")
        embed.set_footer(text=f"{len(songs)} songs · page {page}/{pages} · the number is the song ID for playlist_remove")
        await ctx.send(embed=embed)

    @commands.command(help="List public playlists")
    async def playlist_public(self, ctx: commands.Context):
        pls = await self.db.public_playlists(limit=10)
        if not pls:
            await ctx.send(embed=ui.info("🌐 Public Playlists", "No public playlists yet."))
            return
        embed = ui.info("🌐 Public Playlists")
        for pl in pls:
            embed.add_field(name=f"{pl['name']} (ID {pl['id']})",
                            value=f"by <@{pl['user_id']}> · {pl['song_count']} songs", inline=False)
        await ctx.send(embed=embed)

    @commands.command(help="Delete one of your playlists")
    async def playlist_delete(self, ctx: commands.Context, playlist_id: int):
        if not await self.db.delete_playlist(playlist_id, ctx.author.id):
            raise commands.CheckFailure("You can only delete your own playlists.")
        await ctx.send(embed=ui.ok("Playlist deleted."))

    @commands.command(help="Rename/redescribe: playlist_edit <id> <name> [description]")
    async def playlist_edit(self, ctx: commands.Context, playlist_id: int, name: str | None = None, *,
                            description: str | None = None):
        if not await self.db.update_playlist(playlist_id, ctx.author.id, name=name, description=description):
            raise commands.CheckFailure("You can only edit your own playlists.")
        await ctx.send(embed=ui.ok("Playlist updated."))

    @commands.command(help="Toggle a playlist between public and private")
    async def playlist_visibility(self, ctx: commands.Context, playlist_id: int):
        pl = await self._owned(ctx, playlist_id)
        public = not pl["is_public"]
        await self.db.update_playlist(playlist_id, ctx.author.id, is_public=public)
        await ctx.send(embed=ui.ok(f"**{pl['name']}** is now **{'public' if public else 'private'}**."))

    @commands.command(help="Playlist commands help")
    async def playlist_help(self, ctx: commands.Context):
        p = ctx.prefix
        embed = ui.info("📋 Playlists", "Create and play your own playlists.")
        embed.add_field(name="Make", inline=False, value=(
            f"`{p}playlist_create <name> [description]`\n"
            f"`{p}playlist_add <id> <song or link>, <song>, ...` (a playlist link adds every song)"))
        embed.add_field(name="Play", inline=False, value=f"`{p}playlist_play <id> [shuffle]`")
        embed.add_field(name="Manage", inline=False, value=(
            f"`{p}playlist_list` · `{p}playlist_show <id> [page]` · `{p}playlist_public`\n"
            f"`{p}playlist_edit <id> <name> [description]` · `{p}playlist_visibility <id>`\n"
            f"`{p}playlist_remove <id> <song_id>` · `{p}playlist_delete <id>`"))
        await ctx.send(embed=embed)


async def setup(bot):
    await bot.add_cog(Playlists(bot))
