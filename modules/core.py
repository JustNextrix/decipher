"""Utility module: !commands, !ping, !announce, !version, !system and global error handling."""
import logging
import os
import platform
import shutil
import subprocess
import time

import discord
from discord.ext import commands

from modules._db import module_enabled
from modules._util import COLOR, embed, fmt_duration

log = logging.getLogger("core")
FIELD_LIMIT = 1024


def usage_of(cmd: commands.Command) -> str:
    return cmd.usage if cmd.usage is not None else cmd.signature


def _read(path: str) -> str:
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return ""


def _meminfo() -> dict:
    info = {}
    for line in _read("/proc/meminfo").splitlines():
        key, _, rest = line.partition(":")
        if rest.strip():
            info[key] = int(rest.split()[0]) * 1024  # kB -> bytes
    return info


def _mib(n: float) -> str:
    return f"{n / 1_048_576:.0f}"


class Core(commands.Cog, name="Utility"):
    """Diagnostics, help and announcements."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.started = time.time()

    # ---------- !commands ----------
    @commands.command(name="commands", aliases=["help", "cmds"],
                      help="Shows all commands, or details about one command", usage="[command]")
    async def commands_list(self, ctx: commands.Context, *, query: str = None):
        prefix = ctx.clean_prefix

        if query:  # detail view: !commands warn
            cmd = self.bot.get_command(query.lower().lstrip(prefix))
            if cmd is None or cmd.hidden:
                return await ctx.send(embed=embed(f"No command called `{query}`."))
            e = embed(cmd.help or "No description.", title=f"{prefix}{cmd.qualified_name}")
            e.add_field(name="Usage", value=f"`{prefix}{cmd.qualified_name} {usage_of(cmd)}`".replace(" `", "`"),
                        inline=False)
            if cmd.aliases:
                e.add_field(name="Aliases", value=" ".join(f"`{a}`" for a in cmd.aliases), inline=False)
            e.add_field(name="Module", value=cmd.cog_name or "None", inline=False)
            e.set_footer(text="<> required · [] optional")
            return await ctx.send(embed=e)

        e = embed(f"`{prefix}commands <command>` for details.", title="decipher")
        for cog_name, cog in sorted(self.bot.cogs.items()):
            cmds = sorted((c for c in cog.get_commands() if not c.hidden), key=lambda c: c.name)
            if not cmds or (ctx.guild and not module_enabled(ctx.guild.id, cog_name)):
                continue  # empty or switched off in the dashboard
            lines = [f"`{prefix}{c.name}` {c.short_doc or ''}" for c in cmds]
            chunk, first = (f"-# {cog.description}\n" if cog.description else ""), True
            for line in lines:  # split long modules over several fields
                if len(chunk) + len(line) + 1 > FIELD_LIMIT:
                    e.add_field(name=f"{cog_name} module" + ("" if first else " (cont.)"), value=chunk, inline=False)
                    chunk, first = "", False
                chunk += line + "\n"
            if chunk:
                e.add_field(name=f"{cog_name} module" + ("" if first else " (cont.)"), value=chunk, inline=False)
        await ctx.send(embed=e)

    # ---------- !ping ----------
    @commands.command(help="Shows the bot's latency")
    async def ping(self, ctx: commands.Context):
        await ctx.send(embed=embed(f"`{round(self.bot.latency * 1000)} ms`"))

    # ---------- !announce ----------
    @commands.command(help="Posts a quick announcement", usage="<channel> <text>")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    async def announce(self, ctx: commands.Context, channel: discord.TextChannel, *, text: str):
        if not channel.permissions_for(ctx.author).send_messages:
            return await ctx.send(embed=embed("You can't post in that channel."))
        e = embed(text)
        e.set_author(name=ctx.guild.name, icon_url=ctx.guild.icon.url if ctx.guild.icon else None)
        await channel.send(embed=e, allowed_mentions=discord.AllowedMentions.none())
        ctx.done = True
        if channel != ctx.channel:
            await ctx.send(embed=embed(f"Posted in {channel.mention}."))

    # ---------- !version ----------
    @commands.command(aliases=["about"], help="Shows which version of Decipher is running")
    async def version(self, ctx: commands.Context):
        try:
            out = subprocess.run(["git", "log", "-1", "--format=%h|%s|%cr"], capture_output=True,
                                 text=True, timeout=5).stdout.strip()
            commit, subject, when = out.split("|", 2)
            text = f"`{commit}` · {when}\n{subject}"
        except Exception:
            text = "Unknown version (not running from git)."
        await ctx.send(embed=embed(text, title="decipher"))

    # ---------- !system ----------
    @commands.command(aliases=["sys", "specs", "neofetch"], help="Shows what machine Decipher runs on")
    async def system(self, ctx: commands.Context):
        osr = dict(line.split("=", 1) for line in _read("/etc/os-release").splitlines() if "=" in line)
        os_name = osr.get("PRETTY_NAME", platform.system()).strip('"')
        host = _read("/sys/class/dmi/id/product_name").strip() or "unknown"
        cpu = next((l.split(":", 1)[1].strip() for l in _read("/proc/cpuinfo").splitlines()
                    if l.startswith("model name")), platform.processor() or "unknown")
        mem = _meminfo()
        mem_total, mem_avail = mem.get("MemTotal", 0), mem.get("MemAvailable", 0)
        mem_used = mem_total - mem_avail
        swap_total = mem.get("SwapTotal", 0)
        swap_used = swap_total - mem.get("SwapFree", 0)
        disk = shutil.disk_usage("/")
        load = " ".join(f"{x:.2f}" for x in os.getloadavg()) if hasattr(os, "getloadavg") else "-"
        sys_up = float((_read("/proc/uptime").split() or ["0"])[0])
        rss = next((int(l.split()[1]) * 1024 for l in _read("/proc/self/status").splitlines()
                    if l.startswith("VmRSS")), 0)

        rows = [
            ("os", f"{os_name} {platform.machine()}"),
            ("host", host),
            ("kernel", platform.release()),
            ("cpu", f"{cpu} ({os.cpu_count()})"),
            ("load", load),
            ("memory", f"{_mib(mem_used)} / {_mib(mem_total)} MiB ({mem_used / mem_total * 100:.0f}%)"
             if mem_total else "-"),
            ("swap", f"{_mib(swap_used)} / {_mib(swap_total)} MiB" if swap_total else "none"),
            ("disk", f"{disk.used / 1e9:.1f} / {disk.total / 1e9:.1f} GB ({disk.used / disk.total * 100:.0f}%)"),
            ("uptime", f"{fmt_duration(int(sys_up))} · bot {fmt_duration(int(time.time() - self.started))}"),
            ("bot ram", f"{_mib(rss)} MiB"),
            ("python", f"{platform.python_version()} · discord.py {discord.__version__}"),
            ("latency", f"{round(self.bot.latency * 1000)} ms · {len(self.bot.guilds)} server(s)"),
        ]
        # labels fade through the spectrum, like light through the glass butterfly
        prism = [31, 31, 33, 33, 32, 32, 36, 36, 34, 34, 35, 35]
        head = f"decipher@{platform.node()}"
        body = "\n".join(f"\u001b[1;{prism[i % len(prism)]}m{k:<8}\u001b[0m {v}" for i, (k, v) in enumerate(rows))
        text = f"```ansi\n\u001b[1;37m{head}\u001b[0m\n{'─' * len(head)}\n{body}\n```"
        await ctx.send(embed=discord.Embed(description=text, color=COLOR))

    # ---------- error handling for all modules ----------
    @commands.Cog.listener()
    async def on_command_error(self, ctx: commands.Context, error: commands.CommandError):
        if isinstance(error, commands.CommandNotFound) or getattr(error, "handled", False):
            return
        usage = f"`{ctx.clean_prefix}{ctx.command.qualified_name} {usage_of(ctx.command)}`" if ctx.command else ""

        if isinstance(error, commands.MissingRequiredArgument):
            text = f"Missing `{error.param.name}`.\n{usage}"
        elif isinstance(error, (commands.MemberNotFound, commands.UserNotFound)):
            text = f"Couldn't find that user.\n{usage}"
        elif isinstance(error, commands.BadArgument):
            text = f"{error}\n{usage}"
        elif isinstance(error, commands.MissingPermissions):
            perms = ", ".join(p.replace("_", " ").title() for p in error.missing_permissions)
            text = f"You need **{perms}** for that."
        elif isinstance(error, commands.BotMissingPermissions):
            perms = ", ".join(p.replace("_", " ").title() for p in error.missing_permissions)
            text = f"I need **{perms}** for that."
        elif isinstance(error, commands.NoPrivateMessage):
            text = "That only works in a server."
        elif isinstance(error, commands.CommandOnCooldown):
            text = f"Slow down, try again in {error.retry_after:.1f}s."
        elif isinstance(error, commands.CheckFailure):
            text = "You can't use that command."
        elif isinstance(error, commands.CommandInvokeError) and isinstance(error.original, discord.Forbidden):
            text = "Discord didn't let me do that. My role probably needs to be higher."
        else:
            log.exception("Error in command %s", ctx.command, exc_info=error)
            text = "Something went wrong. It's in the logs."
        try:
            await ctx.send(embed=embed(text))
        except discord.HTTPException:
            pass


async def setup(bot: commands.Bot):
    await bot.add_cog(Core(bot))
