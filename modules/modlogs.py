"""Logging module: posts every moderation command, with all its parameters, to the log channel."""
from datetime import timedelta

import discord
from discord.ext import commands

from modules._util import COLOR, fmt_duration, send_log

LOGGED_MODULES = {"Moderation", "Jail", "Feedback", "Builder"}
LOGGED_COMMANDS = {"announce"}


def describe(value) -> str:
    if isinstance(value, (discord.Member, discord.User)):
        return f"{value.mention} `{value}` ({value.id})"
    if isinstance(value, (discord.abc.GuildChannel, discord.Thread)):
        return f"{value.mention} ({value.id})"
    if isinstance(value, discord.Role):
        return f"{value.mention} ({value.id})"
    if isinstance(value, timedelta):
        return fmt_duration(value)
    if value is None:
        return "*(not given)*"
    return f"`{str(value)[:200]}`"


def parsed_args(ctx: commands.Context) -> dict:
    names = list(ctx.command.clean_params.keys())
    values = list(ctx.args[2:])  # skip cog and ctx
    args = dict(zip(names, values))
    args.update(ctx.kwargs)
    return args


class ModLogs(commands.Cog, name="Logging"):
    """Logs moderation commands."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    def should_log(self, ctx: commands.Context) -> bool:
        return (ctx.guild is not None and ctx.command is not None and
                (ctx.command.cog_name in LOGGED_MODULES or ctx.command.qualified_name in LOGGED_COMMANDS))

    def build(self, ctx: commands.Context, title: str) -> discord.Embed:
        embed = discord.Embed(title=title, color=COLOR, timestamp=discord.utils.utcnow())
        embed.add_field(name="Moderator", value=f"{ctx.author.mention} `{ctx.author}` ({ctx.author.id})", inline=False)
        embed.add_field(name="Channel", value=ctx.channel.mention, inline=True)
        case = getattr(ctx, "case", None)
        if case:
            embed.add_field(name="Case", value=f"#{case}", inline=True)
        embed.add_field(name="Typed", value=f"```{ctx.message.content[:1000]}```", inline=False)
        args = parsed_args(ctx)
        if args:
            lines = "\n".join(f"**{k}:** {describe(v)}" for k, v in args.items())
            embed.add_field(name="Parameters", value=lines[:1024], inline=False)
        embed.set_footer(text=f"Message ID {ctx.message.id}")
        return embed

    @commands.Cog.listener()
    async def on_command_completion(self, ctx: commands.Context):
        if not self.should_log(ctx):
            return
        if getattr(ctx, "done", False):
            embed = self.build(ctx, f"{ctx.clean_prefix}{ctx.command.qualified_name}")
        else:
            embed = self.build(ctx, f"{ctx.clean_prefix}{ctx.command.qualified_name} · refused")
            note = getattr(ctx, "note", None)
            if note:
                embed.add_field(name="Why", value=note[:1024], inline=False)
        await send_log(ctx.guild, embed=embed)

    @commands.Cog.listener()
    async def on_command_error(self, ctx: commands.Context, error: commands.CommandError):
        if isinstance(error, commands.CommandNotFound) or not self.should_log(ctx):
            return
        embed = self.build(ctx, f"{ctx.clean_prefix}{ctx.command.qualified_name} · failed")
        err = error.original if isinstance(error, commands.CommandInvokeError) else error
        embed.add_field(name="Error", value=f"`{type(err).__name__}: {str(err)[:900]}`", inline=False)
        await send_log(ctx.guild, embed=embed)


async def setup(bot: commands.Bot):
    await bot.add_cog(ModLogs(bot))
