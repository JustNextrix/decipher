"""Welcome module: greets new members, points them to the rules and gives them the autorole."""
import discord
from discord.ext import commands

from modules._db import db, get_setting
from modules._util import COLOR


DEFAULT_AUTOROLES = [1494306065343320165]


def welcome_channel(guild: discord.Guild):
    ch = guild.get_channel(get_setting(guild.id, "welcome_channel_id") or 0)
    return ch if isinstance(ch, discord.TextChannel) else guild.system_channel


def rules_channel(guild: discord.Guild):
    ch = guild.get_channel(get_setting(guild.id, "rules_channel_id") or 0)
    return ch if isinstance(ch, discord.TextChannel) else guild.rules_channel


def welcome_message(member: discord.Member):
    guild = member.guild
    rules = rules_channel(guild)
    text = f"{member.mention} just walked into **{guild.name}**."
    if rules:
        text += f"\nRead {rules.mention} first, it keeps things clean in here."
    e = discord.Embed(title=f"welcome, {member.display_name}", description=text, color=COLOR)
    e.set_thumbnail(url=member.display_avatar.url)
    e.set_footer(text=f"member #{guild.member_count}")
    return member.mention, e


class Welcome(commands.Cog, name="Welcome"):
    """Greets new members, gives them their role and sends them to the rules."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        if member.bot:
            return
        await self.give_autoroles(member)
        if not get_setting(member.guild.id, "welcome_enabled", True):
            return
        channel = welcome_channel(member.guild)
        if channel is None or not channel.permissions_for(member.guild.me).send_messages:
            return
        content, e = welcome_message(member)
        try:
            await channel.send(content=content, embed=e,
                               allowed_mentions=discord.AllowedMentions(users=[member], everyone=False, roles=False))
        except discord.HTTPException:
            pass

    async def give_autoroles(self, member: discord.Member):
        guild = member.guild
        # someone who left while jailed and came back stays jailed, no roles for them
        if db.execute("SELECT 1 FROM jailed WHERE guild_id=? AND user_id=?", (guild.id, member.id)).fetchone():
            return
        ids = get_setting(guild.id, "autorole_ids", DEFAULT_AUTOROLES)
        roles = [r for r in (guild.get_role(i) for i in ids) if r and r < guild.me.top_role and not r.managed]
        if roles:
            try:
                await member.add_roles(*roles, reason="Decipher: autorole")
            except discord.HTTPException:
                pass

    @commands.command(help="Shows the welcome message as if you just joined")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    async def weltest(self, ctx: commands.Context):
        content, e = welcome_message(ctx.author)
        where = welcome_channel(ctx.guild)
        note = f"-# preview · real ones go to {where.mention}" if where else "-# preview · no welcome channel set"
        await ctx.send(content=note, embed=e, allowed_mentions=discord.AllowedMentions.none())


async def setup(bot: commands.Bot):
    await bot.add_cog(Welcome(bot))
