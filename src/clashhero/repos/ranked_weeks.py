"""Players' weekly ranked tournaments: the league each week was played in, and the attacks by the game's own
log, for what the bot's record of them (``legend_events``) lacks.

The league is noted with every read of a player (``services/collector.py``). What's missing for a suggested
lineup, or for a clan's rule about leagues, is looked up at the game (``services/ranked_lookup.py``)."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from clashhero.db import Database
from clashhero.services.battlelog import BATTLE_LAG
from clashhero.utils.ranked import is_legend_one
from clashhero.utils.seasons import (
    WEEK,
    legend_day_bounds,
    legend_day_id,
    monday_of,
    ranked_week,
    week_with,
)

DEFAULT_WEEKS = 4  # whose attacks count in a suggested lineup
MOST_WEEKS = 12
# A week the game had no league for is asked about again after this long.
ASK_AGAIN_AFTER = timedelta(days=1)
# How long after a week's end the game has it in its history, and its tournament as a player's last one. What
# is read before that may be old, so it's read again then.
HISTORY_LAG = timedelta(hours=1)
# ... and once more this long after its end, in case the log wasn't all there at first.
SETTLED_AFTER = timedelta(days=1)
# The bot follows a player's ranked attacks while its last one of them isn't older than this.
FOLLOWED_WITHIN = timedelta(days=3)

Attack = tuple[str, int, float]  # legend day, stars, destruction


@dataclass(frozen=True)
class Week:
    """A week of a player; ``attacks`` None: not looked up."""

    league: str | None = None
    attacks: tuple[Attack, ...] | None = None
    attacks_asked_at: datetime | None = None


def window(now: datetime, weeks: int) -> tuple[str, str]:
    """The first of the last ``weeks`` x 7 finished legend days, and the running one, which isn't among
    them: not everybody has made all their attacks yet."""
    today = legend_day_id(now)
    return (date.fromisoformat(today) - timedelta(weeks=weeks)).isoformat(), today


def league_of(weeks: Mapping[str, Week], week: str) -> str | None:
    """The league attacks below Legend League I were made in that week. When it isn't known: that of the
    nearest week it is known of, the earlier one of two; None without any."""
    known = {w: x.league for w, x in weeks.items() if x.league and not is_legend_one(x.league)}
    day = date.fromisoformat(week)
    nearest = min(known, key=lambda w: (abs(date.fromisoformat(w) - day), w), default=None)
    return known[nearest] if nearest else None


def whole(weeks: Mapping[str, Week], week: str) -> bool:
    """Whether the game's log of that week was read long enough after it ended to have all its attacks."""
    asked = weeks.get(week, Week()).attacks_asked_at
    return asked is not None and asked >= week_with(week).end + SETTLED_AFTER


# ------------------------------------------------------------------ saving


async def note_league(db: Database, tag: str, week: str, league: str) -> None:
    """The league a player is in, that week. Just after a week begins the API may still show the last
    one's: the last read of a week is right."""
    await db.execute(
        "INSERT INTO ranked_weeks (player_tag, week, league) VALUES (?, ?, ?) "
        "ON CONFLICT (player_tag, week) DO UPDATE SET league = excluded.league",
        (tag, week, league),
    )


async def save_leagues(db: Database, tag: str, leagues: Mapping[str, str | None], now: datetime) -> None:
    """Past weeks' leagues (week -> league) as the game says; None: it doesn't."""
    await db.executemany(
        "INSERT INTO ranked_weeks (player_tag, week, league, league_asked_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT (player_tag, week) DO UPDATE SET league = COALESCE(excluded.league, league), "
        "league_asked_at = excluded.league_asked_at",
        [(tag, week, league, now.astimezone(UTC).isoformat()) for week, league in leagues.items()],
    )


async def save_attacks(db: Database, tag: str, weeks: Mapping[str, Week], now: datetime) -> None:
    """Weeks as the game's logs have them, each whole: what was stored of it is replaced."""
    await db.executemany(
        "INSERT INTO ranked_weeks (player_tag, week, league, attacks, attacks_asked_at) "
        "VALUES (?, ?, ?, ?, ?) ON CONFLICT (player_tag, week) DO UPDATE SET "
        "league = COALESCE(excluded.league, league), attacks = excluded.attacks, "
        "attacks_asked_at = excluded.attacks_asked_at",
        [
            (tag, week, w.league, json.dumps(w.attacks or ()), now.astimezone(UTC).isoformat())
            for week, w in weeks.items()
        ],
    )


# ------------------------------------------------------------------ reading


async def load(db: Database, tags: Iterable[str]) -> dict[str, dict[str, Week]]:
    """tag -> week -> what is known of it."""
    out: dict[str, dict[str, Week]] = {}
    for r in await db.fetchall(
        "SELECT * FROM ranked_weeks WHERE player_tag IN (SELECT value FROM json_each(?))",
        (json.dumps(list(tags)),),
    ):
        attacks, asked = r["attacks"], r["attacks_asked_at"]
        out.setdefault(r["player_tag"], {})[r["week"]] = Week(
            r["league"],
            None if attacks is None else tuple((day, stars, pct) for day, stars, pct in json.loads(attacks)),
            datetime.fromisoformat(asked) if asked else None,
        )
    return out


async def looked_up_leagues(db: Database, tags: Iterable[str], now: datetime) -> dict[str, str]:
    """tag -> the league they're in, for players whose last read was a look-up: the bot doesn't follow them,
    or no longer."""
    return {
        r["player_tag"]: r["league"]
        for r in await db.fetchall(
            "SELECT w.player_tag, w.league FROM ranked_weeks w LEFT JOIN players p USING (player_tag) "
            "WHERE w.week = ? AND w.league IS NOT NULL AND w.attacks_asked_at > COALESCE(p.updated_at, '') "
            "AND w.player_tag IN (SELECT value FROM json_each(?))",
            (ranked_week(now).id, json.dumps(list(tags))),
        )
    }


def last_four(now: datetime) -> list[str]:
    """The four weeks whose best league counts for a clan's rules; the running one is the last."""
    return [(ranked_week(now).start - n * WEEK).date().isoformat() for n in (3, 2, 1, 0)]


def _over(now: datetime) -> list[str]:
    """Those of them that the game has in its history."""
    return [week for week in last_four(now) if week < ranked_week(now - HISTORY_LAG).id]


async def unsure_leagues(db: Database, tags: Iterable[str], now: datetime) -> set[str]:
    """Who may have been in a higher league during the last four weeks: the bot doesn't know all of them,
    and hasn't asked the game. If that had no league for a week just after its end, it's asked once more. (In
    the first hour, it doesn't have the week yet.)"""
    tags, over = set(tags), _over(now)
    lately, settled = (now - ASK_AGAIN_AFTER).astimezone(UTC).isoformat(), (WEEK + SETTLED_AFTER).days
    rows = await db.fetchall(
        "SELECT player_tag FROM ranked_weeks WHERE week >= ? AND week <= ? "
        "AND (league IS NOT NULL OR league_asked_at > MAX(?, date(week, '+7 days') || 'T06:00:00+00:00') "
        "OR league_asked_at >= date(week, ?) || 'T05:00:00+00:00') "
        "AND player_tag IN (SELECT value FROM json_each(?)) GROUP BY player_tag HAVING COUNT(*) = ?",
        (over[0], over[-1], lately, f"+{settled} days", json.dumps(list(tags)), len(over)),
    )
    return tags - {r["player_tag"] for r in rows}


async def save_last_four(db: Database, tag: str, leagues: Mapping[str, str], now: datetime) -> None:
    """Their leagues of the last four weeks by the game's history. What the bot read itself stays."""
    known = (await load(db, [tag])).get(tag, {})
    unread = [week for week in _over(now) if not known.get(week, Week()).league]
    await save_leagues(db, tag, {week: leagues.get(week) for week in unread}, now)


async def recorded(db: Database, tags: Iterable[str], first: str, before: str) -> list[Any]:
    """The bot's own record of these players' ranked attacks, from legend day ``first`` until the one
    before ``before``."""
    return await db.fetchall(
        "SELECT player_tag, legend_day, battle_type, stars, destruction FROM legend_events "
        "WHERE kind = 'attack' AND stars IS NOT NULL AND legend_day >= ? AND legend_day < ? "
        "AND player_tag IN (SELECT value FROM json_each(?))",
        (first, before, json.dumps(list(tags))),
    )


async def gaps(
    db: Database, tags: Iterable[str], weeks: int, now: datetime
) -> tuple[dict[str, set[str]], set[str]]:
    """What to look up for a suggestion that counts the last ``weeks`` weeks: tag -> the past weeks with
    attacks below Legend League I whose league isn't known, and the players whose last tournaments are to
    be read: after every legend day, or once a week when the bot follows their attacks itself (once last
    week's are all there)."""
    tags = list(tags)
    first, today = window(now, weeks)
    lately = (date.fromisoformat(today) - FOLLOWED_WITHIN).isoformat()
    running = ranked_week(now - HISTORY_LAG)  # it and later ones aren't in the history yet
    asked = {
        (r["player_tag"], r["week"])
        for r in await db.fetchall(
            "SELECT player_tag, week FROM ranked_weeks WHERE league_asked_at > ? "
            "AND player_tag IN (SELECT value FROM json_each(?))",
            ((now - ASK_AGAIN_AFTER).astimezone(UTC).isoformat(), json.dumps(tags)),
        )
    }
    known = await load(db, tags)
    unknown: dict[str, set[str]] = {}
    followed = set()

    def note(tag: str, week: str) -> None:
        if monday_of(first) <= week < running.id and (tag, week) not in asked:
            unknown.setdefault(tag, set()).add(week)

    for tag, its_weeks in known.items():
        for week, there in its_weeks.items():
            if there.attacks and not there.league:
                note(tag, week)
    for r in await recorded(db, tags, first, today):
        tag, week = r["player_tag"], monday_of(r["legend_day"])
        if r["legend_day"] >= lately:
            followed.add(tag)
        league = known.get(tag, {}).get(week, Week()).league
        if r["battle_type"] != "legend" and (not league or is_legend_one(league)):
            note(tag, week)
    unread, last_week = set(), (running.start - timedelta(weeks=1)).date().isoformat()
    weekly = running.start + HISTORY_LAG
    daily = legend_day_bounds(now - BATTLE_LAG)[0] + BATTLE_LAG  # the game's log has the day's battles then
    for tag in tags:
        there = known.get(tag, {})
        read_at = max((w.attacks_asked_at for w in there.values() if w.attacks_asked_at), default=None)
        enough = tag in followed and whole(there, last_week)
        if read_at is None or read_at < (weekly if enough else max(weekly, daily)):
            unread.add(tag)
    return unknown, unread
