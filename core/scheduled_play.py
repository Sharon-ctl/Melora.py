"""Time-limited scheduled join-and-play manager.

All queued entries store plain IDs and lightweight immutable track specs only
(never Discord objects or long-lived Lavalink track handles). A single central
min-heap loop dispatches due entries with bounded concurrency so hundreds of
guilds do not spawn one sleeping task per schedule.
"""
from __future__ import annotations

import asyncio
import heapq
import logging
import re
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands

from core.queue import QueueItem
from utils import messages
from utils.errors import BotUserError
from utils.text import clean, truncate

if TYPE_CHECKING:
    from main import MusicBot

log = logging.getLogger(__name__)

MIN_SCHEDULE_DELAY_SECONDS = 1.0
MAX_SCHEDULE_DELAY_SECONDS = 24 * 3600.0
MAX_SCHEDULES_PER_GUILD = 10
MAX_TOTAL_SCHEDULES = 500
MAX_EXECUTION_CONCURRENCY = 16
MAX_TRACKS_PER_SCHEDULE = 250
MAX_AUTOCOMPLETE_CHOICES = 8

_CLOCK_12H_RE = re.compile(r"^\s*(0?[1-9]|1[0-2])(?::([0-5]\d)(?::([0-5]\d))?)?\s*(am|pm)\s*$", re.IGNORECASE)
_CLOCK_24H_RE = re.compile(r"^\s*([01]?\d|2[0-3]):([0-5]\d)(?::([0-5]\d))?\s*$")
_REL_PREFIX_RE = re.compile(r"^\s*(?:in\s+)?", re.IGNORECASE)
_REL_TOKEN_RE = re.compile(r"(\d+)\s*(hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)", re.IGNORECASE)
_REL_FULL_RE = re.compile(
    r"^\s*(?:in\s+)?(?:\d+\s*(?:hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)\s*)+$",
    re.IGNORECASE,
)

_QUICK_RELATIVE_CHOICES: tuple[tuple[str, str], ...] = (
    ("in 5m", "in 5m"),
    ("in 15m", "in 15m"),
    ("in 30m", "in 30m"),
    ("in 1h", "in 1h"),
)


@dataclass(frozen=True, slots=True)
class ParsedJoinTime:
    """Validated target time for a scheduled join-and-play request."""

    target_epoch: float
    delay_seconds: float
    label: str

    @property
    def unix_ts(self) -> int:
        return int(round(self.target_epoch))


@dataclass(frozen=True, slots=True)
class ScheduledTrack:
    """Minimal serializable track descriptor with no Discord or Lavalink objects."""

    title: str
    artist: str
    uri: str
    query: str
    duration_ms: int
    is_stream: bool
    requester_id: int
    isrc: str | None = None
    artwork_url: str | None = None
    spotify_metadata: dict[str, Any] | None = None
    from_play_command: bool = False

    @classmethod
    def from_queue_item(cls, item: QueueItem) -> ScheduledTrack:
        meta = dict(item.spotify_metadata) if item.spotify_metadata else None
        if meta and isinstance(meta.get("artists"), list):
            meta["artists"] = list(meta["artists"])
        return cls(
            title=clean(item.title)[:200] or "Unknown title",
            artist=clean(item.artist)[:100],
            uri=str(item.uri or "")[:500],
            query=str(item.query or item.uri or "")[:500],
            duration_ms=max(0, int(item.duration_ms or 0)),
            is_stream=bool(item.is_stream),
            requester_id=int(item.requester_id or 0),
            isrc=item.isrc,
            artwork_url=item.artwork_url,
            spotify_metadata=meta,
            from_play_command=bool(getattr(item, "from_play_command", False)),
        )

    def to_queue_item(self, requester_avatar_url: str | None = None) -> QueueItem:
        meta = dict(self.spotify_metadata) if self.spotify_metadata else None
        if meta and isinstance(meta.get("artists"), list):
            meta["artists"] = list(meta["artists"])
        return QueueItem(
            track=None,
            title=self.title,
            duration_ms=self.duration_ms,
            requester_id=self.requester_id,
            is_stream=self.is_stream,
            query=self.query or self.uri,
            artist=self.artist,
            uri=self.uri,
            isrc=self.isrc,
            spotify_metadata=meta,
            artwork_url=self.artwork_url,
            requester_avatar_url=requester_avatar_url,
            from_play_command=self.from_play_command,
        )


@dataclass(slots=True)
class ScheduledPlay:
    """One pending scheduled join-and-play entry. Stores IDs only."""

    schedule_id: int
    guild_id: int
    voice_channel_id: int
    text_channel_id: int
    requester_id: int
    requester_avatar_url: str | None
    action: str
    tracks: tuple[ScheduledTrack, ...]
    target_epoch: float
    deadline_monotonic: float
    label: str
    insert_position: int = 1
    collection_name: str | None = None
    continuous_random: bool = False
    random_source: str = "history"
    cancelled: bool = False

    @property
    def summary_title(self) -> str:
        if self.collection_name:
            return truncate(self.collection_name, 50)
        if self.tracks:
            return truncate(self.tracks[0].title, 50)
        return "Scheduled track"


def _format_delay_short(seconds: float) -> str:
    total = max(1, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours and minutes:
        return f"{hours}h {minutes}m"
    if hours:
        return f"{hours}h"
    if minutes:
        return f"{minutes}m"
    return f"{secs}s"


def _format_12h(hour_24: int, minute: int, second: int = 0) -> str:
    period = "AM" if hour_24 < 12 else "PM"
    hour_12 = hour_24 % 12
    if hour_12 == 0:
        hour_12 = 12
    if second:
        return f"{hour_12:02d}:{minute:02d}:{second:02d} {period}"
    return f"{hour_12:02d}:{minute:02d} {period}"


def _now_local(now: datetime | None = None) -> datetime:
    if now is not None:
        return now if now.tzinfo is not None else now.astimezone()
    return datetime.now().astimezone()


def _next_clock_occurrence(hour_24: int, minute: int, second: int, now: datetime) -> datetime:
    candidate = now.replace(hour=hour_24, minute=minute, second=second, microsecond=0)
    if (candidate - now).total_seconds() < MIN_SCHEDULE_DELAY_SECONDS:
        candidate = candidate + timedelta(days=1)
    return candidate


def parse_join_time(raw: str, *, now: datetime | None = None) -> ParsedJoinTime:
    """Parse a user-supplied join time (12h clock, 24h clock with optional seconds, or relative delay).

    Accepted examples: '08:00 AM', '11:45:30 PM', '8pm', '11:45:30', '20:00', '15m', '1m 30s'.
    Always bounded between MIN_SCHEDULE_DELAY_SECONDS and MAX_SCHEDULE_DELAY_SECONDS.
    """
    text = clean(raw)
    if not text or len(text) > 32:
        raise BotUserError(messages.invalid_join_time())

    local_now = _now_local(now)

    match_12 = _CLOCK_12H_RE.match(text)
    if match_12:
        hour = int(match_12.group(1))
        minute = int(match_12.group(2) or "0")
        second = int(match_12.group(3) or "0")
        period = match_12.group(4).upper()
        if period == "AM":
            hour_24 = 0 if hour == 12 else hour
        else:
            hour_24 = 12 if hour == 12 else hour + 12
        target_dt = _next_clock_occurrence(hour_24, minute, second, local_now)
        delay = (target_dt - local_now).total_seconds()
        if delay > MAX_SCHEDULE_DELAY_SECONDS + 3600.0:
            raise BotUserError(messages.join_time_too_far(int(MAX_SCHEDULE_DELAY_SECONDS // 3600)))
        return ParsedJoinTime(
            target_epoch=target_dt.timestamp(),
            delay_seconds=delay,
            label=_format_12h(hour_24, minute, second),
        )

    match_24 = _CLOCK_24H_RE.match(text)
    if match_24:
        hour_24 = int(match_24.group(1))
        minute = int(match_24.group(2))
        second = int(match_24.group(3) or "0")
        target_dt = _next_clock_occurrence(hour_24, minute, second, local_now)
        delay = (target_dt - local_now).total_seconds()
        if delay > MAX_SCHEDULE_DELAY_SECONDS + 3600.0:
            raise BotUserError(messages.join_time_too_far(int(MAX_SCHEDULE_DELAY_SECONDS // 3600)))
        return ParsedJoinTime(
            target_epoch=target_dt.timestamp(),
            delay_seconds=delay,
            label=_format_12h(hour_24, minute, second),
        )

    if _REL_FULL_RE.match(text):
        stripped = _REL_PREFIX_RE.sub("", text)
        total_seconds = 0
        for num_str, unit in _REL_TOKEN_RE.findall(stripped):
            amount = int(num_str)
            u = unit.lower()
            if u.startswith("h"):
                total_seconds += amount * 3600
            elif u.startswith("m"):
                total_seconds += amount * 60
            else:
                total_seconds += amount
        if total_seconds < MIN_SCHEDULE_DELAY_SECONDS:
            raise BotUserError(messages.join_time_too_soon(int(MIN_SCHEDULE_DELAY_SECONDS)))
        if total_seconds > MAX_SCHEDULE_DELAY_SECONDS:
            raise BotUserError(messages.join_time_too_far(int(MAX_SCHEDULE_DELAY_SECONDS // 3600)))
        target_dt = local_now + timedelta(seconds=total_seconds)
        return ParsedJoinTime(
            target_epoch=target_dt.timestamp(),
            delay_seconds=float(total_seconds),
            label=_format_12h(target_dt.hour, target_dt.minute, target_dt.second),
        )

    raise BotUserError(messages.invalid_join_time())


def build_join_time_choices(current: str, *, now: datetime | None = None) -> list[app_commands.Choice[str]]:
    """Build a short, minimal list (up to 8) of ASCII autocomplete choices for join_time."""
    local_now = _now_local(now)
    typed = clean(current).lower()
    choices: list[app_commands.Choice[str]] = []
    seen_values: set[str] = set()

    def _add(name: str, value: str) -> None:
        if len(choices) >= MAX_AUTOCOMPLETE_CHOICES or value in seen_values:
            return
        seen_values.add(value)
        choices.append(app_commands.Choice(name=clean(name)[:100], value=value[:32]))

    # Empty input: 4 quick relative delays + 2 upcoming half-hour times (6 total).
    if not typed:
        for label, val in _QUICK_RELATIVE_CHOICES:
            _add(label, val)
        base_minute = ((local_now.minute // 30) + 1) * 30
        if base_minute >= 60:
            slot = local_now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        else:
            slot = local_now.replace(minute=base_minute, second=0, microsecond=0)
        for _ in range(2):
            label = _format_12h(slot.hour, slot.minute)
            _add(label, label)
            slot += timedelta(minutes=30)
        return choices

    # Exact valid time typed by the user goes first.
    try:
        parsed = parse_join_time(typed, now=local_now)
        _add(parsed.label, parsed.label)
    except BotUserError:
        log.debug("Autocomplete join_time partial input ignored")

    # Partial clock input: HH, HH:MM, or HH:MM:SS.
    hms_match = re.match(r"^(0?\d|1\d|2[0-3])(?::([0-5]?\d?)(?::([0-5]?\d?))?)?$", typed)
    if hms_match:
        h_raw = int(hms_match.group(1))
        m_raw = hms_match.group(2)
        s_raw = hms_match.group(3)
        sec = int(s_raw) if (s_raw and len(s_raw) == 2) else 0
        if 1 <= h_raw <= 12:
            if m_raw and len(m_raw) == 2:
                minutes_list = [int(m_raw)]
            elif m_raw and len(m_raw) == 1:
                minutes_list = [int(m_raw) * 10]
            else:
                minutes_list = [0, 30]
            for minute in minutes_list:
                for period in ("AM", "PM"):
                    h24 = (0 if h_raw == 12 else h_raw) if period == "AM" else (12 if h_raw == 12 else h_raw + 12)
                    label = _format_12h(h24, minute, sec)
                    _add(label, label)
            return choices[:MAX_AUTOCOMPLETE_CHOICES]
        if h_raw == 0:
            minute = int(m_raw) if (m_raw and len(m_raw) == 2) else 0
            label = _format_12h(0, minute, sec)
            _add(label, label)
            return choices[:MAX_AUTOCOMPLETE_CHOICES]
        if 13 <= h_raw <= 23:
            minute = int(m_raw) if (m_raw and len(m_raw) == 2) else 0
            label = _format_12h(h_raw, minute, sec)
            _add(label, label)
            return choices[:MAX_AUTOCOMPLETE_CHOICES]

    # Matching quick relative options.
    for label, val in _QUICK_RELATIVE_CHOICES:
        if typed in label.lower() or typed in val.lower():
            _add(label, val)

    # Matching upcoming hourly slots (kept compact).
    slot = local_now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    for _ in range(24):
        if len(choices) >= MAX_AUTOCOMPLETE_CHOICES:
            break
        label = _format_12h(slot.hour, slot.minute)
        alt_24 = f"{slot.hour:02d}:{slot.minute:02d}"
        if typed in label.lower() or typed in alt_24:
            _add(label, label)
        slot += timedelta(hours=1)

    return choices[:MAX_AUTOCOMPLETE_CHOICES]


class ScheduledPlayManager:
    """Central min-heap scheduler for delayed voice join-and-play actions."""

    def __init__(self, bot: MusicBot) -> None:
        self._bot = bot
        self._entries: dict[int, ScheduledPlay] = {}
        self._guild_index: dict[int, set[int]] = {}
        # Heap elements: (deadline_monotonic, schedule_id)
        self._heap: list[tuple[float, int]] = []
        self._next_id = 1
        self._wakeup = asyncio.Event()
        self._stopped = False
        self._task: asyncio.Task[None] | None = None
        self._exec_sem = asyncio.Semaphore(MAX_EXECUTION_CONCURRENCY)
        self._inflight: set[asyncio.Task[None]] = set()

    def start(self) -> None:
        self._stopped = False
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(self.run(), name="scheduled-play-loop")

    def stop(self) -> None:
        self._stopped = True
        self._wakeup.set()
        if self._task is not None and not self._task.done():
            self._task.cancel()
        for task in list(self._inflight):
            if not task.done():
                task.cancel()

    async def wait_closed(self, timeout: float = 5.0) -> None:
        tasks = [t for t in (self._task, *self._inflight) if t is not None and not t.done()]
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=timeout)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.wait(pending, timeout=1.0)
        self._entries.clear()
        self._guild_index.clear()
        self._heap.clear()
        self._inflight.clear()

    @property
    def total_count(self) -> int:
        return len(self._entries)

    def guild_count(self, guild_id: int) -> int:
        return len(self._guild_index.get(guild_id, ()))

    def list_guild(self, guild_id: int) -> list[ScheduledPlay]:
        ids = self._guild_index.get(guild_id)
        if not ids:
            return []
        entries = [self._entries[sid] for sid in ids if sid in self._entries and not self._entries[sid].cancelled]
        entries.sort(key=lambda e: e.target_epoch)
        return entries

    def schedule(
        self,
        *,
        guild_id: int,
        voice_channel_id: int,
        text_channel_id: int,
        requester_id: int,
        requester_avatar_url: str | None,
        action: str,
        items: Sequence[QueueItem],
        parsed_time: ParsedJoinTime,
        insert_position: int = 1,
        collection_name: str | None = None,
        continuous_random: bool = False,
        random_source: str = "history",
    ) -> ScheduledPlay:
        if self._stopped:
            raise BotUserError(messages.server_busy())
        if not items:
            raise BotUserError(messages.no_matches())
        if self.total_count >= MAX_TOTAL_SCHEDULES:
            raise BotUserError(messages.schedule_global_limit())
        if self.guild_count(guild_id) >= MAX_SCHEDULES_PER_GUILD:
            raise BotUserError(messages.schedule_guild_limit(MAX_SCHEDULES_PER_GUILD))

        bounded_items = items[:MAX_TRACKS_PER_SCHEDULE]
        tracks = tuple(ScheduledTrack.from_queue_item(i) for i in bounded_items)
        schedule_id = self._next_id
        self._next_id += 1
        deadline = time.monotonic() + parsed_time.delay_seconds

        entry = ScheduledPlay(
            schedule_id=schedule_id,
            guild_id=guild_id,
            voice_channel_id=voice_channel_id,
            text_channel_id=text_channel_id,
            requester_id=requester_id,
            requester_avatar_url=requester_avatar_url,
            action=action,
            tracks=tracks,
            target_epoch=parsed_time.target_epoch,
            deadline_monotonic=deadline,
            label=parsed_time.label,
            insert_position=insert_position,
            collection_name=collection_name,
            continuous_random=continuous_random,
            random_source=random_source,
        )
        self._entries[schedule_id] = entry
        self._guild_index.setdefault(guild_id, set()).add(schedule_id)
        heapq.heappush(self._heap, (deadline, schedule_id))
        self._compact_if_needed()
        self._wakeup.set()
        log.info(
            "guild=%s scheduled #%s action=%s channel=%s in %.1fs",
            guild_id,
            schedule_id,
            action,
            voice_channel_id,
            parsed_time.delay_seconds,
        )
        return entry

    def _remove_entry(self, schedule_id: int, *, cancelled: bool = True) -> ScheduledPlay | None:
        entry = self._entries.pop(schedule_id, None)
        if entry is None:
            return None
        if cancelled:
            entry.cancelled = True
        gset = self._guild_index.get(entry.guild_id)
        if gset is not None:
            gset.discard(schedule_id)
            if not gset:
                del self._guild_index[entry.guild_id]
        return entry

    def cancel(self, guild_id: int, schedule_id: int) -> ScheduledPlay | None:
        entry = self._entries.get(schedule_id)
        if entry is None or entry.guild_id != guild_id:
            return None
        removed = self._remove_entry(schedule_id)
        self._compact_if_needed()
        self._wakeup.set()
        return removed

    def cancel_guild(self, guild_id: int) -> int:
        ids = list(self._guild_index.get(guild_id, ()))
        for sid in ids:
            self._remove_entry(sid)
        if ids:
            self._compact_if_needed()
            self._wakeup.set()
        return len(ids)

    def cancel_channel(self, guild_id: int, channel_id: int) -> int:
        ids = [
            sid
            for sid in list(self._guild_index.get(guild_id, ()))
            if sid in self._entries and self._entries[sid].voice_channel_id == channel_id
        ]
        for sid in ids:
            self._remove_entry(sid)
        if ids:
            self._compact_if_needed()
            self._wakeup.set()
        return len(ids)

    def _compact_if_needed(self) -> None:
        if len(self._heap) <= max(64, len(self._entries) * 2):
            return
        self._heap = [(deadline, sid) for deadline, sid in self._heap if sid in self._entries]
        heapq.heapify(self._heap)

    async def run(self) -> None:
        while not self._stopped:
            try:
                while self._heap and self._heap[0][1] not in self._entries:
                    heapq.heappop(self._heap)

                if not self._heap:
                    self._wakeup.clear()
                    await self._wakeup.wait()
                    continue

                now_mono = time.monotonic()
                deadline, sid = self._heap[0]
                if deadline <= now_mono:
                    heapq.heappop(self._heap)
                    entry = self._remove_entry(sid, cancelled=False)
                    if entry is not None and not entry.cancelled:
                        self._dispatch(entry)
                    continue

                wait_s = max(0.0, deadline - now_mono)
                self._wakeup.clear()
                try:
                    await asyncio.wait_for(self._wakeup.wait(), timeout=wait_s)
                except TimeoutError:
                    continue
            except asyncio.CancelledError:
                break
            except Exception:
                log.exception("ScheduledPlayManager loop error; continuing")
                await asyncio.sleep(0.5)

    def _dispatch(self, entry: ScheduledPlay) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            log.debug("guild=%s dropped scheduled #%s (no running loop)", entry.guild_id, entry.schedule_id)
            return
        task = loop.create_task(self._execute_safe(entry), name=f"sched-play-{entry.guild_id}-{entry.schedule_id}")
        self._inflight.add(task)
        task.add_done_callback(self._inflight.discard)

    async def _notify_text(self, channel_id: int, text: str) -> None:
        backend = getattr(self._bot, "backend", None)
        if backend is None or not channel_id:
            return
        try:
            await backend.notify(channel_id, text)
        except Exception as exc:
            log.debug("Scheduled play notice failed for channel=%s: %s", channel_id, type(exc).__name__)

    async def _execute_safe(self, entry: ScheduledPlay) -> None:
        try:
            async with self._exec_sem:
                await self._execute(entry)
        except asyncio.CancelledError:
            raise
        except BotUserError as exc:
            await self._notify_text(entry.text_channel_id, exc.message)
        except Exception as exc:
            log.warning(
                "guild=%s scheduled #%s failed: %s",
                entry.guild_id,
                entry.schedule_id,
                type(exc).__name__,
            )
            await self._notify_text(entry.text_channel_id, messages.scheduled_play_failed(entry.summary_title))

    async def _execute(self, entry: ScheduledPlay) -> None:
        if self._stopped or entry.cancelled:
            return

        guild = self._bot.get_guild(entry.guild_id)
        if guild is None:
            log.info("guild=%s scheduled #%s skipped: guild no longer available", entry.guild_id, entry.schedule_id)
            return

        channel = guild.get_channel(entry.voice_channel_id)
        if not isinstance(channel, discord.VoiceChannel):
            await self._notify_text(entry.text_channel_id, messages.scheduled_channel_missing(entry.summary_title))
            return

        me = guild.me
        if isinstance(me, discord.Member):
            perms = channel.permissions_for(me)
            if not (perms.view_channel and perms.connect and perms.speak):
                await self._notify_text(entry.text_channel_id, messages.missing_voice_permissions())
                return

        registry = self._bot.registry
        backend = self._bot.backend
        existing = registry.get(entry.guild_id)
        if (
            existing is not None
            and existing.voice_channel_id != entry.voice_channel_id
            and backend.voice_connected(entry.guild_id, existing.voice_channel_id)
        ):
            await self._notify_text(
                entry.text_channel_id,
                messages.scheduled_channel_busy(entry.summary_title, existing.voice_channel_id),
            )
            return

        items = [track.to_queue_item(requester_avatar_url=entry.requester_avatar_url) for track in entry.tracks]
        if not items:
            return

        had_player = existing is not None
        try:
            player = await registry.get_or_create(entry.guild_id, entry.voice_channel_id, entry.text_channel_id)
            if entry.action == "insert":
                await player.insert(items[0], entry.insert_position)
            elif entry.action == "playnext":
                await player.insert(items[0], 1)
            elif entry.action == "playinstant":
                await player.play_instant(items[0])
            else:
                await player.enqueue(items)
                if entry.action == "playrandom":
                    player.set_random_play(
                        entry.continuous_random,
                        source=entry.random_source,
                        user_id=entry.requester_id,
                    )
        except Exception:
            if not had_player:
                p = registry.get(entry.guild_id)
                if p is not None and p.current is None and len(p.queue) == 0:
                    await registry.destroy(entry.guild_id, "scheduled_play_failed")
            raise

        humans = backend.humans_in_channel(entry.guild_id, entry.voice_channel_id)
        if humans == 0 and not player.is_247 and not player.has_timer("alone"):
            player.start_timer("alone", self._bot.cfg.alone_timeout, "alone")

        await self._notify_text(entry.text_channel_id, messages.scheduled_play_started(entry.summary_title))


def to_scheduled_items(items: Iterable[QueueItem]) -> list[QueueItem]:
    """Return a bounded list of items suitable for scheduling."""
    return list(items)[:MAX_TRACKS_PER_SCHEDULE]
