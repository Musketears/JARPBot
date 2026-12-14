"""Listening stats and Wrapped images, from the song_plays / song_stats tables."""
from __future__ import annotations

import logging

import discord
from discord.ext import commands

from .. import ui
from ..wrapped import convert_utc_hour_to_timezone, generate_wrapped_image_async

log = logging.getLogger(__name__)


class Stats(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def _user_stats(self, ctx: commands.Context, member: discord.abc.User, mine: bool) -> None:
        db = self.bot.db
        summary = await db.user_summary(member.id)
        favorites = await db.user_favorites(member.id, limit=5)
        recent = await db.user_history(member.id, limit=5)
        embed = discord.Embed(title="🎵 Your Music Stats" if mine else f"🎵 {member.display_name}'s Music Stats",
                              color=ui.GREEN)
        embed.add_field(name="📊 Total Plays", value=f"{summary['total_plays']} songs")
        embed.add_field(name="🎼 Unique Songs", value=f"{summary['unique_songs']} tracks")
        embed.add_field(name="📅 Today", value=f"{summary['today_plays']} songs")
        if favorites:
            embed.add_field(name="❤️ Favorites", inline=False, value="\n".join(
                f"**{i}.** {ui.clip(s['song_title'])} ({s['play_count']} plays)" for i, s in enumerate(favorites, 1)))
        if recent:
            embed.add_field(name="🕒 Recent", inline=False, value="\n".join(
                f"**{i}.** {ui.clip(s['song_title'])}" for i, s in enumerate(recent, 1)))
        await ctx.send(embed=embed)

    @commands.command(help="Your listening stats")
    async def mystats(self, ctx: commands.Context):
        await self._user_stats(ctx, ctx.author, mine=True)

    @commands.command(help="Someone else's listening stats")
    async def userstats(self, ctx: commands.Context, member: discord.Member):
        await self._user_stats(ctx, member, mine=False)

    @commands.command(help="Someone's most played songs")
    async def usertopsongs(self, ctx: commands.Context, member: discord.Member, limit: int = 10):
        favorites = await self.bot.db.user_favorites(member.id, limit=min(limit, 20))
        if not favorites:
            await ctx.send(embed=ui.info("No songs", f"{member.display_name} hasn't played anything yet."))
            return
        body = "\n".join(f"**#{i}** {ui.clip(s['song_title'])} — {s['play_count']} plays"
                         for i, s in enumerate(favorites, 1))
        await ctx.send(embed=discord.Embed(title=f"🎵 {member.display_name}'s Top Songs", description=body,
                                           color=ui.GREEN))

    @commands.command(help="Most played songs overall")
    async def topcharts(self, ctx: commands.Context, limit: int = 10):
        songs = await self.bot.db.top_songs(limit=min(limit, 20))
        if not songs:
            await ctx.send(embed=ui.info("🏆 Top Charts", "Nothing has been played yet."))
            return
        body = "\n".join(f"**#{i}** {ui.clip(s['song_title'])} — {s['play_count']} plays"
                         for i, s in enumerate(songs, 1))
        await ctx.send(embed=discord.Embed(title="🏆 Top Charts", description=body, color=ui.GREEN))

    @commands.command(help="Songs played in the last N hours (default 24)")
    async def recentplays(self, ctx: commands.Context, hours: int = 24):
        hours = min(max(hours, 1), 168)
        plays = await self.bot.db.recent_plays(hours=hours, limit=15)
        if not plays:
            await ctx.send(embed=ui.info("🕒 Recent Plays", f"Nothing played in the last {hours} hours."))
            return
        body = "\n".join(f"**{i}.** {ui.clip(p['song_title'])} — <@{p['user_id']}>" for i, p in enumerate(plays, 1))
        await ctx.send(embed=discord.Embed(title=f"🕒 Last {hours} hours", description=body, color=ui.GREEN))

    @commands.command(help="Overall bot stats")
    async def songstats(self, ctx: commands.Context):
        t = await self.bot.db.totals()
        embed = discord.Embed(title="📊 Music Statistics", color=ui.GREEN)
        embed.add_field(name="🎵 Total Plays", value=str(t["total_plays"]))
        embed.add_field(name="🎼 Unique Songs", value=str(t["unique_songs"]))
        if t["unique_songs"]:
            embed.add_field(name="📈 Plays per Song", value=f"{t['total_plays'] / t['unique_songs']:.1f}")
        await ctx.send(embed=embed)

    @commands.command(help="Wrapped-style image of someone's listening")
    async def wrapped(self, ctx: commands.Context, member: discord.Member | None = None):
        member = member or ctx.author
        tz = self.bot.settings.timezone
        msg = await ctx.send(embed=ui.info("🎵 Generating Wrapped…", f"Crunching **{member.display_name}**'s numbers"))
        stats = await self.bot.db.wrapped_stats(member.id)
        if not stats["total_plays"]:
            await msg.edit(embed=ui.info("No music data", f"**{member.display_name}** hasn't played anything yet."))
            return
        image = await generate_wrapped_image_async(
            user_name=member.display_name, user_id=str(member.id),
            avatar_url=str(member.display_avatar.url), stats=stats, timezone=tz)
        fname = f"wrapped_{member.id}.png"
        embed = discord.Embed(title=f"🎵 {member.display_name}'s Music Wrapped", color=ui.GREEN,
                              description=f"**{stats['total_plays']:,}** plays • **{stats['unique_songs']:,}** unique")
        if stats["top_songs"]:
            top = stats["top_songs"][0]
            embed.add_field(name="🏆 #1 Song", value=f"**{ui.clip(top['song_title'], 40)}**\n{top['play_count']} plays")
        if stats["favorite_hour"] is not None:
            h = convert_utc_hour_to_timezone(stats["favorite_hour"], tz)
            embed.add_field(name="⏰ Peak Hour", value=f"**{(h % 12) or 12}:00 {'AM' if h < 12 else 'PM'}**")
        if stats["days_with_music"]:
            embed.add_field(name="📅 Active Days", value=f"**{stats['days_with_music']}** days")
        embed.set_image(url=f"attachment://{fname}")
        await msg.delete()
        await ctx.send(embed=embed, file=discord.File(image, filename=fname))

    @commands.command(help="Your own Wrapped image")
    async def mywrapped(self, ctx: commands.Context):
        await self.wrapped(ctx, ctx.author)


async def setup(bot):
    await bot.add_cog(Stats(bot))
