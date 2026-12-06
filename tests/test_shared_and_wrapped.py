"""Tests for shared playlists and /wrapped."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

import cogs.wrapped as wrapped_cog
from core.storage import Storage, StorageError, StorageUnavailable, StoredTrack
from core.wrapped import WrappedRow, build_wrapped, rank_twins

TRACK = StoredTrack(uri="https://example.test/one", title="One", artist="Artist", duration_ms=60_000)


def with_store(tmp_path: Path, body):
    async def run():
        store = Storage(tmp_path / "t.db")
        store.start()
        try:
            await body(store)
        finally:
            await store.close()

    asyncio.run(run())


def test_resolve_playlist_checks_access(tmp_path: Path):
    async def body(store: Storage):
        await store.create_playlist(1, "mix", limit=10)
        await store.share_playlist(1, "mix", 2)
        [(playlist_id, owner_id, name)] = await store.list_shared_playlists(2)
        assert (owner_id, name) == (1, "mix")
        assert await store.resolve_playlist(2, "mix") == (1, "mix")
        assert await store.resolve_playlist(2, f"shared:{playlist_id}") == (1, "mix")
        for ref in ("mix", f"shared:{playlist_id}", "shared:999999"):
            with pytest.raises(StorageError, match="Playlist not found"):
                await store.resolve_playlist(3, ref)
        assert await store.list_playlists(2) == []
        await store.unshare_playlist(1, "mix", 2)
        with pytest.raises(StorageError):
            await store.resolve_playlist(2, f"shared:{playlist_id}")

    with_store(tmp_path, body)


def test_resolve_prefers_own_and_rejects_ambiguous_names(tmp_path: Path):
    async def body(store: Storage):
        for owner in (1, 2):
            await store.create_playlist(owner, "mix", limit=10)
            await store.share_playlist(owner, "mix", 3)
        with pytest.raises(StorageError, match="Several"):
            await store.resolve_playlist(3, "mix")
        await store.create_playlist(3, "mix", limit=10)
        assert await store.resolve_playlist(3, "mix") == (3, "mix")

    with_store(tmp_path, body)


def test_listening_is_recorded_for_wrapped_and_removed_on_reset(tmp_path: Path):
    async def body(store: Storage):
        year = datetime.now(UTC).year
        await store.record_user_listening_stats(1, "Song", "Band", 30_000)
        await store.record_user_listening_stats(1, "Song", "Band", 40_000)
        [row] = await store.get_wrapped_rows(1, year)
        assert (row.title, row.plays, row.listened_ms) == ("Song", 2, 70_000)
        assert await store.get_wrapped_rows(1, year + 1) == []
        assert await store.get_wrapped_listeners(2, year, ["band"]) == [(1, "band")]
        assert (await store.export_all_json())["user_wrapped_days"]
        await store.reset_user_data(1)
        assert await store.get_wrapped_rows(1, year) == []
        await store.record_user_listening_stats(1, "Song", "Band", 30_000)
        await store.delete_user_history(1)
        assert await store.get_wrapped_rows(1, year) == []

    with_store(tmp_path, body)


def row(day: str, title: str, artist: str, plays: int = 1, ms: int = 60_000) -> WrappedRow:
    return WrappedRow(day, title, artist, plays, ms, datetime.fromisoformat(day).timestamp())


def test_build_wrapped_summary():
    assert build_wrapped([]) is None
    data = build_wrapped(
        [row("2026-12-01", "A", "X", 6), row("2026-12-02", "B", "x", 3), row("2026-12-04", "C", "Y", 1, 500_000)]
    )
    assert data is not None
    assert (data.plays, data.unique_tracks, data.unique_artists) == (10, 3, 2)
    assert data.songs[0] == ("A", "X", 6)
    assert data.artists == [("X", 9), ("Y", 1)]
    assert data.first_song == ("A", "X", "2026-12-01")
    assert data.top_day == ("2026-12-04", 500_000)
    assert data.longest_streak == 2
    assert data.months == [(12, 620_000, "X")]
    assert data.personality[0] == "The Loyalist"


def test_rank_twins_orders_by_shared_artists():
    assert rank_twins(["X", "Y"], [(5, "y"), (6, "x"), (6, "y"), (7, "z")]) == [(6, ["X", "Y"]), (5, ["Y"])]


def run_command(monkeypatch, command, rows, *, guild=None, others=()):
    reply = AsyncMock()
    monkeypatch.setattr(wrapped_cog, "reply", reply)
    monkeypatch.setattr(wrapped_cog, "safe_defer", AsyncMock(return_value=True))
    bot = MagicMock()
    bot.storage.get_wrapped_rows = AsyncMock(side_effect=rows if isinstance(rows, Exception) else None, return_value=rows)
    bot.storage.get_wrapped_listeners = AsyncMock(return_value=list(others))
    cog = wrapped_cog.WrappedCog(bot)
    interaction = SimpleNamespace(user=SimpleNamespace(id=1, display_name="Sam"), guild=guild)
    asyncio.run(command.callback(cog, interaction, None, False))
    return reply.await_args.args[1]


@pytest.mark.parametrize("name", ["summary", "songs", "artists", "months", "twin"])
def test_every_subcommand_handles_empty_and_broken_storage(monkeypatch, name):
    command = getattr(wrapped_cog.WrappedCog, name)
    assert "No Wrapped data" in run_command(monkeypatch, command, [])
    assert run_command(monkeypatch, command, StorageUnavailable("x")) == wrapped_cog.messages.storage_unavailable()


@pytest.mark.parametrize("name", ["summary", "songs", "artists", "months"])
def test_subcommands_render_data(monkeypatch, name):
    text = run_command(monkeypatch, getattr(wrapped_cog.WrappedCog, name), [row("2026-12-01", "A_b", "X")])
    assert text.startswith("### Your")


def test_twin_skips_people_who_left_the_server(monkeypatch):
    guild = MagicMock()
    guild.get_member.return_value = None
    gone = discord.NotFound(SimpleNamespace(status=404, reason="x"), "x")
    guild.fetch_member = AsyncMock(side_effect=[gone, object()])
    rows = [row("2026-12-01", "A", "X"), row("2026-12-01", "B", "Y")]
    text = run_command(monkeypatch, wrapped_cog.WrappedCog.twin, rows, guild=guild, others=[(5, "x"), (5, "y"), (6, "x")])
    assert "<@6>" in text and "<@5>" not in text and "50%" in text
