"""Builds custom embeds (dashboard Embeds page and the agent's send_message tool)."""
import re
from typing import Optional, Tuple

import discord

from modules._util import COLOR

EMOJI_NAME = re.compile(r"(?<![<\w]):([A-Za-z0-9_]{2,32}):(?!\d)")
HEX = re.compile(r"^#?([0-9a-fA-F]{6})$")
URL = re.compile(r"^https?://\S+$")
LINK = re.compile(r"discord(?:app)?\.com/channels/(\d+)/(\d+)/(\d+)")


def emojis(text: str, guild: discord.Guild) -> str:
    """:blue_bow: -> the server's custom emoji (bots can't type them by name like people can)."""
    if not text:
        return text
    return EMOJI_NAME.sub(lambda m: str(discord.utils.get(guild.emojis, name=m.group(1)) or m.group(0)), text)


def colour(value: Optional[str]) -> discord.Colour:
    m = HEX.match((value or "").strip())
    return discord.Colour(int(m.group(1), 16)) if m else COLOR


def url_or_none(value: Optional[str]) -> Optional[str]:
    value = (value or "").strip()
    return value if URL.match(value) else None


def build(guild: discord.Guild, title: str = "", description: str = "", color: str = "", author: str = "",
          author_icon: bool = False, footer: str = "", timestamp: bool = False, image_url: str = "",
          thumbnail_url: str = "", url: str = "", has_upload: bool = False) -> Tuple[Optional[discord.Embed], str]:
    """Returns (embed, error). The embed is None if there's nothing to show."""
    title, description = emojis(title.strip(), guild)[:256], emojis(description.strip(), guild)[:4096]
    author, footer = emojis(author.strip(), guild)[:256], emojis(footer.strip(), guild)[:2048]
    image = url_or_none(image_url)
    if image_url.strip() and not image:
        return None, "The image link has to start with https://"
    if not (title or description or image or has_upload or author or footer):
        return None, "The embed is empty: give it at least a title, text or an image."
    e = discord.Embed(title=title or None, description=description or None, color=colour(color),
                      url=url_or_none(url) if title else None)
    if author:
        e.set_author(name=author, icon_url=guild.icon.url if author_icon and guild.icon else None)
    if footer:
        e.set_footer(text=footer)
    if timestamp:
        e.timestamp = discord.utils.utcnow()
    if has_upload:
        e.set_image(url="attachment://image.png")
    elif image:
        e.set_image(url=image)
    if url_or_none(thumbnail_url):
        e.set_thumbnail(url=thumbnail_url.strip())
    if len(e) > 6000:
        return None, "The embed is too long (Discord allows 6000 characters in total)."
    return e, ""


def parse_link(link: str, guild: discord.Guild) -> Tuple[Optional[int], Optional[int], str]:
    """Message link -> (channel_id, message_id, error)."""
    m = LINK.search(link or "")
    if not m:
        return None, None, "That isn't a message link (right-click the message, Copy Message Link)."
    if int(m.group(1)) != guild.id:
        return None, None, "That message is in a different server."
    return int(m.group(2)), int(m.group(3)), ""
