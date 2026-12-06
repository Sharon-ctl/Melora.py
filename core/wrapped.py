"""Pure calculations behind /wrapped."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta

TWIN_ARTISTS = 20


@dataclass(frozen=True)
class WrappedRow:
    """One user's plays of one track on one UTC day."""

    day: str
    title: str
    artist: str
    plays: int
    listened_ms: int
    first_played_at: float


@dataclass(frozen=True)
class Wrapped:
    total_ms: int
    plays: int
    unique_tracks: int
    unique_artists: int
    songs: list[tuple[str, str, int]]
    artists: list[tuple[str, int]]
    months: list[tuple[int, int, str]]
    first_song: tuple[str, str, str]
    top_day: tuple[str, int]
    longest_streak: int
    personality: tuple[str, str]
    twin_artists: list[str]


def _longest_streak(days: set[str]) -> int:
    ordered = sorted(date.fromisoformat(day) for day in days)
    best = run = 0
    previous: date | None = None
    for current in ordered:
        run = run + 1 if previous is not None and current - previous == timedelta(days=1) else 1
        best = max(best, run)
        previous = current
    return best


def _personality(plays: int, unique_tracks: int, top_artist_plays: int) -> tuple[str, str]:
    if plays < 10:
        return "Warming Up", "Play a few more songs to unlock your listening style."
    if top_artist_plays * 2 >= plays:
        return "The Loyalist", "At least half of your plays went to one artist."
    if unique_tracks * 4 >= plays * 3:
        return "The Explorer", "You rarely play the same song twice."
    if unique_tracks * 3 <= plays:
        return "The Repeater", "When you like a song, you play it again and again."
    return "The All-Rounder", "A balance of old favorites and new finds."


def build_wrapped(rows: Sequence[WrappedRow]) -> Wrapped | None:
    """Summarize a year of rows, or None when there is nothing to show."""
    if not rows:
        return None
    songs: Counter[tuple[str, str]] = Counter()
    artists: Counter[str] = Counter()
    artist_names: dict[str, str] = {}
    day_ms: Counter[str] = Counter()
    month_ms: Counter[int] = Counter()
    month_artists: dict[int, Counter[str]] = {}
    for row in rows:
        month = int(row.day[5:7])
        songs[(row.title, row.artist)] += row.plays
        day_ms[row.day] += row.listened_ms
        month_ms[month] += row.listened_ms
        if row.artist:
            key = row.artist.casefold()
            artist_names.setdefault(key, row.artist)
            artists[key] += row.plays
            month_artists.setdefault(month, Counter())[key] += row.plays

    def ranked(counter: Counter[str]) -> list[tuple[str, int]]:
        return sorted(counter.items(), key=lambda item: (-item[1], item[0]))

    top_songs = sorted(songs.items(), key=lambda item: (-item[1], item[0]))
    top_artists = ranked(artists)
    first = min(rows, key=lambda row: row.first_played_at)
    plays = sum(songs.values())
    top_day = min(day_ms.items(), key=lambda item: (-item[1], item[0]))
    return Wrapped(
        total_ms=sum(day_ms.values()),
        plays=plays,
        unique_tracks=len(songs),
        unique_artists=len(artists),
        songs=[(title, artist, count) for (title, artist), count in top_songs[:10]],
        artists=[(artist_names[key], count) for key, count in top_artists[:10]],
        months=[
            (month, ms, artist_names[ranked(month_artists[month])[0][0]] if month in month_artists else "")
            for month, ms in sorted(month_ms.items())
        ],
        first_song=(first.title, first.artist, first.day),
        top_day=top_day,
        longest_streak=_longest_streak(set(day_ms)),
        personality=_personality(plays, len(songs), top_artists[0][1] if top_artists else 0),
        twin_artists=[artist_names[key] for key, _ in top_artists[:TWIN_ARTISTS]],
    )


def rank_twins(my_artists: Sequence[str], others: Sequence[tuple[int, str]]) -> list[tuple[int, list[str]]]:
    """Order other listeners by how many of my top artists they also played.

    ``others`` holds (user_id, casefolded artist). Shared artists keep my ranking.
    """
    shared: dict[int, set[str]] = {}
    for user_id, artist in others:
        shared.setdefault(user_id, set()).add(artist)
    result = [(user_id, [a for a in my_artists if a.casefold() in found]) for user_id, found in shared.items()]
    return sorted((item for item in result if item[1]), key=lambda item: (-len(item[1]), item[0]))
