"""Status, VPN region and cache commands."""
from __future__ import annotations

import logging
import time

import aiohttp
import discord
from discord.ext import commands

from .. import ui
from ..source import SourceError

log = logging.getLogger(__name__)

IP_CHECK_URL = "https://am.i.mullvad.net/json"


def is_admin():
    async def predicate(ctx: commands.Context) -> bool:
        if ctx.author.id in ctx.bot.settings.admin_ids:
            return True
        perms = getattr(ctx.author, "guild_permissions", None)
        if perms and perms.administrator:
            return True
        raise commands.CheckFailure("Only bot admins can do that.")
    return commands.check(predicate)


class Admin(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.command(help="Check the bot is alive")
    async def ping(self, ctx: commands.Context):
        await ctx.send(embed=ui.ok(f"Pong! {round(self.bot.latency * 1000)} ms", title="🏓 Pong"))

    @commands.command(aliases=["health"], help="Bot status: uptime, region, cache, players")
    async def status(self, ctx: commands.Context):
        up = int(time.time() - self.bot.started_at)
        count, size = self.bot.cache.stats()
        music = self.bot.get_cog("Music")
        active = sum(1 for p in music.players.values() if p.current) if music else 0
        dl = self.bot.downloader
        embed = ui.info("📊 Status")
        embed.add_field(name="Uptime", value=ui.duration(up))
        embed.add_field(name="Latency", value=f"{round(self.bot.latency * 1000)} ms")
        embed.add_field(name="Playing in", value=f"{active} server(s)")
        embed.add_field(name="Downloads via", value=f"VPN `{dl.region}`" if dl.region else "direct (no VPN)")
        embed.add_field(name="Cache", value=f"{count} songs · {size / 1e6:.0f} / {self.bot.cache.max_bytes / 1e6:.0f} MB")
        import yt_dlp
        embed.add_field(name="yt-dlp", value=yt_dlp.version.__version__)
        await ctx.send(embed=embed)

    @commands.command(help="Show or switch the VPN region used for downloads")
    async def region(self, ctx: commands.Context, name: str | None = None):
        dl = self.bot.downloader
        if not dl.proxies:
            await ctx.send(embed=ui.info("🌍 Region", "No VPN configured; downloads go direct."))
            return
        if name is None:
            lines = [f"{'▶️' if r == dl.region else '▫️'} `{r}`" for r in dl.proxies]
            await ctx.send(embed=ui.info("🌍 Download region", "\n".join(lines) +
                                         f"\n\nSwitch with `{ctx.prefix}region <name>`."))
            return
        await is_admin().predicate(ctx)
        try:
            dl.set_region(name)
        except SourceError as e:
            raise commands.BadArgument(str(e))
        await ctx.send(embed=ui.ok(f"Downloads now go through `{dl.region}`.", title="🌍 Region switched"))

    @commands.command(aliases=["vpn"], help="Show the public IP downloads come from")
    async def ip(self, ctx: commands.Context):
        dl = self.bot.downloader
        async with ctx.typing():
            try:
                timeout = aiohttp.ClientTimeout(total=15)
                async with aiohttp.ClientSession(timeout=timeout) as s:
                    async with s.get(IP_CHECK_URL, proxy=dl.proxy) as r:
                        data = await r.json(content_type=None)
            except Exception as e:
                await ctx.send(embed=ui.err(f"Could not reach the internet via `{dl.region or 'direct'}`: {e}"))
                return
        vpn = "✅ Mullvad" if data.get("mullvad_exit_ip") else "❌ not a Mullvad IP"
        await ctx.send(embed=ui.info("🌐 Download IP", (
            f"Route: `{dl.region or 'direct'}`\nIP: `{data.get('ip')}`\n"
            f"Location: {data.get('city') or '?'}, {data.get('country') or '?'}\nVPN: {vpn}")))

    @commands.command(help="Cache usage")
    async def cache(self, ctx: commands.Context):
        count, size = self.bot.cache.stats()
        await ctx.send(embed=ui.info("💾 Cache", f"**{count}** songs · **{size / 1e6:.0f} MB** of "
                                                f"{self.bot.cache.max_bytes / 1e6:.0f} MB\n"
                                                "Least recently played songs are removed automatically."))

    @commands.command(help="Remove cached songs over the size limit now")
    async def cache_cleanup(self, ctx: commands.Context):
        n, freed = self.bot.cache.evict()
        await ctx.send(embed=ui.ok(f"Removed {n} songs, freed {freed / 1e6:.0f} MB."))

    @commands.command(help="Delete every cached song not in a queue (admin)")
    @is_admin()
    async def cache_clear(self, ctx: commands.Context):
        view = ConfirmView(ctx.author.id)
        msg = await ctx.send(embed=ui.err("Delete all cached songs? They'll be downloaded again when played.",
                                          title="⚠️ Clear cache"), view=view)
        await view.wait()
        if view.confirmed:
            n, freed = self.bot.cache.clear()
            await msg.edit(embed=ui.ok(f"Removed {n} songs, freed {freed / 1e6:.0f} MB."), view=None)
        else:
            await msg.edit(embed=ui.info("Cancelled"), view=None)


class ConfirmView(discord.ui.View):
    def __init__(self, user_id: int):
        super().__init__(timeout=30)
        self.user_id = user_id
        self.confirmed = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.user_id

    @discord.ui.button(label="Clear cache", style=discord.ButtonStyle.danger)
    async def yes(self, interaction: discord.Interaction, _button):
        self.confirmed = True
        await interaction.response.defer()
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def no(self, interaction: discord.Interaction, _button):
        await interaction.response.defer()
        self.stop()


async def setup(bot):
    await bot.add_cog(Admin(bot))
