"""Tests for the restricted music channel and playlist sharing errors."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import cogs.library as library
from cogs.features import Features
from cogs.requests import Requests
from core.storage import StorageError, StorageUnavailable
from utils.errors import BotUserError

RESTRICTED = [
    library.Library.favorites_play,
    library.Library.playlist_play,
    Features.playrandom,
    Features.mewsic_play,
    Features.karaoke,
    Requests.request_add,
    Requests.request_list,
    Requests.request_approve,
    Requests.request_reject,
]


def run_checks(command, channel_id, storage):
    interaction = SimpleNamespace(guild_id=1, channel_id=channel_id, client=SimpleNamespace(storage=storage))
    checks = [c for c in command.checks if "music_channel_only" in c.__qualname__]
    assert len(checks) == 1
    return asyncio.run(checks[0](interaction))


@pytest.mark.parametrize("command", RESTRICTED, ids=lambda c: c.qualified_name)
def test_restricted_channel_is_enforced(command):
    storage = SimpleNamespace(get_guild_settings=AsyncMock(return_value=SimpleNamespace(restrict_channel_id=10)))
    assert run_checks(command, 10, storage) is True
    with pytest.raises(BotUserError):
        run_checks(command, 11, storage)


def test_restriction_check_allows_command_when_storage_fails():
    storage = SimpleNamespace(get_guild_settings=AsyncMock(side_effect=StorageUnavailable("down")))
    assert run_checks(Features.karaoke, 11, storage) is True


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (StorageError("Playlist not found."), "Playlist not found."),
        (StorageUnavailable("internal detail"), library.messages.storage_unavailable()),
    ],
)
def test_share_reports_storage_errors(monkeypatch, error, expected):
    reply = AsyncMock()
    monkeypatch.setattr(library, "reply", reply)
    cog = MagicMock()
    cog.bot.storage.share_playlist = AsyncMock(side_effect=error)
    interaction = SimpleNamespace(user=SimpleNamespace(id=1))
    member = SimpleNamespace(id=2, bot=False)
    asyncio.run(library.Library.playlist_share.callback(cog, interaction, "mix", member))
    assert reply.await_args.args[1] == expected
