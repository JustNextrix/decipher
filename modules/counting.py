"""Counting module: a channel where people count up one number at a time, with a server record.

Set up on the Counting page of the dashboard."""
import logging
import re

import discord
from discord.ext import commands

from modules._db import db, get_setting, now
from modules._util import embed

log = logging.getLogger("counting")

db.execute("""CREATE TABLE IF NOT EXISTS counting (
    guild_id INTEGER PRIMARY KEY, current INTEGER NOT NULL DEFAULT 0, last_user INTEGER, last_message INTEGER,
    record INTEGER NOT NULL DEFAULT 0, record_at INTEGER, fails INTEGER NOT NULL DEFAULT 0)""")
db.commit()

NUMBER = re.compile(r"^\s*(\d{1,9})(?!\d)")


def state(guild_id: int):
    row = db.execute("SELECT * FROM counting WHERE guild_id=?", (guild_id,)).fetchone()
    if row is None:
        db.execute("INSERT INTO counting (guild_id) VALUES (?)", (guild_id,))
        db.commit()
        row = db.execute("SELECT * FROM counting WHERE guild_id=?", (guild_id,)).fetchone()
    return row


class Counting(commands.Cog, name="Counting"):
    """Count together, one number at a time."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @staticmethod
    def channel_id(guild_id: int):
        return get_setting(guild_id, "count_channel_id")

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or message.guild is None or message.channel.id != self.channel_id(message.guild.id):
            return
        gid = message.guild.id
        m = NUMBER.match(message.content)
        if m is None:
            if get_setting(gid, "count_delete_other", False):
                try:
                    await message.delete()
                except discord.HTTPException:
                    pass
            return
        s = state(gid)
        number, expected = int(m.group(1)), s["current"] + 1
        twice = get_setting(gid, "count_no_twice", True) and s["last_user"] == message.author.id
        if number == expected and not twice:
            record = number > s["record"]
            db.execute("UPDATE counting SET current=?, last_user=?, last_message=?, record=MAX(record, ?), "
                       "record_at=CASE WHEN ?>record THEN ? ELSE record_at END WHERE guild_id=?",
                       (number, message.author.id, message.id, number, number, now(), gid))
            db.commit()
            try:
                await message.add_reaction("\N{WHITE HEAVY CHECK MARK}")
                if record and s["record"] > 0 and number == s["record"] + 1:  # just beat the old record
                    await message.add_reaction("\N{TROPHY}")
            except discord.HTTPException:
                pass
            return
        # wrong number, or the same person twice in a row
        try:
            await message.add_reaction("\N{CROSS MARK}")
        except discord.HTTPException:
            pass
        why = "You can't count twice in a row." if twice else f"The next number was **{expected}**."
        if get_setting(gid, "count_reset", True):
            db.execute("UPDATE counting SET current=0, last_user=NULL, last_message=NULL, fails=fails+1 WHERE guild_id=?",
                       (gid,))
            db.commit()
            text = (f"{message.author.mention} ruined it at **{s['current']}**. {why}\n"
                    f"Start again from **1**. The record is **{max(s['record'], s['current'])}**.")
        else:
            text = f"{message.author.mention}, {why[0].lower() + why[1:]}"
        try:
            await message.channel.send(embed=embed(text), allowed_mentions=discord.AllowedMentions(users=[message.author]))
        except discord.HTTPException:
            pass

    @commands.Cog.listener()
    async def on_message_delete(self, message: discord.Message):
        """Deleting your number to confuse people doesn't work: Azi says what the count was."""
        if message.guild is None or message.channel.id != self.channel_id(message.guild.id):
            return
        s = state(message.guild.id)
        if s["last_message"] == message.id:
            try:
                await message.channel.send(embed=embed(
                    f"{message.author.mention} deleted their number **{s['current']}**. "
                    f"The next number is **{s['current'] + 1}**."), allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                pass

    @commands.command(name="count", help="Shows the current count and the record")
    @commands.guild_only()
    async def count_cmd(self, ctx: commands.Context):
        ch = self.channel_id(ctx.guild.id)
        if not ch:
            return await ctx.send(embed=embed("Counting isn't set up. Pick a channel in the dashboard."))
        s = state(ctx.guild.id)
        await ctx.send(embed=embed(f"Next number: **{s['current'] + 1}** in <#{ch}>\nRecord: **{s['record']}**\n"
                                   f"Times it went wrong: {s['fails']}", title="counting"))


async def setup(bot: commands.Bot):
    await bot.add_cog(Counting(bot))
