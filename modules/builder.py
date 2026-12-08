"""Builder module: interactive announcement builder with a live preview."""
from typing import Optional

import discord
from discord.ext import commands

from modules._util import COLOR, embed


def parse_color(text: str) -> Optional[discord.Colour]:
    text = (text or "").strip().lstrip("#")
    if not text:
        return None
    try:
        return discord.Colour(int(text, 16))
    except ValueError:
        return None


class Draft:
    def __init__(self):
        self.title = ""
        self.text = ""
        self.image = ""
        self.footer = ""
        self.ping = ""
        self.channel: Optional[discord.abc.GuildChannel] = None

    def build(self) -> discord.Embed:
        e = discord.Embed(title=self.title or None, description=self.text or None, color=COLOR)
        if self.image:
            e.set_image(url=self.image)
        if self.footer:
            e.set_footer(text=self.footer)
        return e

    def resolve_ping(self, guild: discord.Guild):
        """Returns (content, AllowedMentions) for the ping field."""
        p = self.ping.strip().lower().lstrip("@")
        if not p or p == "none":
            return None, discord.AllowedMentions.none()
        if p in ("everyone", "here"):
            return f"@{p}", discord.AllowedMentions(everyone=True, roles=False, users=False)
        role = discord.utils.find(lambda r: r.name.lower() == p or str(r.id) == p.strip("<&>"), guild.roles)
        if role:
            return role.mention, discord.AllowedMentions(everyone=False, roles=[role], users=False)
        return None, discord.AllowedMentions.none()


class EditModal(discord.ui.Modal, title="announcement"):
    def __init__(self, view: "BuildView"):
        super().__init__()
        d = view.draft
        self.view = view
        self.t = discord.ui.TextInput(label="Title", default=d.title, required=False, max_length=256)
        self.body = discord.ui.TextInput(label="Text", default=d.text, style=discord.TextStyle.paragraph,
                                         max_length=4000)
        self.image = discord.ui.TextInput(label="Image URL (optional)", default=d.image, required=False)
        self.footer = discord.ui.TextInput(label="Footer (optional)", default=d.footer, required=False,
                                           max_length=2048)
        self.ping = discord.ui.TextInput(label="Ping: everyone, here, a role name, or empty", default=d.ping,
                                         required=False, max_length=100)
        for item in (self.t, self.body, self.image, self.footer, self.ping):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction):
        d = self.view.draft
        d.title, d.text, d.footer, d.ping = self.t.value, self.body.value, self.footer.value, self.ping.value
        img = self.image.value.strip()
        d.image = img if img.startswith(("http://", "https://")) else ""
        await interaction.response.edit_message(content=self.view.status(), embed=d.build(), view=self.view)


class BuildView(discord.ui.View):
    def __init__(self, author: discord.Member):
        super().__init__(timeout=900)
        self.author = author
        self.draft = Draft()
        self.message: Optional[discord.Message] = None

    def status(self) -> str:
        where = self.draft.channel.mention if self.draft.channel else "no channel picked"
        ping = self.draft.ping or "no ping"
        return f"-# preview · {where} · {ping}"

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author.id:
            await interaction.response.send_message("This builder isn't yours. Start your own with `!build`.",
                                                    ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        if self.message:
            try:
                await self.message.edit(content="-# builder timed out", view=None)
            except discord.HTTPException:
                pass

    @discord.ui.select(cls=discord.ui.ChannelSelect, placeholder="Channel to post in",
                       channel_types=[discord.ChannelType.text, discord.ChannelType.news], row=0)
    async def pick(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        self.draft.channel = interaction.guild.get_channel(select.values[0].id)
        await interaction.response.edit_message(content=self.status(), view=self)

    @discord.ui.button(label="Edit", style=discord.ButtonStyle.secondary, row=1)
    async def edit(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(EditModal(self))

    @discord.ui.button(label="Send", style=discord.ButtonStyle.secondary, row=1)
    async def send(self, interaction: discord.Interaction, button: discord.ui.Button):
        d = self.draft
        if not d.text:
            return await interaction.response.send_message("Write something first (Edit).", ephemeral=True)
        if d.channel is None:
            return await interaction.response.send_message("Pick a channel first.", ephemeral=True)
        perms = d.channel.permissions_for(self.author)
        if not perms.send_messages:
            return await interaction.response.send_message("You can't post in that channel.", ephemeral=True)
        content, mentions = d.resolve_ping(interaction.guild)
        if content in ("@everyone", "@here") and not perms.mention_everyone:
            return await interaction.response.send_message("You can't ping everyone there.", ephemeral=True)
        try:
            posted = await d.channel.send(content=content, embed=d.build(), allowed_mentions=mentions)
        except discord.HTTPException as exc:
            return await interaction.response.send_message(f"Discord refused it: {exc.text}", ephemeral=True)
        self.stop()
        await interaction.response.edit_message(content=f"-# posted in {d.channel.mention} · {posted.jump_url}",
                                                view=None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary, row=1)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(content="-# cancelled", embed=None, view=None)


class Builder(commands.Cog, name="Builder"):
    """Tools for creating formatted server announcements."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @commands.command(help="Opens the announcement builder: write, preview, pick a channel, send")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    async def build(self, ctx: commands.Context):
        view = BuildView(ctx.author)
        start = embed("Press **Edit** to write the announcement, pick a channel, then **Send**.",
                      title="announcement builder")
        view.message = await ctx.send(content=view.status(), embed=start, view=view)
        ctx.done = True


async def setup(bot: commands.Bot):
    await bot.add_cog(Builder(bot))
