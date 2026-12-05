"""Tests for /grab and /reverse."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

import cogs.music as music
from core.queue import QueueItem, TrackQueue
from utils.ratelimit import get_command_category


def make_item(title: str) -> QueueItem:
    return QueueItem(track=None, title=title, duration_ms=1000, requester_id=1)


async def run_grab(monkeypatch, current, send_error=None):
    reply = AsyncMock()
    member = SimpleNamespace(send=AsyncMock(side_effect=send_error))
    monkeypatch.setattr(music, "reply", reply)
    monkeypatch.setattr(music, "safe_defer", AsyncMock(return_value=True))
    monkeypatch.setattr(music, "guild_member", lambda interaction: member)
    cog = MagicMock()
    cog.bot.registry.get.return_value = SimpleNamespace(current=current)
    await music.Music.grab.callback(cog, SimpleNamespace(guild_id=1))
    return member.send, reply.await_args.args[1]


def http_error(cls, status):
    return cls(SimpleNamespace(status=status, reason="error"), "error")


def test_grab_sends_escaped_title(monkeypatch):
    send, message = asyncio.run(run_grab(monkeypatch, make_item("a_b_c")))
    assert "a\\_b\\_c" in send.await_args.args[0]
    assert message == "Sent to your DMs."


def test_grab_nothing_playing(monkeypatch):
    send, message = asyncio.run(run_grab(monkeypatch, None))
    send.assert_not_awaited()
    assert message == music.messages.nothing_playing()


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (http_error(discord.Forbidden, 403), "privacy settings"),
        (http_error(discord.HTTPException, 500), "Try again"),
    ],
)
def test_grab_dm_failures(monkeypatch, error, expected):
    _, message = asyncio.run(run_grab(monkeypatch, make_item("Song"), error))
    assert expected in message


def test_reverse_order_and_rate_limit_bucket():
    queue = TrackQueue()
    for title in ("a", "b", "c"):
        queue.add(make_item(title))
    queue.reverse()
    assert [item.title for item in queue] == ["c", "b", "a"]
    assert get_command_category("reverse") == "queue"
