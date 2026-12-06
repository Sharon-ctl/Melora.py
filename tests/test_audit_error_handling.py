"""Regression tests for error fallbacks, rate limits and command documentation."""

from __future__ import annotations

import asyncio
import importlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
from discord import app_commands
from discord.ext import commands

from cogs.admin import ResetConfirmView
from cogs.features import Features
from core.storage import StorageError, StorageUnavailable, StoredTrack
from utils import messages
from utils.components_v2 import NowPlayingView
from utils.errors import format_interaction_error
from utils.ratelimit import RateLimiter, get_command_category

ROOT = Path(__file__).resolve().parent.parent


def fake_interaction():
    return SimpleNamespace(command=None, guild_id=1, client=None)


def test_typing_suggestions_does_not_use_up_command_quota():
    limiter = RateLimiter(clock=lambda: 0.0)
    for _ in range(15):
        assert limiter.acquire_autocomplete(1)[0]
    assert not limiter.acquire_autocomplete(1)[0]
    assert limiter.acquire_command(1, 9, "play")[0]


def test_heavy_commands_have_a_rate_limit_category():
    assert get_command_category("playlist play") == "play"
    assert get_command_category("mewsic import") == "library"
    assert get_command_category("wrapped twin") == "views"


def test_storage_errors_are_not_reported_as_crashes():
    assert format_interaction_error(fake_interaction(), StorageError("Playlist not found.")) == "Playlist not found."
    text = format_interaction_error(fake_interaction(), StorageUnavailable("internal"))
    assert text == messages.storage_unavailable()


def test_reset_buttons_acknowledge_the_click():
    async def run(method):
        cog = MagicMock()
        cog.bot.storage.reset_user_data = AsyncMock()
        view = ResetConfirmView(cog, 1)
        interaction = MagicMock()
        interaction.user.id = 1
        order = []
        interaction.response.defer = AsyncMock(side_effect=lambda *a, **k: order.append("ack"))
        interaction.followup.send = AsyncMock(side_effect=lambda *a, **k: order.append("send"))
        await getattr(view, method)(interaction)
        assert order == ["ack", "send"]

    asyncio.run(run("_on_confirm"))
    asyncio.run(run("_on_cancel"))


def test_now_playing_button_failure_is_reported():
    async def run():
        view = NowPlayingView(SimpleNamespace(current=None))
        interaction = MagicMock()
        interaction.guild_id = 1
        interaction.command = None
        interaction.client.alerter = None
        interaction.response.is_done = MagicMock(return_value=True)
        interaction.followup.send = AsyncMock()
        await view.on_error(interaction, RuntimeError("boom"), MagicMock())
        interaction.followup.send.assert_awaited_once()

    asyncio.run(run())


def test_failed_mewsic_import_removes_the_partial_playlist(monkeypatch):
    import cogs.features as features

    track = StoredTrack(uri="u", title="t", artist="a", duration_ms=1)
    monkeypatch.setattr(features, "_parse_mewsic", lambda data: ("mix", [track, track]))
    monkeypatch.setattr(features, "safe_defer", AsyncMock(return_value=True))
    cog = MagicMock()
    cog.bot.cfg.max_tracks_per_playlist = 0
    cog.bot.storage.create_playlist = AsyncMock()
    cog.bot.storage.add_playlist_track = AsyncMock(side_effect=[1, StorageError("Playlist track limit of 1 reached.")])
    cog.bot.storage.delete_playlist = AsyncMock()
    interaction = MagicMock(spec=discord.Interaction)
    interaction.user = SimpleNamespace(id=7)
    interaction.followup = SimpleNamespace(send=AsyncMock())
    file = SimpleNamespace(size=10, read=AsyncMock(return_value=b"{}"))
    asyncio.run(Features._import(cog, interaction, file, False))
    cog.bot.storage.delete_playlist.assert_awaited_once_with(7, "mix")
    assert interaction.followup.send.await_args.args[0] == "Playlist track limit of 1 reached."


def test_every_command_has_a_help_category():
    mapping = json.loads((ROOT / "data" / "help_categories.json").read_text(encoding="utf-8"))["mapping"]
    names = []
    for path in sorted((ROOT / "cogs").glob("*.py")):
        module = importlib.import_module(f"cogs.{path.stem}")
        for value in vars(module).values():
            if not (isinstance(value, type) and issubclass(value, commands.Cog) and value.__module__ == module.__name__):
                continue
            for command in value.__cog_app_commands__:
                walked = command.walk_commands() if isinstance(command, app_commands.Group) else [command]
                names += [c.qualified_name for c in walked if not isinstance(c, app_commands.Group)]
    assert len(names) > 100
    assert [name for name in names if name not in mapping] == []
