"""Tests for scheduled join-and-play parsing, autocomplete, execution, and cleanup."""
from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from core.contracts import PlayerServices
from core.queue import QueueItem
from core.registry import PlayerRegistry
from core.scheduled_play import (
    MAX_SCHEDULES_PER_GUILD,
    MAX_TOTAL_SCHEDULES,
    MAX_TRACKS_PER_SCHEDULE,
    ScheduledPlayManager,
    ScheduledTrack,
    build_join_time_choices,
    parse_join_time,
)
from tests.fakes import FakeBackend, FakeLoader, make_config, make_track
from utils.errors import BotUserError


def _make_item(title: str = "Test Song", requester_id: int = 111) -> QueueItem:
    return QueueItem.from_track(make_track(1, title=title), requester_id)


def _make_bot_with_registry(guild_id: int = 100, voice_channel_id: int = 200):
    cfg = make_config()
    backend = FakeBackend()
    loader = FakeLoader()
    registry = PlayerRegistry(PlayerServices(cfg, backend, loader))

    vc = MagicMock(spec=discord.VoiceChannel)
    vc.id = voice_channel_id
    perms = SimpleNamespace(view_channel=True, connect=True, speak=True)
    vc.permissions_for = MagicMock(return_value=perms)

    me = MagicMock(spec=discord.Member)
    guild = MagicMock()
    guild.id = guild_id
    guild.me = me
    guild.get_channel = MagicMock(side_effect=lambda cid: vc if cid == voice_channel_id else None)

    bot = MagicMock()
    bot.cfg = cfg
    bot.backend = backend
    bot.loader = loader
    bot.registry = registry
    bot.get_guild = MagicMock(side_effect=lambda gid: guild if gid == guild_id else None)
    notices: list[tuple[int, str]] = []

    async def capture_notify(channel_id: int, text: str) -> None:
        backend.notices += 1
        notices.append((channel_id, text))

    backend.notify = capture_notify  # type: ignore[method-assign]
    return bot, guild, vc, backend, registry, notices


# ------------------------------------------------------------ parsing tests


def test_parse_join_time_12h_and_rollover():
    tz = timezone(timedelta(hours=5, minutes=30))
    now = datetime(2026, 12, 31, 10, 0, 0, tzinfo=tz)

    # Same day later AM/PM
    pm = parse_join_time("08:00 pm", now=now)
    assert pm.label == "08:00 PM"
    assert pm.delay_seconds == pytest.approx(10 * 3600, abs=1.0)

    # Already passed today -> rolls to next day
    am = parse_join_time("08:00 AM", now=now)
    assert am.label == "08:00 AM"
    assert am.delay_seconds == pytest.approx(22 * 3600, abs=1.0)

    # Short forms
    short_pm = parse_join_time("8pm", now=now)
    assert short_pm.label == "08:00 PM"
    midnight = parse_join_time("12:00 am", now=now)
    assert midnight.label == "12:00 AM"
    noon = parse_join_time("12:30 PM", now=now)
    assert noon.label == "12:30 PM"


def test_parse_join_time_24h_and_relative():
    now = datetime(2026, 12, 31, 10, 0, 0, tzinfo=UTC)

    evening = parse_join_time("20:15", now=now)
    assert evening.label == "08:15 PM"
    assert evening.delay_seconds == pytest.approx(10 * 3600 + 15 * 60, abs=1.0)

    rel_m = parse_join_time("15m", now=now)
    assert rel_m.delay_seconds == pytest.approx(900.0, abs=0.1)

    rel_hm = parse_join_time("in 1h 30m", now=now)
    assert rel_hm.delay_seconds == pytest.approx(5400.0, abs=0.1)

    rel_s = parse_join_time("30s", now=now)
    assert rel_s.delay_seconds == pytest.approx(30.0, abs=0.1)
    assert rel_s.label == "10:00:30 AM"

    # Seconds-precision 24h and 12h clock times
    with_secs_24 = parse_join_time("11:45:30", now=now)
    assert with_secs_24.label == "11:45:30 AM"
    assert with_secs_24.delay_seconds == pytest.approx(3600 + 45 * 60 + 30, abs=1.0)

    with_secs_12 = parse_join_time("11:45:30 pm", now=now)
    assert with_secs_12.label == "11:45:30 PM"
    assert with_secs_12.delay_seconds == pytest.approx(13 * 3600 + 45 * 60 + 30, abs=1.0)

    with_secs_late = parse_join_time("23:59:59", now=now)
    assert with_secs_late.label == "11:59:59 PM"

    # Only 2 seconds away fires today rather than rolling to tomorrow
    now_close = datetime(2026, 12, 31, 11, 45, 28, tzinfo=UTC)
    close_target = parse_join_time("11:45:30", now=now_close)
    assert close_target.delay_seconds == pytest.approx(2.0, abs=0.5)


@pytest.mark.parametrize(
    "bad_input",
    [
        "",
        "   ",
        "25:00",
        "13:00 PM",
        "0:00 AM",
        "12:60 PM",
        "11:45:60",
        "11:60:30",
        "11:45:5",
        "24:00:00",
        "tomorrow",
        "0s",
        "0m",
        "-10m",
        "25h",
        "2d",
        "a" * 40,
    ],
)
def test_parse_join_time_rejects_invalid(bad_input: str):
    now = datetime(2026, 12, 31, 10, 0, 0, tzinfo=UTC)
    with pytest.raises(BotUserError):
        parse_join_time(bad_input, now=now)


def test_autocomplete_choices_ascii_and_bounded():
    now = datetime(2026, 12, 31, 10, 10, 0, tzinfo=UTC)

    default_choices = build_join_time_choices("", now=now)
    assert len(default_choices) == 6
    assert all(all(ord(ch) < 128 for ch in c.name) for c in default_choices)

    eight_choices = build_join_time_choices("08:00", now=now)
    values = [c.value for c in eight_choices]
    assert "08:00 AM" in values
    assert "08:00 PM" in values
    assert len(eight_choices) == 2

    secs_choices = build_join_time_choices("11:45:30", now=now)
    secs_values = [c.value for c in secs_choices]
    assert secs_values == ["11:45:30 AM", "11:45:30 PM"]

    hour_choices = build_join_time_choices("8", now=now)
    assert len(hour_choices) <= 8

    custom_choices = build_join_time_choices("8:17:45 pm", now=now)
    assert custom_choices[0].value == "08:17:45 PM"
    assert len(custom_choices) <= 8


# ------------------------------------------------------- manager & cleanup tests


def test_scheduled_track_drops_lavalink_handle():
    raw_track = make_track(42, title="Drop Handle")
    item = QueueItem.from_track(raw_track, 123)
    spec = ScheduledTrack.from_queue_item(item)
    assert not hasattr(spec, "track")
    rebuilt = spec.to_queue_item()
    assert rebuilt.track is None
    assert rebuilt.title == "Drop Handle"
    assert rebuilt.uri == item.uri


def test_schedule_limits_and_cleanup():
    async def scenario():
        bot, _, _, _, registry, _ = _make_bot_with_registry()
        manager = ScheduledPlayManager(bot)
        manager.start()
        try:
            parsed = parse_join_time("1h")
            # Per-guild limit
            for i in range(MAX_SCHEDULES_PER_GUILD):
                manager.schedule(
                    guild_id=100,
                    voice_channel_id=200,
                    text_channel_id=300,
                    requester_id=111,
                    requester_avatar_url=None,
                    action="play",
                    items=[_make_item(f"Song {i}")],
                    parsed_time=parsed,
                )
            with pytest.raises(BotUserError):
                manager.schedule(
                    guild_id=100,
                    voice_channel_id=200,
                    text_channel_id=300,
                    requester_id=111,
                    requester_avatar_url=None,
                    action="play",
                    items=[_make_item("Overflow")],
                    parsed_time=parsed,
                )

            # Cancel one, cancel channel, cancel guild
            listed = manager.list_guild(100)
            assert len(listed) == MAX_SCHEDULES_PER_GUILD
            assert manager.cancel(100, listed[0].schedule_id) is not None
            assert manager.guild_count(100) == MAX_SCHEDULES_PER_GUILD - 1
            assert manager.cancel_channel(100, 999) == 0
            assert manager.cancel_channel(100, 200) == MAX_SCHEDULES_PER_GUILD - 1
            assert manager.total_count == 0

            # Track count cap per schedule
            many_items = [_make_item(f"T{i}") for i in range(MAX_TRACKS_PER_SCHEDULE + 50)]
            entry = manager.schedule(
                guild_id=100,
                voice_channel_id=200,
                text_channel_id=300,
                requester_id=111,
                requester_avatar_url=None,
                action="play",
                items=many_items,
                parsed_time=parsed,
            )
            assert len(entry.tracks) == MAX_TRACKS_PER_SCHEDULE

            # Guild removal frees all entries
            assert manager.cancel_guild(100) == 1
            assert manager.total_count == 0

            # Global limit
            for idx in range(MAX_TOTAL_SCHEDULES):
                manager.schedule(
                    guild_id=1000 + idx,
                    voice_channel_id=200,
                    text_channel_id=300,
                    requester_id=111,
                    requester_avatar_url=None,
                    action="play",
                    items=[_make_item("G")],
                    parsed_time=parsed,
                )
            with pytest.raises(BotUserError):
                manager.schedule(
                    guild_id=99999,
                    voice_channel_id=200,
                    text_channel_id=300,
                    requester_id=111,
                    requester_avatar_url=None,
                    action="play",
                    items=[_make_item("G-over")],
                    parsed_time=parsed,
                )
        finally:
            manager.stop()
            await manager.wait_closed()
            registry.stop_background_tasks()
            await registry.wait_background_tasks()
            assert manager.total_count == 0
            assert len(manager._entries) == 0
            assert len(manager._guild_index) == 0
            assert len(manager._heap) == 0

    asyncio.run(scenario())


def test_scheduled_play_fires_and_joins_vc():
    async def scenario():
        bot, _, _, _, registry, notices = _make_bot_with_registry()
        manager = ScheduledPlayManager(bot)
        manager.start()
        try:
            # Schedule with short deadline directly
            parsed = parse_join_time("10s")
            entry = manager.schedule(
                guild_id=100,
                voice_channel_id=200,
                text_channel_id=300,
                requester_id=111,
                requester_avatar_url=None,
                action="play",
                items=[_make_item("Scheduled Track")],
                parsed_time=parsed,
            )
            # Shorten deadline to fire quickly
            entry.deadline_monotonic = time.monotonic() + 0.05
            manager._heap = [(entry.deadline_monotonic, entry.schedule_id)]
            manager._wakeup.set()

            await asyncio.sleep(0.25)
            player = registry.get(100)
            assert player is not None, f"Player was None; notices={notices}"
            assert player.voice_channel_id == 200
            assert player.current is not None
            assert manager.total_count == 0
            assert any("Starting scheduled" in msg for _, msg in notices)
        finally:
            manager.stop()
            await manager.wait_closed()
            await registry.destroy_all("test")
            registry.stop_background_tasks()
            await registry.wait_background_tasks()

    asyncio.run(scenario())


def test_scheduled_play_skips_when_bot_busy_in_other_vc():
    async def scenario():
        bot, _, _, _, registry, notices = _make_bot_with_registry(guild_id=100, voice_channel_id=200)
        manager = ScheduledPlayManager(bot)
        manager.start()
        try:
            # Bot already active in channel 555
            await registry.get_or_create(100, 555, 300)
            parsed = parse_join_time("10s")
            entry = manager.schedule(
                guild_id=100,
                voice_channel_id=200,
                text_channel_id=300,
                requester_id=111,
                requester_avatar_url=None,
                action="play",
                items=[_make_item("Blocked Track")],
                parsed_time=parsed,
            )
            entry.deadline_monotonic = time.monotonic() + 0.05
            manager._heap = [(entry.deadline_monotonic, entry.schedule_id)]
            manager._wakeup.set()

            await asyncio.sleep(0.2)
            player = registry.get(100)
            assert player is not None
            assert player.voice_channel_id == 555
            assert player.current is None
            assert any("Bot busy" in msg for _, msg in notices)
        finally:
            manager.stop()
            await manager.wait_closed()
            await registry.destroy_all("test")
            registry.stop_background_tasks()
            await registry.wait_background_tasks()

    asyncio.run(scenario())


def test_scheduled_play_command_integration():
    async def scenario():
        from cogs.music import Music

        bot, guild, vc, _, registry, _ = _make_bot_with_registry(guild_id=100, voice_channel_id=200)
        manager = ScheduledPlayManager(bot)
        manager.start()
        bot.scheduled_play = manager

        cog = Music(bot)
        interaction = MagicMock()
        interaction.guild_id = 100
        interaction.channel_id = 300
        interaction.guild = guild
        member = MagicMock(spec=discord.Member)
        member.id = 111
        member.display_avatar.url = "https://example.com/a.png"
        member.voice = SimpleNamespace(channel=vc)
        interaction.user = member

        replies: list[str] = []

        async def capture_reply(_i, content, **_kw):
            replies.append(content)

        try:
            with (
                patch("cogs.music.safe_defer", new_callable=AsyncMock, return_value=True),
                patch("cogs.music.reply", side_effect=capture_reply),
                patch.object(
                    cog,
                    "_load_query_items",
                    new_callable=AsyncMock,
                    return_value=([_make_item("Morning Song")], 0, None, None),
                ),
            ):
                await cog.play.callback(cog, interaction, "morning song", "08:00 AM")

            # Must NOT connect immediately when join_time is specified
            assert registry.get(100) is None
            assert manager.guild_count(100) == 1
            assert len(replies) == 1
            assert "08:00 AM" in replies[0]
            assert "Morning Song" in replies[0]

            # Invalid time fails before deferring or loading
            with pytest.raises(BotUserError):
                await cog.play.callback(cog, interaction, "morning song", "99:99")
        finally:
            manager.stop()
            await manager.wait_closed()
            registry.stop_background_tasks()
            await registry.wait_background_tasks()

    asyncio.run(scenario())


def test_all_play_commands_expose_join_time_option():
    from cogs.features import Features
    from cogs.library import Library
    from cogs.music import Music

    def param_names(cmd) -> set[str]:
        return {p.name for p in cmd.parameters}

    assert "join_time" in param_names(Music.play)
    assert "join_time" in param_names(Music.insert)
    assert "join_time" in param_names(Music.playnext)
    assert "join_time" in param_names(Music.playinstant)
    assert "join_time" in param_names(Music.search)
    assert "join_time" in param_names(Library.favorites_play)
    assert "join_time" in param_names(Library.playlist_play)
    assert "join_time" in param_names(Features.playrandom)
    assert "join_time" in param_names(Features.mewsic_play)
    assert "schedule" in param_names(Music.scheduled_clear)


def test_scheduled_clear_command_and_autocomplete():
    async def scenario():
        from cogs.music import Music

        bot, guild, _, _, registry, _ = _make_bot_with_registry(guild_id=100, voice_channel_id=200)
        manager = ScheduledPlayManager(bot)
        manager.start()
        bot.scheduled_play = manager
        bot.storage = None

        cog = Music(bot)
        parsed = parse_join_time("1h")
        e1 = manager.schedule(
            guild_id=100,
            voice_channel_id=200,
            text_channel_id=300,
            requester_id=111,
            requester_avatar_url=None,
            action="play",
            items=[_make_item("First Song", requester_id=111)],
            parsed_time=parsed,
        )
        e2 = manager.schedule(
            guild_id=100,
            voice_channel_id=200,
            text_channel_id=300,
            requester_id=222,
            requester_avatar_url=None,
            action="play",
            items=[_make_item("Second Song", requester_id=222)],
            parsed_time=parsed,
        )

        def make_interaction(user_id: int, *, is_admin: bool = False):
            inter = MagicMock()
            inter.guild_id = 100
            inter.channel_id = 300
            inter.guild = guild
            member = MagicMock(spec=discord.Member)
            member.id = user_id
            member.guild_permissions = SimpleNamespace(administrator=is_admin)
            member.roles = []
            inter.user = member
            return inter

        replies: list[str] = []

        async def capture_reply(_i, content, **_kw):
            replies.append(content)

        try:
            # Autocomplete offers "all" plus both scheduled entries
            ac = await cog.scheduled_clear_autocomplete(make_interaction(111), "")
            assert ac[0].value == "all"
            assert {c.value for c in ac} == {"all", str(e1.schedule_id), str(e2.schedule_id)}

            # Filtering by song title matches only that entry
            ac_filtered = await cog.scheduled_clear_autocomplete(make_interaction(111), "second")
            assert [c.value for c in ac_filtered] == [str(e2.schedule_id)]

            with patch("cogs.music.reply", side_effect=capture_reply):
                # Invalid selection rejected
                await cog.scheduled_clear.callback(cog, make_interaction(111), "not-an-id")
                assert "Invalid schedule" in replies[-1]

                # Non-requester non-admin cannot clear someone else's schedule or all
                await cog.scheduled_clear.callback(cog, make_interaction(111), str(e2.schedule_id))
                assert "Access denied" in replies[-1]
                await cog.scheduled_clear.callback(cog, make_interaction(111), "all")
                assert "Access denied" in replies[-1]
                assert manager.guild_count(100) == 2

                # Requester can clear their own schedule
                await cog.scheduled_clear.callback(cog, make_interaction(111), f"#{e1.schedule_id}")
                assert "Cancelled scheduled" in replies[-1]
                assert manager.guild_count(100) == 1

                # Admin can clear all remaining schedules
                await cog.scheduled_clear.callback(cog, make_interaction(999, is_admin=True), "all")
                assert "Cleared **1 scheduled play**" in replies[-1]
                assert manager.guild_count(100) == 0
        finally:
            manager.stop()
            await manager.wait_closed()
            registry.stop_background_tasks()
            await registry.wait_background_tasks()

    asyncio.run(scenario())
