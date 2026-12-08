"""Core module: !commands, !ping, !version and global error handling."""
import logging
import subprocess

import discord
from discord.ext import commands

log = logging.getLogger("core")
FIELD_LIMIT = 1024


def usage_of(cmd: commands.Command) -> str:
    return cmd.usage if cmd.usage is not None else cmd.signature


class Core(commands.Cog, name="Core"):
    """Basic bot commands."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    # ---------- !commands ----------
    @commands.command(
        name="commands",
        aliases=["help", "cmds"],
        help="Shows all commands, or details about one command",
        usage="[command]",
    )
    async def commands_list(self, ctx: commands.Context, *, query: str = None):
        prefix = ctx.clean_prefix

        # Detail view: !commands warn
        if query:
            cmd = self.bot.get_command(query.lower().lstrip(prefix))
            if cmd is None or cmd.hidden:
                return await ctx.send(f"No command called `{query}`.")
            embed = discord.Embed(
                title=f"{prefix}{cmd.qualified_name}",
                description=cmd.help or "No description.",
                color=discord.Color.blurple(),
            )
            embed.add_field(name="Usage", value=f"`{prefix}{cmd.qualified_name} {usage_of(cmd)}`".replace(" `", "`"), inline=False)
            if cmd.aliases:
                embed.add_field(name="Aliases", value=", ".join(f"`{a}`" for a in cmd.aliases), inline=False)
            embed.add_field(name="Module", value=cmd.cog_name or "None", inline=False)
            embed.set_footer(text="Decipher • <> = required, [] = optional")
            return await ctx.send(embed=embed)

        # List view: every module and its commands
        embed = discord.Embed(
            title="Decipher Commands",
            description=f"Use `{prefix}commands <command>` for details.",
            color=discord.Color.blurple(),
        )
        embed.set_footer(text="Decipher")
        for cog_name, cog in sorted(self.bot.cogs.items()):
            cmds = sorted((c for c in cog.get_commands() if not c.hidden), key=lambda c: c.name)
            if not cmds:
                continue
            lines = [f"`{prefix}{c.name}` - {c.short_doc or 'No description'}" for c in cmds]
            # split into several fields if a module gets long
            chunk, first = "", True
            for line in lines:
                if len(chunk) + len(line) + 1 > FIELD_LIMIT:
                    embed.add_field(name=f"{cog_name} module" + ("" if first else " (cont.)"), value=chunk, inline=False)
                    chunk, first = "", False
                chunk += line + "\n"
            if chunk:
                embed.add_field(name=f"{cog_name} module" + ("" if first else " (cont.)"), value=chunk, inline=False)
        await ctx.send(embed=embed)

    # ---------- !ping ----------
    @commands.command(help="Shows the bot's latency")
    async def ping(self, ctx: commands.Context):
        await ctx.send(f"Pong! `{round(self.bot.latency * 1000)} ms`")

    # ---------- !version ----------
    @commands.command(aliases=["about"], help="Shows which version of Decipher is running")
    async def version(self, ctx: commands.Context):
        try:
            out = subprocess.run(["git", "log", "-1", "--format=%h|%s|%cr"], capture_output=True,
                                 text=True, timeout=5).stdout.strip()
            commit, subject, when = out.split("|", 2)
            text = f"Commit `{commit}` ({when})\n{subject}"
        except Exception:
            text = "Unknown version (not running from git)."
        await ctx.send(embed=discord.Embed(title="Decipher", description=text, color=discord.Color.blurple()))

    # ---------- error handling for all modules ----------
    @commands.Cog.listener()
    async def on_command_error(self, ctx: commands.Context, error: commands.CommandError):
        if isinstance(error, commands.CommandNotFound):
            return
        usage = f"`{ctx.clean_prefix}{ctx.command.qualified_name} {usage_of(ctx.command)}`" if ctx.command else ""

        if isinstance(error, commands.MissingRequiredArgument):
            await ctx.send(f"Missing `{error.param.name}`. Usage: {usage}")
        elif isinstance(error, (commands.MemberNotFound, commands.UserNotFound)):
            await ctx.send(f"I couldn't find that user. Usage: {usage}")
        elif isinstance(error, commands.BadArgument):
            await ctx.send(f"{error} Usage: {usage}")
        elif isinstance(error, commands.MissingPermissions):
            perms = ", ".join(p.replace("_", " ").title() for p in error.missing_permissions)
            await ctx.send(f"You need the **{perms}** permission for that.")
        elif isinstance(error, commands.BotMissingPermissions):
            perms = ", ".join(p.replace("_", " ").title() for p in error.missing_permissions)
            await ctx.send(f"I need the **{perms}** permission for that.")
        elif isinstance(error, commands.NoPrivateMessage):
            await ctx.send("That command only works in a server.")
        elif isinstance(error, commands.CommandOnCooldown):
            await ctx.send(f"Slow down, try again in {error.retry_after:.1f}s.")
        elif isinstance(error, commands.CheckFailure):
            await ctx.send("You can't use that command.")
        elif isinstance(error, commands.CommandInvokeError) and isinstance(error.original, discord.Forbidden):
            await ctx.send("Discord didn't let me do that. Check that my role is above the target's role.")
        else:
            log.exception("Error in command %s", ctx.command, exc_info=error)
            await ctx.send("Something went wrong. Check the bot console.")


async def setup(bot: commands.Bot):
    await bot.add_cog(Core(bot))
