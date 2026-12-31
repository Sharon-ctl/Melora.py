"""Personal library utilities, Mewsic interchange, and karaoke."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import random
import re
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from core.queue import QueueItem, extract_user_avatar_url
from core.scheduled_play import ParsedJoinTime, build_join_time_choices, parse_join_time
from core.spotify import parse_spotify_url
from core.storage import StorageError, StorageUnavailable, StoredTrack
from utils import messages
from utils.checks import check_bot_channel_permissions, guild_member, music_channel_only, require_dj, user_voice_channel
from utils.components_v2 import BaseCardView, PaginatedPage, PaginatedView, TextDisplay, create_card_container, reply_card
from utils.errors import BotUserError, StageUnsupported, WrongChannel
from utils.interaction import reply, safe_defer
from utils.profile_canvas import render_profile, render_stats
from utils.text import clean, format_duration, format_uptime, truncate

if TYPE_CHECKING:
    from core.guild_player import GuildPlayer
    from main import MusicBot

log = logging.getLogger(__name__)
MAX_IMPORT_BYTES = 5 * 1024 * 1024
MAX_IMPORT_TRACKS = 250
YOUTUBE_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")


def _mewsic(tracks: list[StoredTrack], name: str) -> bytes:
    rows = []
    ids = []
    for t in tracks:
        tid = f"{random.getrandbits(64):016x}"
        ids.append(tid)
        match = re.search(r"(?:youtu\.be/|youtube\.com/watch\?v=)([A-Za-z0-9_-]{11})", t.uri)
        rows.append(
            {
                "id": tid,
                "title": t.title,
                "artist": t.artist,
                "album": "Unknown Album",
                "duration": max(0, t.duration_ms) / 1000,
                "file_path": "",
                "source_id": match.group(1) if match else None,
            }
        )
    return json.dumps(
        {
            "id": f"{random.getrandbits(64):016x}",
            "name": name,
            "file_path": "",
            "track_ids": ids,
            "tracks": rows,
            "created_at": int(time.time()),
        },
        ensure_ascii=False,
        indent=2,
    ).encode("utf-8")


def _parse_mewsic(data: bytes) -> tuple[str, list[StoredTrack]]:
    try:
        payload = json.loads(data)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("That file is not valid UTF-8 JSON.") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("tracks"), list):
        raise ValueError("Expected a Mewsic JSON file with a tracks array.")
    rows = payload["tracks"]
    if not rows or len(rows) > MAX_IMPORT_TRACKS:
        raise ValueError(f"The file must contain between 1 and {MAX_IMPORT_TRACKS} tracks.")
    out: list[StoredTrack] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        title = clean(str(row.get("title") or ""))[:200]
        artist = clean(str(row.get("artist") or ""))[:100]
        if not title:
            continue
        # Resolve the best playback URI we can from the Mewsic track record.
        # source_id may be a bare YouTube video ID, a full URL, or null.
        source_id = str(row.get("source_id") or "")
        uri = ""
        if YOUTUBE_ID.fullmatch(source_id):
            # Bare 11-char YouTube video ID - build a direct watch URL.
            uri = f"https://www.youtube.com/watch?v={source_id}"
        else:
            # source_id may be a full Apple Music / iTunes / jiosaavn URL or
            # another provider URL that Lavalink cannot resolve directly.
            # Try to extract a YouTube video ID from it before giving up.
            _YT_URL_RE = re.compile(
                r"(?:youtu\.be/|youtube\.com/(?:watch\?v=|shorts/|embed/))([A-Za-z0-9_-]{11})"
            )
            yt_match = _YT_URL_RE.search(source_id)
            if yt_match:
                uri = f"https://www.youtube.com/watch?v={yt_match.group(1)}"
            # Otherwise leave uri="" - the item will be found by title/artist search.
        try:
            duration = max(0, min(int(float(row.get("duration") or 0) * 1000), 86_400_000))
        except (TypeError, ValueError, OverflowError):
            duration = 0
        # Metadata without a resolvable URI is found by title/artist search.
        out.append(StoredTrack(uri=uri, title=title, artist=artist, duration_ms=duration))
    if not out:
        raise ValueError("No usable tracks were found in that file.")
    return clean(str(payload.get("name") or "Imported playlist"))[:80] or "Imported playlist", out


class Features(commands.Cog):
    def __init__(self, bot: MusicBot) -> None:
        self.bot = bot
        self._karaoke: dict[int, tuple[discord.Message, asyncio.Task[None]]] = {}

    @app_commands.command(name="dedicate", description="Add or clear a dedication on the now-playing card")
    @app_commands.describe(message="A short dedication (leave empty to clear it)")
    @app_commands.guild_only()
    async def dedicate(self, interaction: discord.Interaction, message: app_commands.Range[str, 1, 180] | None = None) -> None:
        member, _ = self._voice(interaction)
        player = self.bot.registry.get(interaction.guild_id or 0)
        if player is None or player.current is None:
            raise BotUserError("Nothing is playing right now.")
        if member.id != player.current.requester_id:
            require_dj(self.bot, self.bot.cfg, member, dj_role_id=player.dj_role_id, dj_only=player.dj_only)
        player.dedication = clean(message or "")[:180]
        player.schedule_card_update()
        response = "Dedication cleared." if not player.dedication else "Dedication added to the now-playing card."
        await reply(interaction, response, ephemeral=True)

    @app_commands.command(name="session-recap", description="Summarize the current player's recent session")
    @app_commands.guild_only()
    @app_commands.describe(show_everyone="Let everyone in this channel see the reply")
    async def session_recap(self, interaction: discord.Interaction, show_everyone: bool = False) -> None:
        guild_id = interaction.guild_id or 0
        player = self.bot.registry.get(guild_id)
        if player is None:
            await reply(interaction, "There is no active music session in this server.", ephemeral=True)
            return
        recent = player.queue.get_history(50)
        tracks = list(recent)
        if player.current is not None:
            tracks.append(player.current)
        chronological_tracks = list(reversed(recent))
        if player.current is not None:
            chronological_tracks.append(player.current)
        requesters: dict[int, int] = {}
        for item in tracks:
            if item.requester_id:
                requesters[item.requester_id] = requesters.get(item.requester_id, 0) + 1
        top = sorted(requesters.items(), key=lambda entry: (-entry[1], entry[0]))[:3]
        top_text = ", ".join(f"<@{uid}> ({count})" for uid, count in top) or "No requester data"
        estimated_ms = sum(max(0, item.duration_ms) for item in tracks if not item.is_stream)
        recent_titles = [
            f"- {discord.utils.escape_mentions(discord.utils.escape_markdown(truncate(item.title, 65)))}"
            for item in chronological_tracks[-5:]
        ]
        lines = [
            "### Listening Session Recap",
            f"**Player uptime:** `{format_uptime(player.age())}`",
            f"**Tracks represented:** `{len(tracks)}` (up to 50 recent completed plus current)",
            f"**Estimated track time:** `{format_duration(estimated_ms)}`",
            f"**Top requesters:** {top_text}",
            "",
            "**Recent tracks**",
            *(recent_titles if recent_titles else ["No tracks played yet."]),
        ]
        view = BaseCardView(timeout=90, author_id=interaction.user.id, guild_id=guild_id, kind="session_recap")
        view.add_item(create_card_container(TextDisplay("\n".join(lines))))
        await reply_card(interaction, view, ephemeral=not show_everyone)

    @app_commands.command(name="track-note", description="Save or view your private note for the current track")
    @app_commands.describe(note="Your private note (leave empty to view it)", clear="Remove your note for this track")
    @app_commands.guild_only()
    async def track_note(
        self,
        interaction: discord.Interaction,
        note: app_commands.Range[str, 1, 240] | None = None,
        clear: bool = False,
    ) -> None:
        member, _ = self._voice(interaction)
        player = self.bot.registry.get(interaction.guild_id or 0)
        if player is None or player.current is None:
            raise BotUserError("Nothing is playing right now.")
        current = player.current
        identity = current.uri or f"{current.artist.casefold()}:{current.title.casefold()}"
        key = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        if not await safe_defer(interaction, ephemeral=True):
            return
        if clear and note is not None:
            await reply(interaction, "Choose either a note or clear, not both.", ephemeral=True)
            return
        if clear:
            removed = await self.bot.storage.delete_track_note(member.id, key)
            await reply(
                interaction,
                "Your note for this track was removed." if removed else "You had no note saved for this track.",
                ephemeral=True,
            )
            return
        if note is not None:
            try:
                await self.bot.storage.set_track_note(member.id, key, clean(current.title)[:200], clean(note)[:240])
            except StorageError as exc:
                await reply(interaction, str(exc), ephemeral=True)
                return
            safe_title = discord.utils.escape_markdown(truncate(current.title))
            await reply(interaction, f"Saved your private note for **{safe_title}**.", ephemeral=True)
            return
        text = await self.bot.storage.get_track_note(member.id, key)
        if text:
            safe_title = discord.utils.escape_markdown(truncate(current.title))
            safe_note = discord.utils.escape_mentions(discord.utils.escape_markdown(text))
            await reply(interaction, f"Your note for **{safe_title}**: {safe_note}", ephemeral=True)
        else:
            await reply(interaction, "You have no note saved for this track.", ephemeral=True)

    @app_commands.command(name="my-track-notes", description="List your private notes for saved tracks")
    @app_commands.guild_only()
    async def my_track_notes(self, interaction: discord.Interaction) -> None:
        if not await safe_defer(interaction, ephemeral=True):
            return
        notes = await self.bot.storage.list_track_notes(interaction.user.id, limit=200)
        page_size = 10
        page_count = max(1, (len(notes) + page_size - 1) // page_size)

        def notes_page(page_number: int) -> PaginatedPage:
            page_number = min(max(1, page_number), page_count)
            start = (page_number - 1) * page_size
            page_notes = notes[start : start + page_size]
            items = [
                f"**{discord.utils.escape_mentions(discord.utils.escape_markdown(truncate(title, 60)))}** - "
                f"{discord.utils.escape_mentions(discord.utils.escape_markdown(truncate(note, 120)))}"
                for _, title, note in page_notes
            ]
            return PaginatedPage(
                title="**Your Private Track Notes**",
                items=items,
                current_page=page_number,
                total_pages=page_count,
                empty_message="No track notes saved yet. Use `/track-note` while a song is playing.",
            )

        view = PaginatedView(
            items_provider=notes_page,
            author_id=interaction.user.id,
            guild_id=interaction.guild_id or 0,
            kind="track_notes",
        )
        await view.render(1)
        await reply_card(interaction, view, ephemeral=True)

    @app_commands.command(name="last-heard", description="Find when you last listened to a track")
    @app_commands.describe(
        show_everyone="Let everyone in this channel see the reply",
        query="Track title or artist to search in your listening history",
    )
    @app_commands.guild_only()
    async def last_heard(
        self,
        interaction: discord.Interaction,
        query: app_commands.Range[str, 1, 100],
        show_everyone: bool = False,
    ) -> None:
        if not await safe_defer(interaction, ephemeral=not show_everyone):
            return
        history = await self.bot.storage.get_user_play_history(interaction.user.id, limit=50)
        needle = clean(query).casefold()
        match = next((entry for entry in history if needle in f"{entry.title} {entry.artist}".casefold()), None)
        if match is None:
            await reply(interaction, "No matching track was found in your recent listening history.", ephemeral=not show_everyone)
            return
        timestamp = datetime.fromtimestamp(match.played_at, tz=UTC).strftime("%Y-%m-%d %H:%M UTC")
        safe_title = discord.utils.escape_markdown(truncate(match.title))
        safe_artist = discord.utils.escape_markdown(truncate(match.artist))
        artist = f" by **{safe_artist}**" if match.artist else ""
        who = f"<@{interaction.user.id}>" if show_everyone else "You"
        whose = "their" if show_everyone else "your"
        result = f"{who} last heard **{safe_title}**{artist} on `{timestamp}`. "
        result += f"This searches {whose} personal history across servers."
        await reply(
            interaction,
            result,
            ephemeral=not show_everyone,
        )

    @app_commands.command(name="compare-taste", description="Compare your top artists with another listener")
    @app_commands.describe(show_everyone="Let everyone in this channel see the reply", user="The listener to compare with")
    @app_commands.guild_only()
    async def compare_taste(self, interaction: discord.Interaction, user: discord.User, show_everyone: bool = False) -> None:
        if user.id == interaction.user.id:
            await reply(interaction, "Choose another user to compare listening tastes.", ephemeral=True)
            return
        if not await safe_defer(interaction, ephemeral=not show_everyone):
            return
        mine, theirs = await asyncio.gather(
            self.bot.storage.get_user_listening_stats(interaction.user.id),
            self.bot.storage.get_user_listening_stats(user.id),
        )
        their_artists = {artist.casefold() for artist, _ in theirs["artists"]}
        shared = [(artist, count) for artist, count in mine["artists"] if artist.casefold() in their_artists]
        who = f"<@{interaction.user.id}>" if show_everyone else "You"
        whose = "their" if show_everyone else "your"
        lines = ["### Taste Overlap", f"{who} and <@{user.id}> share **{len(shared)}** top artists.", ""]
        lines.extend(
            f"- **{discord.utils.escape_mentions(discord.utils.escape_markdown(truncate(artist, 60)))}**"
            f" ({count} of {whose} plays)"
            for artist, count in shared[:8]
        )
        if not shared:
            lines.append("No shared top artists yet. Keep listening and check again later.")
        view = BaseCardView(timeout=90, author_id=interaction.user.id, guild_id=interaction.guild_id or 0, kind="taste_compare")
        view.add_item(create_card_container(TextDisplay("\n".join(lines))))
        await reply_card(interaction, view, ephemeral=not show_everyone)

    def _voice(
        self, interaction: discord.Interaction, *, allow_other_channel: bool = False
    ) -> tuple[discord.Member, discord.VoiceChannel | discord.StageChannel]:
        member = guild_member(interaction)
        channel = user_voice_channel(interaction)
        if isinstance(channel, discord.StageChannel):
            raise StageUnsupported()
        if not allow_other_channel:
            player = self.bot.registry.get(interaction.guild_id or 0)
            if (
                player
                and player.voice_channel_id != channel.id
                and self.bot.backend.voice_connected(interaction.guild_id or 0, player.voice_channel_id)
            ):
                raise WrongChannel(channel_id=player.voice_channel_id)
        check_bot_channel_permissions(interaction, voice_channel=channel)
        return member, channel

    @app_commands.command(name="playrandom", description="Play a random track from favorites or bot history")
    @app_commands.describe(
        source="Choose favorites or your recent history",
        continuous="Keep playing random tracks after the queue ends",
        join_time="Optional time to join and play (e.g. 08:00 AM, 08:00 PM, 20:00, or 15m)",
    )
    @app_commands.choices(
        source=[
            app_commands.Choice(name="Your recent history", value="history"),
            app_commands.Choice(name="Your favorites", value="favorites"),
        ]
    )
    @app_commands.guild_only()
    @music_channel_only()
    async def playrandom(
        self,
        interaction: discord.Interaction,
        source: str = "history",
        continuous: bool = True,
        join_time: app_commands.Range[str, 1, 32] | None = None,
    ) -> None:
        parsed_time = parse_join_time(join_time) if join_time is not None else None
        member, channel = self._voice(interaction, allow_other_channel=parsed_time is not None)
        await safe_defer(interaction)
        tracks = (
            await self.bot.storage.get_favorites(member.id)
            if source == "favorites"
            else await self.bot.storage.get_recent_bot_history_tracks(member.id, 200)
        )
        if not tracks:
            message = (
                "Your favorites are empty. Add tracks with `/favorites add` first."
                if source == "favorites"
                else "There is no recent play history to select from yet."
            )
            await interaction.followup.send(message, ephemeral=True)
            return
        stored = random.choice(tracks)
        avatar = extract_user_avatar_url(member)
        if parse_spotify_url(stored.uri):
            item = QueueItem.from_spotify(stored, member.id, requester_avatar_url=avatar)
        else:
            item = QueueItem(
                None,
                stored.title,
                stored.duration_ms,
                member.id,
                artist=stored.artist,
                uri=stored.uri,
                query=stored.uri or f"ytsearch:{stored.artist} - {stored.title}",
                requester_avatar_url=avatar,
            )
        if parsed_time is not None:
            scheduler = getattr(self.bot, "scheduled_play", None)
            if scheduler is None:
                raise BotUserError(messages.scheduled_unavailable())
            entry = scheduler.schedule(
                guild_id=interaction.guild_id or 0,
                voice_channel_id=channel.id,
                text_channel_id=interaction.channel_id or 0,
                requester_id=member.id,
                requester_avatar_url=avatar,
                action="playrandom",
                items=[item],
                parsed_time=parsed_time,
                continuous_random=continuous,
                random_source=source,
            )
            headline = messages.scheduled_play_created(stored.title, entry.label, entry.schedule_id)
            await interaction.followup.send(
                f"{headline}\nStarts <t:{parsed_time.unix_ts}:R> (<t:{parsed_time.unix_ts}:t>)",
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        player = await self.bot.registry.get_or_create(interaction.guild_id or 0, channel.id, interaction.channel_id or 0)
        await player.enqueue([item])
        player.set_random_play(continuous, source=source, user_id=member.id)
        suffix = " Random mode will keep playing." if continuous else " Random mode is off."
        await interaction.followup.send(
            f"Queued random track **{discord.utils.escape_markdown(truncate(stored.title))}**.{suffix}",
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @playrandom.autocomplete("join_time")
    async def playrandom_join_time_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        try:
            return build_join_time_choices(current)
        except Exception:
            return []

    @app_commands.command(name="profile", description="View your music library profile")
    @app_commands.guild_only()
    @app_commands.describe(show_everyone="Let everyone in this channel see the reply")
    async def profile(
        self,
        interaction: discord.Interaction,
        member: discord.Member | None = None,
        show_everyone: bool = False,
    ) -> None:
        target = member or interaction.user
        await safe_defer(interaction, ephemeral=not show_everyone)
        favorites = await self.bot.storage.get_favorites(target.id)
        playlists = await self.bot.storage.list_playlists(target.id)
        history = await self.bot.storage.get_user_play_history(target.id, limit=5)
        try:
            avatar = await asyncio.wait_for(target.display_avatar.with_size(128).read(), timeout=1.0)
        except (TimeoutError, discord.HTTPException, OSError):
            avatar = None
        png = await asyncio.to_thread(
            render_profile,
            display_name=target.display_name,
            favorite_count=len(favorites),
            playlist_count=len(playlists),
            recent_tracks=[x.title for x in history],
            avatar=avatar,
        )
        await interaction.followup.send(
            file=discord.File(io.BytesIO(png), filename="profile.png"),
            ephemeral=not show_everyone,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @app_commands.command(name="stats", description="View your personal listening statistics")
    @app_commands.describe(show_everyone="Let everyone in this channel see the reply", user="View another user's listening stats")
    async def stats(
        self,
        interaction: discord.Interaction,
        user: discord.User | None = None,
        show_everyone: bool = False,
    ) -> None:
        target = user or interaction.user
        if not await safe_defer(interaction, ephemeral=not show_everyone):
            return
        stats = await self.bot.storage.get_user_listening_stats(target.id)
        try:
            avatar = await asyncio.wait_for(target.display_avatar.with_size(128).read(), timeout=1.0)
        except (TimeoutError, discord.HTTPException, OSError):
            avatar = None
        png = await asyncio.to_thread(
            render_stats,
            display_name=target.display_name,
            total_listening_ms=stats["total_listening_ms"],
            total_tracks_played=stats["total_tracks_played"],
            artists=stats["artists"],
            tracks=stats["tracks"],
            avatar=avatar,
        )
        await interaction.followup.send(
            file=discord.File(io.BytesIO(png), filename="stats.png"),
            ephemeral=not show_everyone,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    mewsic = app_commands.Group(name="mewsic", description="Import and export Mewsic playlist files")

    @mewsic.command(name="export", description="Export a saved playlist as Mewsic JSON")
    @app_commands.describe(source="Export a saved playlist or the current server queue", playlist="Your playlist name")
    @app_commands.choices(
        source=[
            app_commands.Choice(name="Saved playlist", value="playlist"),
            app_commands.Choice(name="Current queue", value="queue"),
        ]
    )
    async def mewsic_export(self, interaction: discord.Interaction, source: str, playlist: str | None = None) -> None:
        await safe_defer(interaction, ephemeral=True)
        export_name = playlist or "Queue Export"
        if source == "playlist":
            if not playlist:
                await interaction.followup.send("Choose a playlist name to export.", ephemeral=True)
                return
            tracks = await self.bot.storage.get_playlist_tracks(interaction.user.id, playlist)
        else:
            if not interaction.guild_id:
                await interaction.followup.send("Queue export is only available in a server.", ephemeral=True)
                return
            player = self.bot.registry.get(interaction.guild_id)
            if not player:
                tracks = []
            else:
                queue_items = ([player.current] if player.current else []) + list(player.queue)
                tracks = [StoredTrack(uri=i.uri, title=i.title, artist=i.artist, duration_ms=i.duration_ms) for i in queue_items]
                export_name = "Queue Export"
        if not tracks:
            await interaction.followup.send("There are no tracks to export.", ephemeral=True)
            return
        data = _mewsic(tracks[:MAX_IMPORT_TRACKS], export_name)
        filename = re.sub(r"[^A-Za-z0-9_-]", "_", export_name)[:60] or "playlist"
        await interaction.followup.send(
            "Playlist exported.", file=discord.File(io.BytesIO(data), filename=f"{filename}.mewsic.json"), ephemeral=True
        )

    async def _import(
        self,
        interaction: discord.Interaction,
        file: discord.Attachment,
        play: bool,
        *,
        parsed_time: ParsedJoinTime | None = None,
    ) -> None:
        if file.size > MAX_IMPORT_BYTES:
            await reply(interaction, "Mewsic files must be 5 MB or smaller.", ephemeral=True)
            return
        voice = self._voice(interaction, allow_other_channel=parsed_time is not None) if play else None
        await safe_defer(interaction, ephemeral=True)
        unfinished: str | None = None
        try:
            name, tracks = _parse_mewsic(await file.read())
            if voice is not None:
                member, channel = voice
                avatar_url = extract_user_avatar_url(member)
                items = [
                    QueueItem(
                        None,
                        t.title,
                        t.duration_ms,
                        member.id,
                        artist=t.artist,
                        # Leave uri blank so the lazy-resolution path in guild_player
                        # falls through to `query` instead of loading the stored URI
                        # directly.  That way LavalinkService.load() uses whatever
                        # DEFAULT_SEARCH_SOURCE is configured in .env (e.g. ytmsearch).
                        uri="",
                        query=(f"{t.artist} - {t.title}" if t.artist else t.title),
                        requester_avatar_url=avatar_url,
                    )
                    for t in tracks
                ]
                guild_id = interaction.guild_id or 0
                if parsed_time is not None:
                    scheduler = getattr(self.bot, "scheduled_play", None)
                    if scheduler is None:
                        raise BotUserError(messages.scheduled_unavailable())
                    entry = scheduler.schedule(
                        guild_id=guild_id,
                        voice_channel_id=channel.id,
                        text_channel_id=interaction.channel_id or 0,
                        requester_id=member.id,
                        requester_avatar_url=avatar_url,
                        action="mewsic_play",
                        items=items,
                        parsed_time=parsed_time,
                        collection_name=name,
                    )
                    headline = messages.scheduled_collection_created(name, len(entry.tracks), entry.label, entry.schedule_id)
                    await interaction.followup.send(
                        f"{headline}\nStarts <t:{parsed_time.unix_ts}:R> (<t:{parsed_time.unix_ts}:t>)",
                        ephemeral=True,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                    return
                player = await self.bot.registry.get_or_create(guild_id, channel.id, interaction.channel_id or 0)
                result = await player.enqueue(items)
                safe_name = discord.utils.escape_markdown(name)
                await interaction.followup.send(f"Queued {result.added} tracks from **{safe_name}**.", ephemeral=True)
                return
            created_name = name
            for suffix in range(2, 100):
                try:
                    await self.bot.storage.create_playlist(interaction.user.id, created_name, self.bot.cfg.max_playlists_per_user)
                    break
                except Exception as exc:
                    if "already exists" not in str(exc):
                        raise
                    created_name = f"{name[:70]} ({suffix})"
            else:
                raise ValueError("Could not choose an unused playlist name.")
            unfinished = created_name
            added = 0
            track_limit = self.bot.cfg.max_tracks_per_playlist
            import_tracks = tracks[:track_limit] if track_limit > 0 else tracks
            for track in import_tracks:
                await self.bot.storage.add_playlist_track(
                    interaction.user.id, created_name, track, self.bot.cfg.max_tracks_per_playlist
                )
                added += 1
            unfinished = None
            safe_name = discord.utils.escape_markdown(created_name)
            await interaction.followup.send(f"Imported {added} tracks into **{safe_name}**.", ephemeral=True)
        except ValueError as exc:
            await interaction.followup.send(str(exc)[:500], ephemeral=True)
        except StorageUnavailable:
            await interaction.followup.send(messages.storage_unavailable(), ephemeral=True)
        except StorageError as exc:
            await interaction.followup.send(str(exc)[:500], ephemeral=True)
        except BotUserError as exc:
            await interaction.followup.send(exc.message, ephemeral=True)
        except discord.HTTPException as exc:
            log.warning("Mewsic import hit a Discord error (status %s)", exc.status)
            await interaction.followup.send("Discord couldn't process that file. Try again.", ephemeral=True)
        except Exception as exc:
            log.warning("Mewsic import failed: %s", type(exc).__name__)
            await interaction.followup.send(
                "Import failed. Check that the file is valid and your playlist storage is available.", ephemeral=True
            )
        finally:
            if unfinished is not None:
                try:
                    await self.bot.storage.delete_playlist(interaction.user.id, unfinished)
                except StorageError as exc:
                    log.warning("Could not remove a partly imported playlist: %s", type(exc).__name__)

    @mewsic.command(name="import", description="Import a Mewsic JSON file into your playlists")
    async def mewsic_import(self, interaction: discord.Interaction, file: discord.Attachment) -> None:
        await self._import(interaction, file, False)

    @mewsic.command(name="play", description="Queue tracks from a Mewsic JSON file")
    @app_commands.describe(join_time="Optional time to join and play (e.g. 08:00 AM, 08:00 PM, 20:00, or 15m)")
    @app_commands.guild_only()
    @music_channel_only()
    async def mewsic_play(
        self,
        interaction: discord.Interaction,
        file: discord.Attachment,
        join_time: app_commands.Range[str, 1, 32] | None = None,
    ) -> None:
        parsed_time = parse_join_time(join_time) if join_time is not None else None
        await self._import(interaction, file, True, parsed_time=parsed_time)

    @mewsic_play.autocomplete("join_time")
    async def mewsic_play_join_time_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        try:
            return build_join_time_choices(current)
        except Exception:
            return []

    @app_commands.command(name="karaoke", description="Show timed lyrics for the current track")
    @app_commands.guild_only()
    @music_channel_only()
    async def karaoke(self, interaction: discord.Interaction) -> None:
        member, _ = self._voice(interaction)
        guild_id = interaction.guild_id or 0
        player = self.bot.registry.get(guild_id)
        if player is None:
            await reply(interaction, "Start playback before enabling karaoke.", ephemeral=True)
            return
        require_dj(
            self.bot,
            self.bot.cfg,
            member,
            dj_role_id=getattr(player, "dj_role_id", 0),
            dj_only=getattr(player, "dj_only", False),
        )
        await safe_defer(interaction)
        active = self._karaoke.pop(guild_id, None)
        if active is not None:
            message, task = active
            task.cancel()
            try:
                await message.delete()
            except discord.HTTPException as exc:
                log.debug("guild=%s karaoke message cleanup failed: %s", guild_id, type(exc).__name__)
            await interaction.followup.send("Karaoke mode disabled.", ephemeral=True)
            return
        current = getattr(player, "current", None)
        encoded = getattr(getattr(current, "track", None), "track", None)
        if current is None or not encoded:
            await interaction.followup.send("There is no playable track.", ephemeral=True)
            return
        node_manager = getattr(self.bot.lavalink, "node_manager", None)
        node = node_manager.find_ideal_node() if node_manager else None
        if node is None:
            await interaction.followup.send("The audio server is unavailable.", ephemeral=True)
            return
        try:
            timed = await self._fetch_timed_lyrics(node, encoded)
            if not timed:
                await interaction.followup.send("No timed lyrics found for the current track.", ephemeral=True)
                return
            channel = interaction.channel
            if not isinstance(channel, discord.abc.Messageable):
                await interaction.followup.send("Karaoke needs a message channel.", ephemeral=True)
                return
            heading = discord.utils.escape_markdown(truncate(current.title, 40))
            message = await channel.send(
                f"**Live Karaoke - {heading}**\n{discord.utils.escape_mentions(timed[0][1])}",
                allowed_mentions=discord.AllowedMentions.none(),
            )
            karaoke_task = self.bot.supervisor.spawn(
                self._run_karaoke(guild_id, player, current, message, timed), name=f"karaoke-{guild_id}"
            )
            if karaoke_task is None:
                try:
                    await message.delete()
                except discord.HTTPException as exc:
                    log.debug("guild=%s karaoke message cleanup failed: %s", guild_id, type(exc).__name__)
                await interaction.followup.send("Karaoke is unavailable right now.", ephemeral=True)
                return
            self._karaoke[guild_id] = (message, karaoke_task)
            await interaction.followup.send("Live karaoke enabled.", ephemeral=True)
        except Exception as exc:
            log.warning("guild=%s karaoke failed: %s", guild_id, type(exc).__name__)
            await interaction.followup.send("Karaoke could not retrieve timed lyrics.", ephemeral=True)

    @staticmethod
    async def _fetch_timed_lyrics(node: Any, encoded: str) -> list[tuple[int, str]]:
        data = await node.request("GET", "lyrics", params={"track": encoded, "skipTrackSource": "true"})
        raw_lines = data.get("lines", []) if isinstance(data, dict) else []
        timed: list[tuple[int, str]] = []
        for line in raw_lines:
            if not isinstance(line, dict) or not line.get("line"):
                continue
            try:
                timestamp = int(line.get("timestamp", -1))
            except (TypeError, ValueError, OverflowError):
                continue
            if timestamp >= 0:
                timed.append((timestamp, str(line["line"])))
        timed.sort()
        return timed

    async def _run_karaoke(
        self, guild_id: int, player: GuildPlayer, current: Any, message: discord.Message, lines: list[tuple[int, str]]
    ) -> None:
        index = -1
        shown_item = current
        waiting_shown = False
        try:
            while True:
                if self.bot.registry.get(guild_id) is not player or player.destroyed:
                    break
                current = player.current
                if current is None:
                    if not waiting_shown:
                        await message.edit(content="**Live Karaoke**\nWaiting for the next track...")
                        waiting_shown = True
                    await asyncio.sleep(5)
                    continue
                if current is not shown_item:
                    waiting_shown = False
                    shown_item = current
                    index = -1
                    encoded = getattr(getattr(current, "track", None), "track", None)
                    node_manager = getattr(self.bot.lavalink, "node_manager", None)
                    node = node_manager.find_ideal_node() if node_manager else None
                    lines = await self._fetch_timed_lyrics(node, encoded) if node and encoded else []
                    if not lines:
                        safe_title = discord.utils.escape_markdown(truncate(current.title))
                        await message.edit(content=f"**Live Karaoke - {safe_title}**\nNo timed lyrics found.")
                        await asyncio.sleep(5)
                        continue
                position = int(getattr(player.audio, "position", 0) or 0)
                active = max((i for i, (stamp, _) in enumerate(lines) if stamp <= position), default=0)
                if active != index:
                    index = active
                    snippets = lines[max(0, index - 1) : min(len(lines), index + 3)]
                    body = "\n".join(
                        ("**" if i == index else "") + discord.utils.escape_mentions(line) + ("**" if i == index else "")
                        for i, (_, line) in enumerate(snippets, start=max(0, index - 1))
                    )
                    safe_title = discord.utils.escape_markdown(truncate(current.title))
                    await message.edit(content=f"**Live Karaoke - {safe_title}**\n{body}")
                await asyncio.sleep(5)
        except asyncio.CancelledError:
            raise
        except discord.HTTPException as exc:
            log.debug("guild=%s karaoke message update failed: %s", guild_id, type(exc).__name__)
        finally:
            entry = self._karaoke.get(guild_id)
            if entry is not None and entry[0] is message:
                self._karaoke.pop(guild_id, None)
            try:
                await message.delete()
            except discord.HTTPException as exc:
                log.debug("guild=%s karaoke message cleanup failed: %s", guild_id, type(exc).__name__)


async def setup(bot: MusicBot) -> None:
    await bot.add_cog(Features(bot))
