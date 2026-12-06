"""/wrapped: a yearly listening recap."""

from __future__ import annotations

import calendar
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from core.storage import StorageError
from core.wrapped import Wrapped, build_wrapped, rank_twins
from utils import messages
from utils.interaction import reply, safe_defer
from utils.text import format_duration, truncate

if TYPE_CHECKING:
    from main import MusicBot

log = logging.getLogger(__name__)

FIRST_YEAR = 2026
TWIN_CANDIDATES = 10

Year = app_commands.Range[int, FIRST_YEAR, 2100]
YEAR_HELP = "Year to look at (default: this year)"
SHOW_HELP = "Let everyone in this channel see the reply"


def _safe(text: str, limit: int = 60) -> str:
    return discord.utils.escape_mentions(discord.utils.escape_markdown(truncate(text, limit)))


def _song(title: str, artist: str) -> str:
    return f"**{_safe(title)}**" + (f" by {_safe(artist, 40)}" if artist else "")


def format_summary(data: Wrapped, owner: str, year: int) -> str:
    lines = [
        f"### {owner} {year} Wrapped",
        f"**Minutes listened:** `{data.total_ms // 60_000:,}`",
        f"**Plays:** `{data.plays:,}` across `{data.unique_tracks:,}` songs and `{data.unique_artists:,}` artists",
    ]
    if data.songs:
        lines.append(f"**Top song:** {_song(data.songs[0][0], data.songs[0][1])}")
    if data.artists:
        lines.append(f"**Top artist:** **{_safe(data.artists[0][0])}**")
    title, artist, day = data.first_song
    lines.append(f"**First song recorded:** {_song(title, artist)} on `{day}`")
    lines.append(f"**Listening style:** {data.personality[0]}. {data.personality[1]}")
    return "\n".join(lines)


def format_songs(data: Wrapped, owner: str, year: int) -> str:
    lines = [f"### {owner} top songs of {year}"]
    lines += [f"{i}. {_song(t, a)} • `{n}` plays" for i, (t, a, n) in enumerate(data.songs, 1)]
    return "\n".join(lines)


def format_artists(data: Wrapped, owner: str, year: int) -> str:
    lines = [f"### {owner} top artists of {year}"]
    lines += [f"{i}. **{_safe(a)}** • `{n}` plays" for i, (a, n) in enumerate(data.artists, 1)]
    if not data.artists:
        lines.append("No artist names were recorded for these plays.")
    return "\n".join(lines)


def format_months(data: Wrapped, owner: str, year: int) -> str:
    lines = [f"### {owner} {year} month by month"]
    for month, ms, artist in data.months:
        top = f" • mostly **{_safe(artist, 40)}**" if artist else ""
        lines.append(f"**{calendar.month_abbr[month]}** `{format_duration(ms)}`{top}")
    lines.append("")
    lines.append(f"**Biggest day:** `{data.top_day[0]}` (`{format_duration(data.top_day[1])}`)")
    lines.append(f"**Longest streak:** `{data.longest_streak}` day(s) in a row")
    return "\n".join(lines)


class WrappedCog(commands.Cog, name="Wrapped"):
    def __init__(self, bot: MusicBot) -> None:
        self.bot = bot

    wrapped_group = app_commands.Group(name="wrapped", description="Your yearly listening recap", guild_only=True)

    async def _load(self, interaction: discord.Interaction, year: int | None, show_everyone: bool) -> tuple[Wrapped, int] | None:
        """Defer and load a year. Returns None after telling the user why there is nothing to show."""
        chosen = year or datetime.now(UTC).year
        if not await safe_defer(interaction, ephemeral=not show_everyone):
            return None
        try:
            rows = await self.bot.storage.get_wrapped_rows(interaction.user.id, chosen)
        except StorageError:
            await reply(interaction, messages.storage_unavailable(), ephemeral=not show_everyone)
            return None
        data = build_wrapped(rows)
        if data is None:
            await reply(interaction, messages.wrapped_empty(chosen), ephemeral=not show_everyone)
            return None
        return data, chosen

    @staticmethod
    def _owner(interaction: discord.Interaction, show_everyone: bool) -> str:
        return f"{_safe(interaction.user.display_name, 32)}'s" if show_everyone else "Your"

    @wrapped_group.command(name="summary", description="Your year at a glance")
    @app_commands.describe(year=YEAR_HELP, show_everyone=SHOW_HELP)
    async def summary(self, interaction: discord.Interaction, year: Year | None = None, show_everyone: bool = False) -> None:
        loaded = await self._load(interaction, year, show_everyone)
        if loaded:
            text = format_summary(loaded[0], self._owner(interaction, show_everyone), loaded[1])
            await reply(interaction, text, ephemeral=not show_everyone)

    @wrapped_group.command(name="songs", description="Your most played songs")
    @app_commands.describe(year=YEAR_HELP, show_everyone=SHOW_HELP)
    async def songs(self, interaction: discord.Interaction, year: Year | None = None, show_everyone: bool = False) -> None:
        loaded = await self._load(interaction, year, show_everyone)
        if loaded:
            text = format_songs(loaded[0], self._owner(interaction, show_everyone), loaded[1])
            await reply(interaction, text, ephemeral=not show_everyone)

    @wrapped_group.command(name="artists", description="Your most played artists")
    @app_commands.describe(year=YEAR_HELP, show_everyone=SHOW_HELP)
    async def artists(self, interaction: discord.Interaction, year: Year | None = None, show_everyone: bool = False) -> None:
        loaded = await self._load(interaction, year, show_everyone)
        if loaded:
            text = format_artists(loaded[0], self._owner(interaction, show_everyone), loaded[1])
            await reply(interaction, text, ephemeral=not show_everyone)

    @wrapped_group.command(name="months", description="Your year month by month, with your longest streak")
    @app_commands.describe(year=YEAR_HELP, show_everyone=SHOW_HELP)
    async def months(self, interaction: discord.Interaction, year: Year | None = None, show_everyone: bool = False) -> None:
        loaded = await self._load(interaction, year, show_everyone)
        if loaded:
            text = format_months(loaded[0], self._owner(interaction, show_everyone), loaded[1])
            await reply(interaction, text, ephemeral=not show_everyone)

    @wrapped_group.command(name="twin", description="Find the server member whose taste is closest to yours")
    @app_commands.describe(year=YEAR_HELP, show_everyone=SHOW_HELP)
    async def twin(self, interaction: discord.Interaction, year: Year | None = None, show_everyone: bool = False) -> None:
        loaded = await self._load(interaction, year, show_everyone)
        guild = interaction.guild
        if not loaded or guild is None:
            return
        data, chosen = loaded
        mine = data.twin_artists
        try:
            others = await self.bot.storage.get_wrapped_listeners(interaction.user.id, chosen, [name.casefold() for name in mine])
        except StorageError:
            await reply(interaction, messages.storage_unavailable(), ephemeral=not show_everyone)
            return

        for user_id, shared in rank_twins(mine, others)[:TWIN_CANDIDATES]:
            if not await self._is_member(guild, user_id):
                continue
            percent = round(100 * len(shared) / len(mine))
            who = f"<@{interaction.user.id}>'s" if show_everyone else "Your"
            names = ", ".join(f"**{_safe(a, 40)}**" for a in shared[:5])
            text = (
                f"### {who} {chosen} music twin\n<@{user_id}>\n"
                f"**Match:** `{percent}%` of the top artists ({len(shared)} of {len(mine)})\n"
                f"**You both played:** {names}"
            )
            if show_everyone:
                text = text.replace("**You both played:**", "**Both played:**")
            await reply(interaction, text, ephemeral=not show_everyone)
            return
        await reply(interaction, "No music twin in this server yet. Try again after more listening.", ephemeral=not show_everyone)

    @staticmethod
    async def _is_member(guild: discord.Guild, user_id: int) -> bool:
        if guild.get_member(user_id) is not None:
            return True
        try:
            await guild.fetch_member(user_id)
        except discord.HTTPException:
            return False
        return True


async def setup(bot: MusicBot) -> None:
    await bot.add_cog(WrappedCog(bot))
