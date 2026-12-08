"""Booster Perks module: every server booster can make and style their own role."""
import re
from typing import Optional

import discord
from discord.ext import commands

from modules._db import db
from modules._util import embed

db.execute("""CREATE TABLE IF NOT EXISTS booster_roles (
    guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, role_id INTEGER NOT NULL,
    PRIMARY KEY (guild_id, user_id))""")
db.commit()

HEX = re.compile(r"^#?([0-9a-fA-F]{6})$")


def booster_only():
    async def predicate(ctx: commands.Context):
        if ctx.guild is None:
            raise commands.NoPrivateMessage()
        if ctx.author.premium_since is None and not ctx.author.guild_permissions.administrator:
            raise commands.CheckFailure("boost")
        return True
    return commands.check(predicate)


class Booster(commands.Cog, name="Booster Perks"):
    """Custom roles for people who boost the server."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    def get_role(self, member: discord.Member) -> Optional[discord.Role]:
        row = db.execute("SELECT role_id FROM booster_roles WHERE guild_id=? AND user_id=?",
                         (member.guild.id, member.id)).fetchone()
        return member.guild.get_role(row["role_id"]) if row else None

    async def cog_command_error(self, ctx: commands.Context, error):
        if isinstance(error, commands.CheckFailure) and str(error) == "boost":
            await ctx.send(embed=embed("Booster roles are a perk for people who boost the server."))
            error.handled = True

    @commands.group(invoke_without_command=True, help="Your own booster role: rename, color, icon, remove",
                    usage="[rename|color|icon|remove] ...")
    @booster_only()
    @commands.bot_has_permissions(manage_roles=True)
    async def boosterrole(self, ctx: commands.Context):
        role = self.get_role(ctx.author)
        if role is None:
            guild = ctx.guild
            # sit right above the Nitro Booster role so the colour shows
            anchor = guild.premium_subscriber_role
            role = await guild.create_role(name=ctx.author.display_name[:100], reason="Decipher: booster role")
            if anchor and anchor.position + 1 < guild.me.top_role.position:
                try:
                    await role.edit(position=anchor.position + 1)
                except discord.HTTPException:
                    pass
            await ctx.author.add_roles(role, reason="Decipher: booster role")
            db.execute("INSERT OR REPLACE INTO booster_roles (guild_id, user_id, role_id) VALUES (?,?,?)",
                       (guild.id, ctx.author.id, role.id))
            db.commit()
            text = f"Made you {role.mention}. Style it:"
        else:
            text = f"Your role is {role.mention}."
        p = ctx.clean_prefix
        await ctx.send(embed=embed(f"{text}\n`{p}boosterrole rename <name>`\n`{p}boosterrole color <#hex>`\n"
                                   f"`{p}boosterrole icon <emoji or attach an image>`\n`{p}boosterrole remove`",
                                   title="booster role"))

    async def own_role(self, ctx) -> Optional[discord.Role]:
        role = self.get_role(ctx.author)
        if role is None:
            await ctx.send(embed=embed(f"You don't have one yet. Run `{ctx.clean_prefix}boosterrole` first."))
        return role

    @boosterrole.command(help="Renames your booster role", usage="<name>")
    async def rename(self, ctx: commands.Context, *, name: str):
        role = await self.own_role(ctx)
        if role:
            await role.edit(name=name[:100], reason="Decipher: booster rename")
            await ctx.send(embed=embed(f"Renamed to {role.mention}."))

    @boosterrole.command(aliases=["colour"], help="Sets your booster role color", usage="<#hex>")
    async def color(self, ctx: commands.Context, hex_code: str):
        role = await self.own_role(ctx)
        if role is None:
            return
        m = HEX.match(hex_code)
        if not m:
            return await ctx.send(embed=embed("Use a hex color like `#9b59b6`."))
        await role.edit(colour=discord.Colour(int(m.group(1), 16)), reason="Decipher: booster color")
        await ctx.send(embed=discord.Embed(description=f"Color set for {role.mention}.",
                                           color=discord.Colour(int(m.group(1), 16))))

    @boosterrole.command(help="Sets your role icon (needs server boost level 2)", usage="<emoji or image>")
    async def icon(self, ctx: commands.Context, emoji: str = None):
        role = await self.own_role(ctx)
        if role is None:
            return
        if "ROLE_ICONS" not in ctx.guild.features:
            return await ctx.send(embed=embed("Role icons need server boost level 2."))
        if ctx.message.attachments:
            icon = await ctx.message.attachments[0].read()
        elif emoji:
            icon = emoji
        else:
            return await ctx.send(embed=embed("Give an emoji or attach an image."))
        try:
            await role.edit(display_icon=icon, reason="Decipher: booster icon")
        except (discord.HTTPException, ValueError):
            return await ctx.send(embed=embed("Discord didn't accept that icon. Use a normal emoji or a PNG/JPG."))
        await ctx.send(embed=embed(f"Icon set for {role.mention}."))

    @boosterrole.command(help="Deletes your booster role")
    async def remove(self, ctx: commands.Context):
        role = await self.own_role(ctx)
        if role is None:
            return
        await role.delete(reason="Decipher: booster role removed")
        db.execute("DELETE FROM booster_roles WHERE guild_id=? AND user_id=?", (ctx.guild.id, ctx.author.id))
        db.commit()
        await ctx.send(embed=embed("Your booster role is gone."))

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        """Stopped boosting: the custom role goes away."""
        if before.premium_since and not after.premium_since:
            role = self.get_role(after)
            if role:
                try:
                    await role.delete(reason="Decipher: stopped boosting")
                except discord.HTTPException:
                    pass
            db.execute("DELETE FROM booster_roles WHERE guild_id=? AND user_id=?", (after.guild.id, after.id))
            db.commit()


async def setup(bot: commands.Bot):
    await bot.add_cog(Booster(bot))
