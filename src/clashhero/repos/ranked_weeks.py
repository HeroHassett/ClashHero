"""Players' weekly ranked tournaments: the league each week was played in, and the attacks by the game's own
log, for what the bot's record of them (``legend_events``) lacks.

The league is noted with every read of a player (``services/collector.py``). What's missing for a suggested
lineup is looked up at the game (``services/ranked_lookup.py``)."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from clashhero.db import Database
from clashhero.services.battlelog import BATTLE_LAG
from clashhero.utils.ranked import is_legend_one
from clashhero.utils.seasons import legend_day_bounds, legend_day_id, monday_of, ranked_week

DEFAULT_WEEKS = 4  # whose attacks count in a suggested lineup
MOST_WEEKS = 12
# A week the game had no league for is asked about again after this long.
ASK_AGAIN_AFTER = timedelta(days=1)
# How long after its end a week is looked for in the game's history.
HISTORY_LAG = timedelta(hours=1)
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
    be read: once a week, or after every legend day while the bot doesn't follow their attacks itself."""
    tags = list(tags)
    first, today = window(now, weeks)
    lately = (date.fromisoformat(today) - FOLLOWED_WITHIN).isoformat()
    over = ranked_week(now - HISTORY_LAG).id  # this week and later ones aren't in the history yet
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
        if monday_of(first) <= week < over and (tag, week) not in asked:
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
    unread, at = set(), now - BATTLE_LAG  # the game's log has all battles until then
    for tag in tags:
        since = ranked_week(at).start if tag in followed else legend_day_bounds(at)[0]
        asked_at = known.get(tag, {}).get(ranked_week(now).id, Week()).attacks_asked_at
        if asked_at is None or asked_at < since + BATTLE_LAG:
            unread.add(tag)
    return unknown, unread
