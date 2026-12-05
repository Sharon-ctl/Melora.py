"""Tests for the show_everyone option on private-by-default commands."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import cogs.features as features
import cogs.library as library
import cogs.queue_cmds as queue_cmds
from cogs.music import Music

SHAREABLE = [
    Music.lyrics,
    features.Features.profile,
    features.Features.stats,
    features.Features.session_recap,
    features.Features.last_heard,
    features.Features.compare_taste,
    library.Library.favorites_list,
    library.Library.playlist_list,
    library.Library.playlist_view,
    queue_cmds.QueueCommands.queue_forecast,
    queue_cmds.QueueCommands.queue_balance,
]


@pytest.mark.parametrize("command", SHAREABLE, ids=lambda c: c.qualified_name)
def test_option_is_optional_and_off_by_default(command):
    option = command.get_parameter("show_everyone")
    assert option is not None
    assert option.required is False
    assert option.default is False


@pytest.mark.parametrize("show_everyone", [False, True])
def test_list_reply_visibility_and_heading(monkeypatch, show_everyone):
    reply_card = AsyncMock()
    monkeypatch.setattr(library, "reply_card", reply_card)
    cog = MagicMock()
    cog.bot.storage.get_favorites = AsyncMock(return_value=[])
    cog.bot.cfg.max_favorites_per_user = 0
    interaction = SimpleNamespace(user=SimpleNamespace(id=1, display_name="Sam"), guild_id=1)
    views = []
    reply_card.side_effect = lambda _interaction, view, **_kwargs: views.append(view)

    async def run():
        await library.Library.favorites_list.callback(cog, interaction, show_everyone)
        return await views[0].items_provider(1)

    page = asyncio.run(run())
    assert reply_card.await_args.kwargs["ephemeral"] is not show_everyone
    assert page.title.startswith("**Sam's Favorites**" if show_everyone else "**Your Favorites**")


@pytest.mark.parametrize("show_everyone", [False, True])
def test_last_heard_defers_and_replies_with_same_visibility(monkeypatch, show_everyone):
    defer = AsyncMock(return_value=True)
    reply = AsyncMock()
    monkeypatch.setattr(features, "safe_defer", defer)
    monkeypatch.setattr(features, "reply", reply)
    cog = MagicMock()
    cog.bot.storage.get_user_play_history = AsyncMock(return_value=[])
    interaction = SimpleNamespace(user=SimpleNamespace(id=1))
    asyncio.run(features.Features.last_heard.callback(cog, interaction, "song", show_everyone))
    assert defer.await_args.kwargs["ephemeral"] is not show_everyone
    assert reply.await_args.kwargs["ephemeral"] is not show_everyone
