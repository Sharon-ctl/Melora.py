"""Music slash commands. All commands are guild-only."""
from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands

from cogs.base import PlayerCog
from core.lavalink_service import URL_RE, LoadOutcome
from core.queue import QueueItem, extract_user_avatar_url, validate_track
from core.scheduled_play import ParsedJoinTime, ScheduledPlayManager, build_join_time_choices, parse_join_time
from core.spotify import parse_spotify_url
from utils import messages
from utils.autocomplete import (
    format_history_choice_name,
    format_history_choice_value,
    format_search_choice_name,
)
from utils.cache import CooldownTracker, TTLCache
from utils.checks import check_bot_channel_permissions, guild_member, is_privileged, require_dj, user_voice_channel
from utils.components_v2 import (
    ActionRow,
    BaseCardView,
    Button,
    PaginatedPage,
    PaginatedView,
    TextDisplay,
    create_card_container,
    reply_card,
    secondary_button,
)
from utils.errors import (
    BotUserError,
    LoadFailed,
    NoMatches,
    NotInVoice,
    StageUnsupported,
    TrackTooLong,
    WrongChannel,
)
from utils.interaction import reply, safe_defer
from utils.text import clean, format_duration, parse_time_string, truncate

if TYPE_CHECKING:
    from main import MusicBot

log = logging.getLogger(__name__)

AUTOCOMPLETE_TIMEOUT = 2.0


class SearchView(BaseCardView):
    """Components V2 search selection card with up to 5 buttons."""

    def __init__(
        self,
        requester_id: int,
        tracks: list[Any],
        cog: Music,
        guild_id: int,
        voice_channel_id: int,
        text_channel_id: int,
        parsed_join_time: ParsedJoinTime | None = None,
    ) -> None:
        super().__init__(timeout=60.0, author_id=requester_id, guild_id=guild_id, kind="search")
        self.tracks = tracks
        self.cog = cog
        self.guild_id = guild_id
        self.voice_channel_id = voice_channel_id
        self.text_channel_id = text_channel_id
        self.parsed_join_time = parsed_join_time
        self.picked = False

        lines = ["### Search Results", ""]
        for idx, t in enumerate(tracks, 1):
            dur = format_duration(int(getattr(t, "duration", 0) or 0))
            lines.append(f"**{idx}.** {discord.utils.escape_markdown(truncate(getattr(t, 'title', 'Unknown'), 50))} [{dur}]")
        lines.append("")
        lines.append("Click a button below to choose a track.")

        text_disp: TextDisplay[Any] = TextDisplay("\n".join(lines))
        buttons: list[Button[Any]] = []
        for idx in range(1, len(tracks) + 1):
            btn = secondary_button(str(idx))
            btn.callback = self._make_callback(idx - 1)
            buttons.append(btn)

        row = ActionRow(*buttons)
        container = create_card_container(text_disp, row)
        self.add_item(container)

    def release_references(self) -> None:
        super().release_references()
        self.cog = None  # type: ignore
        self.tracks = []

    def _make_callback(self, track_idx: int) -> Any:
        async def callback(interaction: discord.Interaction) -> None:
            if interaction.user.id != self.author_id:
                await interaction.response.send_message(messages.not_your_menu(), ephemeral=True)
                return
            if self.picked:
                await interaction.response.send_message(messages.track_already_chosen(), ephemeral=True)
                return
            self.picked = True
            chosen_track = self.tracks[track_idx] if track_idx < len(self.tracks) else None
            cog = self.cog
            if not interaction.response.is_done():
                await interaction.response.defer()
            await self.disable_and_stop()

            if chosen_track is not None and cog is not None:
                avatar_url = extract_user_avatar_url(interaction.user)
                item = QueueItem.from_track(
                    chosen_track, self.author_id or 0, requester_avatar_url=avatar_url
                )
                if self.parsed_join_time is not None:
                    try:
                        entry = cog._schedule_items(
                            guild_id=self.guild_id,
                            voice_channel_id=self.voice_channel_id,
                            text_channel_id=self.text_channel_id,
                            requester_id=self.author_id or 0,
                            requester_avatar_url=avatar_url,
                            action="play",
                            items=[item],
                            parsed_time=self.parsed_join_time,
                        )
                    except BotUserError as exc:
                        await interaction.followup.send(
                            exc.message, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
                        )
                        return
                    confirm = (
                        f"{messages.scheduled_play_created(item.title, entry.label, entry.schedule_id)}\n"
                        f"Starts <t:{self.parsed_join_time.unix_ts}:R> (<t:{self.parsed_join_time.unix_ts}:T>)"
                    )
                    await interaction.followup.send(confirm, allowed_mentions=discord.AllowedMentions.none())
                    return
                player = await cog.bot.registry.get_or_create(self.guild_id, self.voice_channel_id, self.text_channel_id)
                await player.enqueue([item])
                cog._record_user_history(self.author_id or 0, [item])
                await interaction.followup.send(messages.single_track_added(truncate(item.title)))

        return callback


class Music(PlayerCog):
    def __init__(self, bot: MusicBot) -> None:
        super().__init__(bot)
        self._search_cache: TTLCache[str, list[app_commands.Choice[str]]] = TTLCache(max_size=1000, ttl=300.0)
        self._search_rate_limit = CooldownTracker(1.0, max_size=2048)

    # ------------------------------------------------------------------ helpers

    async def _load_query_items(
        self, query: str, user_id: int, guild_id: int, requester_avatar_url: str | None = None
    ) -> tuple[list[QueueItem], int, str | None, int | None]:
        """Resolve a query into queue items, supporting Spotify URLs and standard search.

        Returns (items, skipped_count, collection_name, total_in_collection).
        """
        spotify_info = parse_spotify_url(query)
        if spotify_info is not None:
            if not self.bot.cfg.spotify_enabled:
                raise BotUserError(messages.spotify_disabled())
            kind, spotify_id = spotify_info
            cfg = self.bot.cfg
            if kind == "track":
                track = await self.bot.spotify.get_track(spotify_id)
                if track is None:
                    raise NoMatches(messages.spotify_track_not_found())
                if cfg.max_track_seconds > 0 and track.duration_ms and track.duration_ms // 1000 > cfg.max_track_seconds:
                    raise TrackTooLong()
                return [QueueItem.from_spotify(track, user_id, requester_avatar_url=requester_avatar_url)], 0, None, None

            if kind == "album":
                album = await self.bot.spotify.get_album(spotify_id)
                if album is None or not album.tracks:
                    raise NoMatches(messages.spotify_album_not_found())
                chosen = album.tracks[: cfg.max_playlist_tracks] if cfg.max_playlist_tracks > 0 else album.tracks
                skipped = album.total_tracks - len(chosen)
                items: list[QueueItem] = []
                for t in chosen:
                    if cfg.max_track_seconds > 0 and t.duration_ms and t.duration_ms // 1000 > cfg.max_track_seconds:
                        skipped += 1
                        continue
                    items.append(QueueItem.from_spotify(t, user_id, requester_avatar_url=requester_avatar_url))
                if not items:
                    raise TrackTooLong(messages.collection_all_tracks_too_long("album"))
                return items, skipped, album.title, album.total_tracks

            if kind == "playlist":
                playlist = await self.bot.spotify.get_playlist(spotify_id)
                if playlist is None or not playlist.tracks:
                    raise NoMatches(messages.spotify_playlist_not_found())
                chosen = playlist.tracks[: cfg.max_playlist_tracks] if cfg.max_playlist_tracks > 0 else playlist.tracks
                skipped = playlist.total_tracks - len(chosen)
                items = []
                for t in chosen:
                    if cfg.max_track_seconds > 0 and t.duration_ms and t.duration_ms // 1000 > cfg.max_track_seconds:
                        skipped += 1
                        continue
                    items.append(QueueItem.from_spotify(t, user_id, requester_avatar_url=requester_avatar_url))
                if not items:
                    raise TrackTooLong(messages.collection_all_tracks_too_long("playlist"))
                return items, skipped, playlist.title, playlist.total_tracks

        outcome = await self.bot.loader.load(guild_id, query)
        items, skipped = self._build_items(outcome, user_id, requester_avatar_url=requester_avatar_url)
        collection_name = outcome.playlist_name if outcome.kind == "playlist" else None
        total_tracks = len(outcome.tracks) if outcome.kind == "playlist" else None
        return items, skipped, collection_name, total_tracks

    def _build_items(
        self, outcome: LoadOutcome, user_id: int, requester_avatar_url: str | None = None
    ) -> tuple[list[QueueItem], int]:
        """Turn a load result into queue items. Returns (items, skipped_count)."""
        cfg = self.bot.cfg
        if outcome.kind != "playlist":
            track = outcome.tracks[0]
            validate_track(track, cfg.max_track_seconds)
            item = QueueItem.from_track(
                track,
                user_id,
                query=outcome.query,
                fallback_used=outcome.used_fallback,
                requester_avatar_url=requester_avatar_url,
            )
            return [item], 0
        chosen = outcome.tracks[: cfg.max_playlist_tracks] if cfg.max_playlist_tracks > 0 else outcome.tracks
        skipped = len(outcome.tracks) - len(chosen)
        items: list[QueueItem] = []
        for track in chosen:
            try:
                validate_track(track, cfg.max_track_seconds)
            except TrackTooLong:
                skipped += 1
                continue
            items.append(QueueItem.from_track(track, user_id, requester_avatar_url=requester_avatar_url))
        if not items:
            raise TrackTooLong(messages.collection_all_tracks_too_long("playlist"))
        return items, skipped

    def _get_scheduler(self) -> ScheduledPlayManager:
        scheduler = getattr(self.bot, "scheduled_play", None)
        if scheduler is None:
            raise BotUserError(messages.scheduled_unavailable())
        return scheduler

    def _schedule_items(
        self,
        *,
        guild_id: int,
        voice_channel_id: int,
        text_channel_id: int,
        requester_id: int,
        requester_avatar_url: str | None,
        action: str,
        items: list[QueueItem],
        parsed_time: ParsedJoinTime,
        insert_position: int = 1,
        collection_name: str | None = None,
    ) -> Any:
        scheduler = self._get_scheduler()
        return scheduler.schedule(
            guild_id=guild_id,
            voice_channel_id=voice_channel_id,
            text_channel_id=text_channel_id,
            requester_id=requester_id,
            requester_avatar_url=requester_avatar_url,
            action=action,
            items=items,
            parsed_time=parsed_time,
            insert_position=insert_position,
            collection_name=collection_name,
        )

    async def _resolve_voice_channel(
        self, interaction: discord.Interaction, *, allow_other_channel: bool = False
    ) -> tuple[discord.Member, discord.VoiceChannel | discord.StageChannel]:
        member = guild_member(interaction)
        guild = interaction.guild
        assert guild is not None
        channel = user_voice_channel(interaction)
        if isinstance(channel, discord.StageChannel):
            raise StageUnsupported()
        if not allow_other_channel:
            existing = self.bot.registry.get(guild.id)
            if (
                existing is not None
                and existing.voice_channel_id != channel.id
                and self.bot.backend.voice_connected(guild.id, existing.voice_channel_id)
            ):
                raise WrongChannel(channel_id=existing.voice_channel_id)
        check_bot_channel_permissions(interaction, voice_channel=channel)
        return member, channel

    # --------------------------------------------------------------------- play

    @app_commands.command(name="play", description="Play a link or search for a song")
    @app_commands.describe(
        query="A link or search text",
        join_time="Optional time to join and play (e.g. 08:00 AM, 11:45:30, or 15m)",
    )
    @app_commands.guild_only()
    async def play(
        self,
        interaction: discord.Interaction,
        query: app_commands.Range[str, 1, 200],
        join_time: app_commands.Range[str, 1, 32] | None = None,
    ) -> None:
        parsed_time = parse_join_time(join_time) if join_time is not None else None
        member, channel = await self._resolve_voice_channel(interaction, allow_other_channel=parsed_time is not None)
        if not await safe_defer(interaction):
            return

        guild_id = interaction.guild_id or 0
        avatar_url = extract_user_avatar_url(member)

        if parsed_time is not None:
            items, _skipped, coll_name, _coll_total = await self._load_query_items(
                query, member.id, guild_id, requester_avatar_url=avatar_url
            )
            entry = self._schedule_items(
                guild_id=guild_id,
                voice_channel_id=channel.id,
                text_channel_id=interaction.channel_id or 0,
                requester_id=member.id,
                requester_avatar_url=avatar_url,
                action="play",
                items=items,
                parsed_time=parsed_time,
                collection_name=coll_name,
            )
            if coll_name is not None:
                headline = messages.scheduled_collection_created(
                    truncate(coll_name, 50), len(entry.tracks), entry.label, entry.schedule_id
                )
            else:
                headline = messages.scheduled_play_created(items[0].title, entry.label, entry.schedule_id)
            await reply(interaction, f"{headline}\nStarts <t:{parsed_time.unix_ts}:R> (<t:{parsed_time.unix_ts}:T>)")
            return

        had_player = self.bot.registry.get(guild_id) is not None
        try:
            (items, skipped, coll_name, coll_total), player = await asyncio.gather(
                self._load_query_items(query, member.id, guild_id, requester_avatar_url=avatar_url),
                self.bot.registry.get_or_create(guild_id, channel.id, interaction.channel_id or 0),
            )
        except Exception:
            if not had_player:
                p = self.bot.registry.get(guild_id)
                if p is not None and p.current is None and len(p.queue) == 0:
                    await self.bot.registry.destroy(guild_id, "load_failed")
            raise

        voice = member.voice
        if voice is None or voice.channel is None or voice.channel.id != channel.id:
            raise NotInVoice()
        if player.voice_channel_id != channel.id:
            raise WrongChannel(channel_id=player.voice_channel_id)
        total_skipped = skipped
        if coll_name is not None and len(items) > 200:
            CHUNK_SIZE = 200
            first_chunk = items[:CHUNK_SIZE]
            res0 = await player.enqueue(first_chunk)
            total_added = res0.added
            total_skipped += res0.skipped
            total_reported = coll_total or (len(items) + skipped)

            # Immediately acknowledge to Discord with initial count
            initial_text = messages.collection_tracks_added(
                truncate(coll_name, 50), total_added, total_reported, total_skipped
            )
            await reply(interaction, initial_text)

            # Stream remaining chunks in the background
            self._record_user_history(member.id, items)

            async def _stream_remaining_chunks() -> None:
                nonlocal total_added, total_skipped
                for idx in range(CHUNK_SIZE, len(items), CHUNK_SIZE):
                    if player.destroyed:
                        log.info("guild=%s player destroyed mid-import of %s", guild_id, coll_name)
                        break
                    chunk = items[idx : idx + CHUNK_SIZE]
                    sub_res = await player.enqueue(chunk)
                    total_added += sub_res.added
                    total_skipped += sub_res.skipped
                    await asyncio.sleep(0)

                if total_added > res0.added:
                    final_text = messages.collection_tracks_added(
                        truncate(coll_name, 50), total_added, total_reported, total_skipped
                    )
                    try:
                        await interaction.edit_original_response(content=final_text)
                    except Exception as exc:
                        log.debug("guild=%s failed editing final import response: %s", guild_id, exc)

            player.tasks.spawn(_stream_remaining_chunks(), name=f"stream-import-{guild_id}")
        else:
            result = await player.enqueue(items)
            if not result.started and player.current is None and len(player.queue) == 0:
                raise LoadFailed(messages.playback_start_failed())
            self._record_user_history(member.id, items)
            total_skipped += result.skipped
            if coll_name is not None:
                total_reported = coll_total or (result.added + total_skipped)
                text = messages.collection_tracks_added(
                    truncate(coll_name, 50), result.added, total_reported, total_skipped
                )
            else:
                dur_str = format_duration(items[0].duration_ms) if items and items[0].duration_ms else None
                text = messages.single_track_added(items[0].title, result.position, duration_str=dur_str)
            await reply(interaction, text)

    @app_commands.command(name="insert", description="Insert a song at a given position in the queue")
    @app_commands.describe(
        query="A link or search text",
        position="1-based position in queue (default 1)",
        join_time="Optional time to join and play (e.g. 08:00 AM, 11:45:30, or 15m)",
    )
    @app_commands.guild_only()
    async def insert(
        self,
        interaction: discord.Interaction,
        query: app_commands.Range[str, 1, 200],
        position: app_commands.Range[int, 1, 100000] = 1,
        join_time: app_commands.Range[str, 1, 32] | None = None,
    ) -> None:
        parsed_time = parse_join_time(join_time) if join_time is not None else None
        member, channel = await self._resolve_voice_channel(interaction, allow_other_channel=parsed_time is not None)
        if not await safe_defer(interaction):
            return

        guild_id = interaction.guild_id or 0
        avatar_url = extract_user_avatar_url(member)
        items, _, _, _ = await self._load_query_items(query, member.id, guild_id, requester_avatar_url=avatar_url)
        if parsed_time is not None:
            entry = self._schedule_items(
                guild_id=guild_id,
                voice_channel_id=channel.id,
                text_channel_id=interaction.channel_id or 0,
                requester_id=member.id,
                requester_avatar_url=avatar_url,
                action="insert",
                items=[items[0]],
                parsed_time=parsed_time,
                insert_position=position,
            )
            headline = messages.scheduled_play_created(items[0].title, entry.label, entry.schedule_id)
            await reply(interaction, f"{headline}\nStarts <t:{parsed_time.unix_ts}:R> (<t:{parsed_time.unix_ts}:T>)")
            return
        player = await self.bot.registry.get_or_create(guild_id, channel.id, interaction.channel_id or 0)
        pos = await player.insert(items[0], position)
        self._record_user_history(member.id, [items[0]])
        if pos == 0:
            await reply(interaction, messages.now_playing(truncate(items[0].title)))
        else:
            await reply(interaction, messages.track_inserted(truncate(items[0].title), pos))

    @app_commands.command(name="playnext", description="Queue a track to play next")
    @app_commands.describe(
        query="A link or search text",
        join_time="Optional time to join and play (e.g. 08:00 AM, 11:45:30, or 15m)",
    )
    @app_commands.guild_only()
    async def playnext(
        self,
        interaction: discord.Interaction,
        query: app_commands.Range[str, 1, 200],
        join_time: app_commands.Range[str, 1, 32] | None = None,
    ) -> None:
        parsed_time = parse_join_time(join_time) if join_time is not None else None
        member, channel = await self._resolve_voice_channel(interaction, allow_other_channel=parsed_time is not None)
        if not await safe_defer(interaction):
            return

        guild_id = interaction.guild_id or 0
        avatar_url = extract_user_avatar_url(member)
        items, _, _, _ = await self._load_query_items(query, member.id, guild_id, requester_avatar_url=avatar_url)
        if parsed_time is not None:
            entry = self._schedule_items(
                guild_id=guild_id,
                voice_channel_id=channel.id,
                text_channel_id=interaction.channel_id or 0,
                requester_id=member.id,
                requester_avatar_url=avatar_url,
                action="playnext",
                items=[items[0]],
                parsed_time=parsed_time,
            )
            headline = messages.scheduled_play_created(items[0].title, entry.label, entry.schedule_id)
            await reply(interaction, f"{headline}\nStarts <t:{parsed_time.unix_ts}:R> (<t:{parsed_time.unix_ts}:T>)")
            return
        player = await self.bot.registry.get_or_create(guild_id, channel.id, interaction.channel_id or 0)
        pos = await player.insert(items[0], 1)
        self._record_user_history(member.id, [items[0]])
        if pos == 0:
            await reply(interaction, messages.now_playing(truncate(items[0].title)))
        else:
            await reply(interaction, messages.playing_next(truncate(items[0].title), None, None))

    @app_commands.command(name="playinstant", description="Start a track immediately without altering the queue")
    @app_commands.describe(
        query="A link or search text",
        join_time="Optional time to join and play (e.g. 08:00 AM, 11:45:30, or 15m)",
    )
    @app_commands.guild_only()
    async def playinstant(
        self,
        interaction: discord.Interaction,
        query: app_commands.Range[str, 1, 200],
        join_time: app_commands.Range[str, 1, 32] | None = None,
    ) -> None:
        parsed_time = parse_join_time(join_time) if join_time is not None else None
        member, channel = await self._resolve_voice_channel(interaction, allow_other_channel=parsed_time is not None)
        if not await safe_defer(interaction):
            return

        guild_id = interaction.guild_id or 0
        avatar_url = extract_user_avatar_url(member)
        items, _, _, _ = await self._load_query_items(query, member.id, guild_id, requester_avatar_url=avatar_url)
        if parsed_time is not None:
            entry = self._schedule_items(
                guild_id=guild_id,
                voice_channel_id=channel.id,
                text_channel_id=interaction.channel_id or 0,
                requester_id=member.id,
                requester_avatar_url=avatar_url,
                action="playinstant",
                items=[items[0]],
                parsed_time=parsed_time,
            )
            headline = messages.scheduled_play_created(items[0].title, entry.label, entry.schedule_id)
            await reply(interaction, f"{headline}\nStarts <t:{parsed_time.unix_ts}:R> (<t:{parsed_time.unix_ts}:T>)")
            return
        player = await self.bot.registry.get_or_create(guild_id, channel.id, interaction.channel_id or 0)
        await player.play_instant(items[0])
        self._record_user_history(member.id, [items[0]])
        await reply(interaction, messages.now_playing(truncate(items[0].title)))

    def _record_user_history(self, user_id: int, items: list[QueueItem]) -> None:
        try:
            cfg = getattr(self.bot, "cfg", None)
            if cfg and not getattr(cfg, "user_history_enabled", True):
                return
            storage = getattr(self.bot, "storage", None)
            if storage is None:
                return
            max_h = getattr(cfg, "user_history_max", 50) if cfg else 50
            for item in items:
                item.from_play_command = True
                if not getattr(item, "spotify_metadata", None):
                    coro = storage.record_user_play_history(
                        user_id,
                        item.title,
                        item.artist or "",
                        item.uri or "",
                        max_entries=max_h,
                    )
                    if asyncio.iscoroutine(coro):
                        supervisor = getattr(self.bot, "supervisor", None)
                        if supervisor is not None:
                            supervisor.spawn(coro, name=f"history-{user_id}")
                        else:
                            coro.close()
        except Exception as exc:
            log.debug("record_user_history error: %s", exc)

    async def _search_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        try:
            if not interaction.guild or not interaction.guild_id:
                return []

            query = current.strip()
            user_id = interaction.user.id if interaction.user else 0

            # Cases 1 & 2: Nothing typed (< 3 chars): return user history from cache
            if len(query) < 3:
                if not user_id:
                    return []
                cfg = self.bot.cfg
                if not getattr(cfg, "user_history_enabled", True):
                    return []
                storage = getattr(self.bot, "storage", None)
                if storage is None:
                    return []

                history = await storage.get_user_play_history_cached(user_id, limit=50)
                if not history:
                    return []

                if len(query) == 0:
                    candidates = history[:25]
                else:
                    q_lower = query.lower()
                    candidates = [
                        e
                        for e in history
                        if q_lower in e.title.lower() or (e.artist and q_lower in e.artist.lower())
                    ][:25]
                    if not candidates:
                        return []

                choices: list[app_commands.Choice[str]] = []
                for entry in candidates:
                    name = format_history_choice_name(entry.title, entry.artist)
                    val = format_history_choice_value(entry.title, entry.artist, entry.uri)
                    choices.append(app_commands.Choice(name=name, value=val))
                    if len(choices) >= 25:
                        break
                return choices

            # Case 3: 3 or more characters typed and not a URL: search suggestions
            if URL_RE.match(query):
                return []

            reg = getattr(self.bot, "registry", None)
            if getattr(self.bot, "is_load_shedding", False) or getattr(reg, "is_load_shedding", False):
                return []

            if not getattr(self.bot.cfg, "autocomplete_search_enabled", True):
                return []

            loader = getattr(self.bot, "loader", None)
            if loader is None or not loader.has_node():
                return []

            key = query.lower()
            cached = self._search_cache.get(key)
            if cached is not None:
                return cached

            if user_id and self._search_rate_limit.hit(user_id) > 0:
                return []

            candidates_data = await asyncio.wait_for(loader.search_candidates(query, limit=10), timeout=2.0)
            search_choices: list[app_commands.Choice[str]] = []
            for title, author in candidates_data:
                if author:
                    label = f"{title} - {author}"
                else:
                    label = title
                label = clean(label)[:100]
                name = format_search_choice_name(label)
                search_choices.append(app_commands.Choice(name=name, value=label))
                if len(search_choices) >= 10:
                    break
            self._search_cache.set(key, search_choices)
            return search_choices
        except Exception:
            return []

    @play.autocomplete("query")
    @insert.autocomplete("query")
    @playnext.autocomplete("query")
    @playinstant.autocomplete("query")
    async def play_autocomplete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        return await self._search_autocomplete(interaction, current)

    @app_commands.command(name="search", description="Search for a track and choose from the top 5 results")
    @app_commands.describe(
        query="Search text",
        join_time="Optional time to join and play (e.g. 08:00 AM, 11:45:30, or 15m)",
    )
    @app_commands.guild_only()
    async def search(
        self,
        interaction: discord.Interaction,
        query: app_commands.Range[str, 1, 200],
        join_time: app_commands.Range[str, 1, 32] | None = None,
    ) -> None:
        parsed_time = parse_join_time(join_time) if join_time is not None else None
        member, channel = await self._resolve_voice_channel(interaction, allow_other_channel=parsed_time is not None)
        if not await safe_defer(interaction):
            return

        outcome = await self.bot.loader.load(interaction.guild_id or 0, query)
        tracks = outcome.tracks[:5]
        if not tracks:
            raise NoMatches()

        view = SearchView(
            requester_id=member.id,
            tracks=tracks,
            cog=self,
            guild_id=interaction.guild_id or 0,
            voice_channel_id=channel.id,
            text_channel_id=interaction.channel_id or 0,
            parsed_join_time=parsed_time,
        )
        await reply_card(interaction, view)

    @play.autocomplete("join_time")
    @insert.autocomplete("join_time")
    @playnext.autocomplete("join_time")
    @playinstant.autocomplete("join_time")
    @search.autocomplete("join_time")
    async def join_time_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        try:
            return build_join_time_choices(current)
        except Exception:
            return []

    scheduled_group = app_commands.Group(name="scheduled", description="View, clear, or cancel scheduled voice join plays")

    @scheduled_group.command(name="list", description="List scheduled join-and-play entries for this server")
    @app_commands.guild_only()
    async def scheduled_list(self, interaction: discord.Interaction) -> None:
        guild_id = interaction.guild_id or 0
        scheduler = self._get_scheduler()
        entries = scheduler.list_guild(guild_id)
        if not entries:
            await reply(interaction, messages.scheduled_list_empty(), ephemeral=True)
            return

        page_size = 10

        def scheduled_page(page_num: int) -> PaginatedPage:
            live_entries = scheduler.list_guild(guild_id)
            total_pages = max(1, (len(live_entries) + page_size - 1) // page_size)
            page_num = max(1, min(page_num, total_pages))
            start = (page_num - 1) * page_size
            slice_entries = live_entries[start : start + page_size]
            items = [
                f"**#{e.schedule_id}** • {messages.escape_subject(e.summary_title, 40)} • "
                f"<#{e.voice_channel_id}> • <t:{int(round(e.target_epoch))}:T> (<t:{int(round(e.target_epoch))}:R>)"
                for e in slice_entries
            ]
            return PaginatedPage(
                title=f"**Scheduled Plays** ({len(live_entries)})",
                items=items,
                current_page=page_num,
                total_pages=total_pages,
                empty_message=messages.scheduled_list_empty(),
                extra_header="Clear one with `/scheduled clear`.",
            )

        view = PaginatedView(
            items_provider=scheduled_page,
            author_id=interaction.user.id,
            guild_id=guild_id,
            kind="scheduled",
        )
        await view.render(1)
        await reply_card(interaction, view, ephemeral=True)

    async def _can_manage_schedule(self, member: discord.Member, guild_id: int, requester_id: int | None = None) -> bool:
        if requester_id is not None and member.id == requester_id:
            return True
        if is_privileged(self.bot, member):
            return True
        player = self.bot.registry.get(guild_id)
        dj_role_id = getattr(player, "dj_role_id", 0) if player else 0
        if not dj_role_id:
            storage = getattr(self.bot, "storage", None)
            if storage is not None:
                try:
                    settings = await storage.get_guild_settings(guild_id)
                    dj_role_id = getattr(settings, "dj_role_id", 0)
                except Exception as exc:
                    log.debug("guild=%s failed loading DJ role for schedule action: %s", guild_id, type(exc).__name__)
        if not (dj_role_id or self.bot.cfg.dj_role_id):
            return False
        try:
            require_dj(self.bot, self.bot.cfg, member, dj_role_id=dj_role_id, dj_only=True)
            return True
        except BotUserError:
            return False

    @scheduled_group.command(name="clear", description="Clear a selected scheduled join-and-play entry or all")
    @app_commands.describe(schedule="Select an added schedule to clear, or choose all")
    @app_commands.guild_only()
    async def scheduled_clear(
        self,
        interaction: discord.Interaction,
        schedule: app_commands.Range[str, 1, 64],
    ) -> None:
        member = guild_member(interaction)
        guild_id = interaction.guild_id or 0
        scheduler = self._get_scheduler()
        selection = clean(schedule).lower()

        if selection == "all":
            entries = scheduler.list_guild(guild_id)
            if not entries:
                await reply(interaction, messages.scheduled_list_empty(), ephemeral=True)
                return
            if not await self._can_manage_schedule(member, guild_id):
                await reply(interaction, messages.schedule_cancel_denied(), ephemeral=True)
                return
            cleared = scheduler.cancel_guild(guild_id)
            await reply(interaction, messages.schedules_cleared(cleared), ephemeral=True)
            return

        raw_id = selection.lstrip("#").split()[0] if selection else ""
        if not raw_id.isdecimal():
            await reply(interaction, messages.invalid_schedule_selection(), ephemeral=True)
            return
        schedule_id = int(raw_id)
        if schedule_id < 1 or schedule_id > 2_147_483_647:
            await reply(interaction, messages.schedule_not_found(schedule_id), ephemeral=True)
            return

        target = next((e for e in scheduler.list_guild(guild_id) if e.schedule_id == schedule_id), None)
        if target is None:
            await reply(interaction, messages.schedule_not_found(schedule_id), ephemeral=True)
            return
        if not await self._can_manage_schedule(member, guild_id, target.requester_id):
            await reply(interaction, messages.schedule_cancel_denied(), ephemeral=True)
            return
        removed = scheduler.cancel(guild_id, schedule_id)
        if removed is None:
            await reply(interaction, messages.schedule_not_found(schedule_id), ephemeral=True)
            return
        await reply(interaction, messages.schedule_cancelled(removed.schedule_id, removed.summary_title), ephemeral=True)

    @scheduled_clear.autocomplete("schedule")
    async def scheduled_clear_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        try:
            guild_id = interaction.guild_id or 0
            scheduler = getattr(self.bot, "scheduled_play", None)
            if not guild_id or scheduler is None:
                return []
            entries = scheduler.list_guild(guild_id)
            if not entries:
                return []
            typed = clean(current).lower()
            choices: list[app_commands.Choice[str]] = []
            if len(entries) > 1 and (not typed or typed in "all"):
                choices.append(app_commands.Choice(name=f"All scheduled plays ({len(entries)})", value="all"))
            for entry in entries:
                label = f"#{entry.schedule_id} - {entry.summary_title} ({entry.label})"
                if typed and typed not in str(entry.schedule_id) and typed not in label.lower():
                    continue
                choices.append(app_commands.Choice(name=clean(label)[:100], value=str(entry.schedule_id)))
                if len(choices) >= 25:
                    break
            return choices
        except Exception:
            return []

    @scheduled_group.command(name="cancel", description="Cancel a scheduled join-and-play entry")
    @app_commands.describe(schedule_id="ID shown by /scheduled list")
    @app_commands.guild_only()
    async def scheduled_cancel(
        self,
        interaction: discord.Interaction,
        schedule_id: app_commands.Range[int, 1, 2_147_483_647],
    ) -> None:
        member = guild_member(interaction)
        guild_id = interaction.guild_id or 0
        scheduler = self._get_scheduler()
        target = next((e for e in scheduler.list_guild(guild_id) if e.schedule_id == schedule_id), None)
        if target is None:
            await reply(interaction, messages.schedule_not_found(schedule_id), ephemeral=True)
            return
        if not await self._can_manage_schedule(member, guild_id, target.requester_id):
            await reply(interaction, messages.schedule_cancel_denied(), ephemeral=True)
            return
        removed = scheduler.cancel(guild_id, schedule_id)
        if removed is None:
            await reply(interaction, messages.schedule_not_found(schedule_id), ephemeral=True)
            return
        await reply(interaction, messages.schedule_cancelled(removed.schedule_id, removed.summary_title), ephemeral=True)

    @scheduled_cancel.autocomplete("schedule_id")
    async def scheduled_cancel_autocomplete(
        self, interaction: discord.Interaction, current: int | str
    ) -> list[app_commands.Choice[int]]:
        try:
            guild_id = interaction.guild_id or 0
            scheduler = getattr(self.bot, "scheduled_play", None)
            if not guild_id or scheduler is None:
                return []
            typed = str(current).strip().lower()
            choices: list[app_commands.Choice[int]] = []
            for entry in scheduler.list_guild(guild_id):
                label = f"#{entry.schedule_id} - {entry.summary_title} ({entry.label})"
                if typed and typed not in str(entry.schedule_id) and typed not in label.lower():
                    continue
                choices.append(app_commands.Choice(name=clean(label)[:100], value=entry.schedule_id))
                if len(choices) >= 25:
                    break
            return choices
        except Exception:
            return []

    # ---------------------------------------------------------- playback control

    @app_commands.command(name="pause", description="Pause playback")
    @app_commands.guild_only()
    async def pause(self, interaction: discord.Interaction) -> None:
        player = self._control_gate(interaction)
        await player.pause()
        await reply(interaction, messages.paused())

    @app_commands.command(name="resume", description="Resume playback")
    @app_commands.guild_only()
    async def resume(self, interaction: discord.Interaction) -> None:
        player = self._control_gate(interaction)
        await player.resume()
        await reply(interaction, messages.resumed())

    @app_commands.command(name="skip", description="Skip the current track")
    @app_commands.guild_only()
    async def skip(self, interaction: discord.Interaction) -> None:
        player = self._control_gate(interaction)
        member = guild_member(interaction)
        guild = interaction.guild
        assert guild is not None

        humans = self.bot.backend.humans_in_channel(guild.id, player.voice_channel_id) or 1
        is_requester = player.current is not None and player.current.requester_id == member.id
        privileged = is_privileged(self.bot, member)

        has_dj = False
        if self.bot.cfg.dj_role_id:
            has_dj = any(r.id == self.bot.cfg.dj_role_id for r in member.roles)

        # Immediate skip if requester, privileged, DJ, voting disabled, or < min listeners
        if (
            is_requester
            or privileged
            or has_dj
            or not self.bot.cfg.vote_skip_enabled
            or humans < self.bot.cfg.vote_skip_min_listeners
        ):
            item = await player.skip()
            await reply(interaction, messages.skipped(truncate(item.title)))
            return

        # Otherwise vote skip
        skipped, votes, needed = await player.vote_skip(member.id, humans)
        if skipped:
            await reply(interaction, messages.vote_skip_passed())
        else:
            await reply(interaction, messages.vote_skip_registered(votes, needed))

    @app_commands.command(name="previous", description="Play the previous track from history")
    @app_commands.guild_only()
    async def previous(self, interaction: discord.Interaction) -> None:
        player = self._control_gate(interaction)
        item = await player.previous()
        await reply(interaction, messages.previous_track(truncate(item.title)))

    @app_commands.command(name="replay", description="Replay the current track from the beginning")
    @app_commands.guild_only()
    async def replay(self, interaction: discord.Interaction) -> None:
        player = self._control_gate(interaction)
        await player.replay()
        await reply(interaction, messages.replayed(truncate(player.current.title) if player.current else "current track"))

    @app_commands.command(name="seek", description="Seek to a position in the current track")
    @app_commands.describe(position="Position (e.g. 1:30 or 90)")
    @app_commands.guild_only()
    async def seek(self, interaction: discord.Interaction, position: app_commands.Range[str, 1, 20]) -> None:
        player = self._control_gate(interaction)
        seconds = parse_time_string(position)
        if seconds is None:
            raise BotUserError(messages.invalid_time_format())
        await player.seek(seconds)
        await reply(interaction, messages.seeked(format_duration(seconds * 1000)))

    @app_commands.command(name="forward", description="Jump forward by seconds")
    @app_commands.describe(seconds="Number of seconds to skip forward")
    @app_commands.guild_only()
    async def forward(self, interaction: discord.Interaction, seconds: app_commands.Range[int, 1, 86400]) -> None:
        player = self._control_gate(interaction)
        new_pos = await player.forward(seconds)
        await reply(interaction, messages.forwarded(seconds, format_duration(new_pos * 1000)))

    @app_commands.command(name="rewind", description="Jump backward by seconds")
    @app_commands.describe(seconds="Number of seconds to skip backward")
    @app_commands.guild_only()
    async def rewind(self, interaction: discord.Interaction, seconds: app_commands.Range[int, 1, 86400]) -> None:
        player = self._control_gate(interaction)
        new_pos = await player.rewind(seconds)
        await reply(interaction, messages.rewound(seconds, format_duration(new_pos * 1000)))

    @app_commands.command(name="skipto", description="Skip directly to a position in the queue")
    @app_commands.describe(position="Position shown in /queue")
    @app_commands.guild_only()
    async def skipto(self, interaction: discord.Interaction, position: app_commands.Range[int, 1, 100000]) -> None:
        player = self._control_gate(interaction)
        item, dropped = await player.skipto(position)
        await reply(interaction, messages.skipto_result(position, truncate(item.title), len(dropped)))

    @skipto.autocomplete("position")
    async def skipto_autocomplete(
        self, interaction: discord.Interaction, current: int | str
    ) -> list[app_commands.Choice[int]]:
        return await self._queue_pos_autocomplete(interaction, current)

    @app_commands.command(name="sleep", description="Stop playback and leave after N minutes (0 to cancel)")
    @app_commands.describe(minutes="Minutes until leaving (0 cancels)")
    @app_commands.guild_only()
    async def sleep(self, interaction: discord.Interaction, minutes: app_commands.Range[int, 0, 1440]) -> None:
        player = self._control_gate(interaction)
        player.set_sleep(minutes)
        if minutes == 0:
            await reply(interaction, messages.sleep_cancelled())
        else:
            await reply(interaction, messages.sleep_set(minutes))

    @search.autocomplete("query")
    async def search_query_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return await self._search_autocomplete(interaction, current)

    @app_commands.command(name="lyrics", description="Show lyrics for the currently playing track")
    @app_commands.guild_only()
    @app_commands.describe(show_everyone="Let everyone in this channel see the reply")
    async def lyrics(self, interaction: discord.Interaction, show_everyone: bool = False) -> None:
        guild_member(interaction)
        player = self.bot.registry.get(interaction.guild_id or 0)
        current = getattr(player, "current", None)
        encoded_track = getattr(getattr(current, "track", None), "track", None)
        if not current or not encoded_track:
            await reply(interaction, "There is no playable track to look up lyrics for.", ephemeral=True)
            return

        node_manager = getattr(self.bot.lavalink, "node_manager", None)
        node = node_manager.find_ideal_node() if node_manager else None
        if node is None:
            await reply(interaction, "The audio server is currently unavailable.", ephemeral=True)
            return
        if not await safe_defer(interaction, ephemeral=not show_everyone):
            return

        try:
            result = await node.request(
                "GET",
                "lyrics",
                params={"track": encoded_track, "skipTrackSource": "true"},
            )
        except Exception as exc:
            log.warning("guild=%s lyrics request failed: %s", interaction.guild_id, type(exc).__name__)
            result = None

        lyrics_text = ""
        if isinstance(result, dict):
            lyrics_text = str(result.get("text") or "").strip()
            if not lyrics_text:
                lines = result.get("lines")
                if isinstance(lines, list):
                    lyrics_text = "\n".join(
                        str(line.get("line") or "")
                        for line in lines
                        if isinstance(line, dict) and line.get("line")
                    ).strip()
        if not lyrics_text:
            await interaction.followup.send(
                f"No lyrics found for **{discord.utils.escape_markdown(truncate(current.title))}**.",
                ephemeral=not show_everyone,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        lyrics_text = discord.utils.escape_mentions(lyrics_text)
        heading = f"**Lyrics: {discord.utils.escape_markdown(truncate(current.title))}**\n"
        first_limit = 1950 - len(heading)
        chunks = [heading + lyrics_text[:first_limit]]
        remaining = lyrics_text[first_limit:]
        while remaining:
            chunks.append(remaining[:1950])
            remaining = remaining[1950:]
        for chunk in chunks:
            await interaction.followup.send(
                chunk,
                ephemeral=not show_everyone,
                allowed_mentions=discord.AllowedMentions.none(),
            )

    @app_commands.command(name="autoplay", description="Toggle or view autoplay when the queue ends")
    @app_commands.describe(enabled="Turn autoplay on or off")
    @app_commands.guild_only()
    async def autoplay(self, interaction: discord.Interaction, enabled: bool | None = None) -> None:
        player = self._control_gate(interaction)
        new_state = (not player.autoplay) if enabled is None else enabled
        storage = getattr(self.bot, "storage", None)
        if storage is not None and interaction.guild_id:
            try:
                await storage.update_guild_settings(interaction.guild_id, autoplay=new_state)
            except Exception as exc:
                log.warning("guild=%s failed to persist autoplay setting: %s", interaction.guild_id, exc)
                await reply(interaction, messages.storage_unavailable(), ephemeral=True)
                return
        player.set_autoplay(new_state)
        await reply(interaction, messages.autoplay_toggled(new_state))

    @app_commands.command(name="similar", description="Queue up to 5 tracks similar to the current song")
    @app_commands.guild_only()
    async def similar(self, interaction: discord.Interaction) -> None:
        player = self._control_gate(interaction)
        if not await safe_defer(interaction):
            return
        items = await player.similar(count=5)
        if not items:
            await reply(interaction, messages.similar_not_found())
        else:
            await reply(interaction, messages.similar_added(len(items)))

    @app_commands.command(name="nowplaying", description="Show or move the now playing card to this channel")
    @app_commands.guild_only()
    async def nowplaying(self, interaction: discord.Interaction) -> None:
        guild_member(interaction)
        player = self.bot.registry.get(interaction.guild_id or 0)
        if player is None or player.current is None:
            await reply(interaction, messages.nothing_playing(), ephemeral=True)
            return
        channel_id = interaction.channel_id or 0
        await player.move_card(channel_id)
        await reply(interaction, messages.nowplaying_moved(), ephemeral=True)

    @app_commands.command(name="grab", description="Send the current song to your DMs")
    @app_commands.guild_only()
    async def grab(self, interaction: discord.Interaction) -> None:
        member = guild_member(interaction)
        player = self.bot.registry.get(interaction.guild_id or 0)
        current = getattr(player, "current", None)
        if current is None:
            await reply(interaction, messages.nothing_playing(), ephemeral=True)
            return
        if not await safe_defer(interaction, ephemeral=True):
            return
        text = f"**{discord.utils.escape_markdown(clean(current.title))}**"
        if current.artist:
            text += f" by {discord.utils.escape_markdown(clean(current.artist))}"
        if current.uri:
            text += f"\n{current.uri}"
        try:
            await member.send(text, allowed_mentions=discord.AllowedMentions.none())
        except discord.Forbidden:
            await reply(interaction, "I couldn't DM you. Check your privacy settings.", ephemeral=True)
            return
        except discord.HTTPException as exc:
            log.warning("guild=%s grab DM failed (status %s)", interaction.guild_id, exc.status)
            await reply(interaction, "Discord couldn't send that DM. Try again in a moment.", ephemeral=True)
            return
        await reply(interaction, "Sent to your DMs.", ephemeral=True)

    @app_commands.command(name="stop", description="Stop playback and clear the queue")
    @app_commands.guild_only()
    async def stop(self, interaction: discord.Interaction) -> None:
        player = self._control_gate(interaction, dj=True)
        await player.stop()
        await reply(interaction, messages.stopped())

    @app_commands.command(name="leave", description="Leave the voice channel")
    @app_commands.guild_only()
    async def leave(self, interaction: discord.Interaction) -> None:
        self._control_gate(interaction)
        await self.bot.registry.destroy(interaction.guild_id or 0, "leave command")
        await reply(interaction, messages.left_channel())

    @app_commands.command(name="volume", description="Set the volume from 0 to 100")
    @app_commands.describe(level="Volume level")
    @app_commands.guild_only()
    async def volume(self, interaction: discord.Interaction, level: app_commands.Range[int, 0, 100]) -> None:
        player = self._control_gate(interaction, dj=True)
        storage = getattr(self.bot, "storage", None)
        limit = 100
        if storage is not None and interaction.guild_id:
            try:
                s = await storage.get_guild_settings(interaction.guild_id)
                limit = s.volume_limit
            except Exception as exc:
                log.debug("guild=%s failed checking volume limit: %s", interaction.guild_id, exc)
        target = min(level, limit)
        actual = await player.set_volume(target)
        if target < level:
            await reply(interaction, messages.volume_updated(actual, limit))
        else:
            await reply(interaction, messages.volume_updated(actual))

    # -------------------------------------------------------------- queue control



async def setup(bot: MusicBot) -> None:
    await bot.add_cog(Music(bot))
