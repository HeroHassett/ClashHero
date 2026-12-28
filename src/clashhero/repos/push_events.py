"""Push events in the database: the events, their players and what leaders decided about them, and the
facts ``repos/push_rules.py`` needs, gathered from what the collector stored (:func:`load_facts`)."""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import astuple, dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from clashhero.db.database import Database, Row
from clashhero.repos.autoboards import from_iso, to_iso
from clashhero.repos.push_rules import (
    COUNT,
    LONG_GAP,
    SKIP,
    Bracket,
    Entrant,
    Facts,
    Move,
    Part,
    PushEvent,
    maybe_there,
    resets,
)
from clashhero.repos.ranks import final_ranking_id
from clashhero.repos.war import ALL_ATTACKS_SEEN, ATTACKS_PER_SQL
from clashhero.utils.ranked import is_legend_one
from clashhero.utils.seasons import Window, cwl_season_id, legend_day_bounds, legend_day_id, season_by_id

SETTLE = timedelta(minutes=5)  # after a reset, before it counts: the reads around it land first

# What leaders set up and may edit. An event's clan and season never change.
SETUP = (
    "days_required",
    "clan_prizes",
    "rank_prizes",
    "clan_text",
    "rank_text",
    "note",
    "cwl_check",
    "channel_id",
    "leaders_channel_id",
)
# What the bot keeps track of itself: first about the winners' post.
WINNERS = ("winners_channel_id", "winners_message_id", "posted", "cwl_noted", "winners_changed_at")
_STATE = (
    *WINNERS,
    "message_id",
    "leaders_message_id",
    "results_shown",
    "results_changed_at",
    "results_before",
    "cwl_sent",
)


class DuplicateEvent(Exception):
    """The server already has an event for this clan and season."""


class EventGone(Exception):
    """The event was deleted meanwhile."""


@dataclass(frozen=True)
class CwlRecord:
    """What a player did in the CWL wars that have ended."""

    tag: str
    rounds: int = 0  # wars they were in the lineup for
    missed: int = 0  # attacks not used, in the wars seen in full
    unsure: int = 0  # wars not seen in full: an attack missing there may just not be on record


@dataclass(frozen=True)
class OtherAccount:
    """Another account of the Discord user a player is linked to."""

    tag: str
    name: str
    verified: bool  # both links are proven, so it's the same person for sure


# ------------------------------------------------------------------ events


def _dump(brackets: Iterable[Bracket]) -> str:
    """Prizes as JSON: [[first, last, [[unit, cents, text, count], ...]], ...]."""
    rows = [[b.first, b.last, [astuple(p) for p in b.prize]] for b in brackets]
    return json.dumps(rows, ensure_ascii=False, separators=(",", ":"))


def _load(raw: str) -> tuple[Bracket, ...]:
    rows = json.loads(raw)
    return tuple(Bracket(first, last, tuple(Part(*p) for p in prize)) for first, last, prize in rows)


def _column(name: str, value: Any) -> Any:
    """An event's field as its column stores it."""
    if name in ("clan_prizes", "rank_prizes"):
        return _dump(value)
    return to_iso(value) if isinstance(value, datetime) else value


def _event(r: Row) -> PushEvent:
    return PushEvent(
        id=r["id"],
        guild_id=r["guild_id"],
        clan_tag=r["clan_tag"],
        season=season_by_id(r["season_id"]),
        days_required=r["days_required"],
        clan_prizes=_load(r["clan_prizes"]),
        rank_prizes=_load(r["rank_prizes"]),
        channel_id=r["channel_id"],
        leaders_channel_id=r["leaders_channel_id"],
        clan_text=r["clan_text"],
        rank_text=r["rank_text"],
        note=r["note"],
        cwl_check=bool(r["cwl_check"]),
        history_from=from_iso(r["history_from"]),
        message_id=r["message_id"],
        leaders_message_id=r["leaders_message_id"],
        winners_channel_id=r["winners_channel_id"],
        winners_message_id=r["winners_message_id"],
        posted=r["posted"],
        cwl_noted=None if r["cwl_noted"] is None else bool(r["cwl_noted"]),
        winners_changed_at=from_iso(r["winners_changed_at"]),
        results_shown=r["results_shown"],
        results_changed_at=from_iso(r["results_changed_at"]),
        results_before=r["results_before"],
        cwl_sent=bool(r["cwl_sent"]),
        updated_at=from_iso(r["updated_at"]),
    )


async def get_event(db: Database, guild_id: int, event_id: int) -> PushEvent | None:
    """The server's event. Everything a user touches gets its event here, so another server's id
    never works."""
    row = await db.fetchone("SELECT * FROM push_events WHERE guild_id = ? AND id = ?", (guild_id, event_id))
    return _event(row) if row else None


async def list_events(
    db: Database, guild_id: int | None = None, *, open_at: datetime | None = None
) -> list[PushEvent]:
    """The server's events (None: every server's), newest season first. ``open_at``: only those still
    open at that time (``PushEvent.open_until``)."""
    rows = await db.fetchall(
        "SELECT * FROM push_events WHERE ?1 IS NULL OR guild_id = ?1 ORDER BY season_id DESC, id", (guild_id,)
    )
    events = [_event(r) for r in rows]
    return [e for e in events if open_at is None or open_at < e.open_until]


async def create_event(
    db: Database, event: PushEvent, players: Iterable[tuple[str, str]], by: int, now: datetime
) -> int:
    """Save a new event (what's set up; it has no posts yet) and its players, (tag, name). Raises
    :class:`DuplicateEvent`, saving nothing, when the server has one for this clan and season."""
    async with db.batch():
        cols = {
            "guild_id": event.guild_id,
            "clan_tag": event.clan_tag,
            "season_id": event.season.id,
            **{c: getattr(event, c) for c in SETUP},
            # Kept, because linking the clan again later restarts history_start().
            "history_from": event.history_from or await history_start(db, event.clan_tag),
            "created_by": by,
            "created_at": now,
        }
        try:
            event_id = await db.execute(
                f"INSERT INTO push_events ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                [_column(c, v) for c, v in cols.items()],
            )
        except sqlite3.IntegrityError as e:
            if e.sqlite_errorcode != sqlite3.SQLITE_CONSTRAINT_UNIQUE:
                raise
            raise DuplicateEvent from e
        await add_players(db, event_id, players, by, now)
    return event_id


async def _update(
    db: Database, event_id: int, allowed: Collection[str], fields: Mapping[str, Any], **who: Any
) -> None:
    if bad := set(fields) - set(allowed):
        raise ValueError(f"Can't change {sorted(bad)} here")
    if not fields:
        return
    cols = {**fields, **who}
    await db.execute(
        f"UPDATE push_events SET {', '.join(f'{c} = ?' for c in cols)} WHERE id = ?",
        (*(_column(c, v) for c, v in cols.items()), event_id),
    )


async def update_event(db: Database, event_id: int, by: int, now: datetime, **fields: Any) -> None:
    """Change what leaders set up (``SETUP``): values as a :class:`PushEvent` holds them."""
    await _update(db, event_id, SETUP, fields, updated_by=by, updated_at=now)


async def set_state(db: Database, event_id: int, **fields: Any) -> None:
    """Keep message ids, flags and what was posted (``_STATE``): the bot's own, so nobody's edit."""
    await _update(db, event_id, _STATE, fields)


async def delete_event(db: Database, event_id: int) -> None:
    await db.execute("DELETE FROM push_events WHERE id = ?", (event_id,))  # its players go with it


# ------------------------------------------------------------------ players


async def entrants(db: Database, event_id: int) -> list[Entrant]:
    """The event's players in the order they were added, by their current names, with the leaders'
    decisions about them. :func:`load_facts` fills in the rest."""
    rows = await db.fetchall(
        "SELECT e.*, COALESCE(p.name, e.name) AS now_named FROM push_event_players e "
        "LEFT JOIN players p ON p.player_tag = e.player_tag WHERE e.event_id = ? ORDER BY e.rowid",
        (event_id,),
    )
    return [
        Entrant(
            r["player_tag"],
            r["now_named"],
            decision=r["decision"],
            reason=r["reason"],
            decided_by=r["updated_by"] if r["decision"] else None,  # else it's who added them
            decided_at=from_iso(r["updated_at"]) if r["decision"] else None,
        )
        for r in rows
    ]


async def add_players(
    db: Database, event_id: int, players: Iterable[tuple[str, str]], by: int, now: datetime
) -> int:
    """Put players (tag, name) in the event; returns how many weren't in it yet. Those who were
    stay as they are, with their decision. Raises :class:`EventGone` when there's no such event."""
    try:
        async with db.batch():
            added = [
                await db.execute_rowcount(
                    "INSERT INTO push_event_players (event_id, player_tag, name, updated_by, updated_at) "
                    "VALUES (?, ?, ?, ?, ?) ON CONFLICT (event_id, player_tag) DO NOTHING",
                    (event_id, tag, name, by, to_iso(now)),
                )
                for tag, name in players
            ]
    except sqlite3.IntegrityError as e:
        if e.sqlite_errorcode != sqlite3.SQLITE_CONSTRAINT_FOREIGNKEY:
            raise
        raise EventGone from e
    return sum(added)


async def remove_player(db: Database, event_id: int, tag: str) -> bool:
    n = await db.execute_rowcount(
        "DELETE FROM push_event_players WHERE event_id = ? AND player_tag = ?", (event_id, tag)
    )
    return n > 0


async def decide(
    db: Database, event_id: int, tag: str, decision: str | None, reason: str | None, by: int, now: datetime
) -> bool:
    """Record leaders' decision about a player: ``COUNT``, ``SKIP``, or None to leave them to the
    rules again (which drops the reason too). False when they aren't in the event."""
    if decision not in (COUNT, SKIP, None):
        raise ValueError(f"Unknown decision {decision!r}")
    n = await db.execute_rowcount(
        "UPDATE push_event_players SET decision = ?, reason = ?, updated_by = ?, updated_at = ? "
        "WHERE event_id = ? AND player_tag = ?",
        (decision, reason if decision else None, by, to_iso(now), event_id, tag),
    )
    return n > 0


# ------------------------------------------------------------------ facts


async def history_start(db: Database, clan_tag: str) -> datetime | None:
    """Since when the bot has read the clan: when a server first linked it (None: none has it now)."""
    return from_iso(
        await db.fetchval("SELECT MIN(added_at) FROM guild_clans WHERE clan_tag = ?", (clan_tag,))
    )


async def _last_read(db: Database, clan_tag: str) -> tuple[dict[str, dict], datetime | None]:
    """The clan's member list by tag, as last read, and when that was (None: never)."""
    row = await db.fetchone(
        "SELECT data, updated_at FROM snapshot_cache WHERE key = ?", (f"clan:{clan_tag}",)
    )
    return (json.loads(row["data"])["members"], from_iso(row["updated_at"])) if row else ({}, None)


def _marks(values: Collection[Any]) -> str:
    return ",".join("?" * len(values))


def _day_ending(reset: datetime) -> str:
    """The legend day that ends at a daily reset."""
    return legend_day_id(reset - timedelta(seconds=1))


async def _as_of(
    db: Database,
    season: Window,
    now: datetime,
    known_from: datetime,
    known_until: datetime,
    official: str | None,
) -> datetime | None:
    """The season's newest daily reset that everything is in for: it was a few minutes ago, the clan
    was read before and after it, and there's a ranking of the day it ended. With the final ranking it's
    the last one, whatever else is missing: leaders decide who was in a clan that wasn't read then."""
    for reset in reversed(resets(season)):
        if now < reset + SETTLE:
            continue
        if reset == season.end and official:
            return reset
        if known_from <= reset <= known_until and await db.fetchval(
            "SELECT 1 FROM legend_day_full_ranks WHERE legend_day = ? LIMIT 1", (_day_ending(reset),)
        ):
            return reset
    return None


async def _ranking(
    db: Database, table: str, column: str, value: str, tags: Collection[str]
) -> dict[str, tuple[int, int]]:
    """The players' (rank, trophies) in one stored ranking. Accounts that haven't played this season
    are stored with rank 0 (repos.ranks): they have none."""
    rows = await db.fetchall(
        f"SELECT player_tag, rank, trophies FROM {table} "
        f"WHERE {column} = ? AND rank > 0 AND player_tag IN ({_marks(tags)})",
        (value, *tags),
    )
    return {r["player_tag"]: (r["rank"], r["trophies"]) for r in rows}


async def _moves(
    db: Database, clan_tag: str, since: datetime
) -> tuple[dict[str, list[Move]], tuple[tuple[datetime, datetime], ...]]:
    """Who joined and left the clan since then, by player, and the holes those changes show between two
    reads of it. A hole hides everyone's moves, whoever's move shows it."""
    moves: dict[str, list[Move]] = defaultdict(list)
    gaps: dict[tuple[datetime, datetime], None] = {}  # in order, each once
    for r in await db.fetchall(
        "SELECT player_tag, kind, occurred_at, last_read FROM clan_membership_events "
        "WHERE clan_tag = ? AND occurred_at >= ? ORDER BY occurred_at, id",
        (clan_tag, since.isoformat()),
    ):
        before, at = from_iso(r["last_read"]), from_iso(r["occurred_at"])
        moves[r["player_tag"]].append(Move(r["kind"] == "join", at))
        if before and at - before > LONG_GAP:
            gaps[before, at] = None
    return moves, tuple(gaps)


async def load_facts(db: Database, event: PushEvent, players: Sequence[Entrant], now: datetime) -> Facts:
    """Everything the rules need to know about ``players`` (:func:`entrants`, or those typed in the
    form: the event needn't be saved yet), and about the clan's others, whom leaders may have forgotten.

    One batch, though it only reads: all tasks share a connection, and in the middle of another's
    clan poll there'd be a leave without its new member list."""
    season, own = event.season, {p.tag for p in players}
    async with db.batch():
        members, read_at = await _last_read(db, event.clan_tag)
        known_until = read_at or season.start  # never read: no reset of the season is known
        starts = (event.history_from, await history_start(db, event.clan_tag))
        known_from = min((t for t in starts if t), default=now)
        moves, gaps = await _moves(db, event.clan_tag, known_from)
        others = [
            Entrant(tag, m["name"], legend_one=is_legend_one(m["league"]))
            for tag, m in members.items()
            if tag not in own
        ]
        # Whoever left since the season ended was there at its last reset, or may have been.
        gone = (tag for tag, made in moves.items() if any(m.at > season.end and not m.joined for m in made))
        others += [Entrant(tag, tag) for tag in gone if tag not in own and tag not in members]
        tags = [p.tag for p in (*players, *others)]

        official = await final_ranking_id(db, season) if now >= season.end else None
        as_of = await _as_of(db, season, now, known_from, known_until, official)
        ranking: dict[str, tuple[int, int]] = {}
        dropped: tuple[str, ...] = ()
        if official:
            ranking = await _ranking(db, "season_finishes", "season_id", official, tags)
            last_day = await _ranking(
                db, "legend_day_full_ranks", "legend_day", _day_ending(season.end), tags
            )
            dropped = tuple(p.tag for p in players if p.tag in last_day and p.tag not in ranking)
        elif as_of:
            ranking = await _ranking(db, "legend_day_full_ranks", "legend_day", _day_ending(as_of), tags)

        accounts = {
            r["player_tag"]: r
            for r in await db.fetchall(
                f"SELECT player_tag, name, league FROM players WHERE player_tag IN ({_marks(tags)})", tags
            )
        }
        links = {
            r["player_tag"]: r
            for r in await db.fetchall(
                "SELECT player_tag, discord_user_id, verified FROM player_links "
                f"WHERE player_tag IN ({_marks(tags)})",
                tags,
            )
        }

    def filled_in(p: Entrant) -> Entrant:
        account, link = accounts.get(p.tag), links.get(p.tag)
        rank, trophies = ranking.get(p.tag, (None, None))
        return replace(
            p,
            name=account["name"] if account else p.name,
            moves=tuple(moves.get(p.tag, ())),
            in_clan=p.tag in members,
            rank=rank,
            trophies=trophies,
            legend_one=is_legend_one(account["league"]) if account else p.legend_one,
            linked_to=link["discord_user_id"] if link else None,
            link_verified=bool(link and link["verified"]),
        )

    return Facts(
        as_of=as_of,
        official=official is not None,
        known_from=known_from,
        known_until=known_until,
        gaps=gaps,
        entrants=tuple(filled_in(p) for p in players),
        dropped=dropped,
        others=tuple(filled_in(p) for p in others),
    )


async def starting_list(
    db: Database, clan_tag: str, season: Window, now: datetime, *, legend_one: bool = False
) -> dict[str, str]:
    """Whom a new event's list starts with, tag → name: everyone in the clan, in the game's order, then
    whoever has left since the last daily reset. People switch clans for a few hours all the time, and
    who's missing is easier to overlook than who's too many. For a season that's over it's whoever was
    there at its end: nobody else can win. ``legend_one``: only the Legend I players among them.

    Not one batch, unlike :func:`load_facts`: a form has to open within seconds, whatever else is being
    stored. A leave without its new member list does no harm here."""
    over = now >= season.end
    reset = season.end if over else legend_day_bounds(now)[0]
    members, _ = await _last_read(db, clan_tag)
    known_from = await history_start(db, clan_tag) or now
    moves, gaps = await _moves(db, clan_tag, reset)

    def there(tag: str) -> bool:
        known = {"known_from": known_from, "known_until": now, "gaps": gaps}
        return maybe_there(reset, moves.get(tag, ()), tag in members, **known)

    tags = [tag for tag in dict.fromkeys((*members, *moves)) if (tag in members and not over) or there(tag)]
    gone = [tag for tag in tags if tag not in members]
    accounts = {
        r["player_tag"]: r
        for r in await db.fetchall(
            f"SELECT player_tag, name, league FROM players WHERE player_tag IN ({_marks(gone)})", gone
        )
    }
    found = {tag: members.get(tag) or accounts.get(tag) or {"name": tag, "league": None} for tag in tags}
    if legend_one:
        ranked, final = await _ranked_at_the_end(db, season, tags) if over else (set(), False)
        tags = [t for t in tags if t in ranked or (not final and is_legend_one(found[t]["league"]))]
    return {tag: found[tag]["name"] for tag in tags}


async def _ranked_at_the_end(db: Database, season: Window, tags: Collection[str]) -> tuple[set[str], bool]:
    """Who had a rank when the season ended, and whether that's everyone: only once the game has published
    its final ranking. The bot's own of the last day may lack someone who couldn't be read, but it has those
    the game's leaves out by mistake. (Leagues don't tell: they change on the Monday a season ends.)"""
    ranked = await _ranking(db, "legend_day_full_ranks", "legend_day", _day_ending(season.end), tags)
    official = await final_ranking_id(db, season)
    if official:
        ranked |= await _ranking(db, "season_finishes", "season_id", official, tags)
    return set(ranked), official is not None


# ------------------------------------------------------------------ missed CWL attacks


def cwl_months(season: Window) -> tuple[str, ...]:
    """The CWLs ("YYYY-MM") that start during the season, then the first one after it: the last is the
    one its winners must still play. CWL starts on the 1st at 08:00 UTC."""
    months: list[str] = []
    start = datetime(season.start.year, season.start.month, 1, 8, tzinfo=UTC)
    while True:
        if start >= season.start:
            months.append(cwl_season_id(start))
        if start >= season.end:
            return tuple(months)
        start = (start + timedelta(days=31)).replace(day=1)


def cwl_over(month: str) -> datetime:
    """When that month's CWL ("YYYY-MM") is surely over, its last war included."""
    return datetime(*map(int, month.split("-")), 12, 12, tzinfo=UTC)


def cwl_check_at(season: Window) -> datetime:
    """When the leaders get the CWL check: after the last CWL that matters for the season's prizes."""
    return cwl_over(cwl_months(season)[-1])


CWL_WARS = 7  # a clan plays in a CWL, where the bot didn't note it: 5 in a group of six clans


async def cwl_wars_seen(
    db: Database, clan_tag: str, tags: Collection[str], month: str
) -> list[tuple[str, int, int]]:
    """(name, wars seen, wars in all) of the event's clan and of every clan these players were in a
    lineup of in that CWL: not seen are those from before the clan was added, and any that came and went
    while the bot was away."""
    rows = await db.fetchall(
        "SELECT COALESCE(c.name, w.clan_tag) AS name, COUNT(*) AS seen, "
        "MAX(w.cwl_round_count) AS wars FROM wars w "
        "LEFT JOIN clans c ON c.clan_tag = w.clan_tag "
        "WHERE w.war_type = 'cwl' AND w.state = 'warEnded' AND w.cwl_season = ? AND (w.clan_tag = ? "
        "OR w.clan_tag IN (SELECT x.clan_tag FROM war_members m JOIN wars x ON x.id = m.war_id "
        "WHERE m.is_opponent = 0 AND x.war_type = 'cwl' AND x.cwl_season = ? "
        f"AND m.player_tag IN ({_marks(tags)}))) GROUP BY w.clan_tag ORDER BY 1",
        (month, clan_tag, month, *tags),
    )
    return [(r["name"], r["seen"], r["wars"] or CWL_WARS) for r in rows]


async def cwl_records(db: Database, tags: Collection[str], months: Collection[str]) -> dict[str, CwlRecord]:
    """Each player's record in those CWLs, whichever clan they played for. All zero for someone in no
    lineup the bot saw."""
    out = {t: CwlRecord(t) for t in tags}
    for r in await db.fetchall(
        f"SELECT m.player_tag, {ATTACKS_PER_SQL} AS allowed, {ALL_ATTACKS_SEEN} AS all_seen, "
        "(SELECT COUNT(*) FROM war_attacks a WHERE a.war_id = w.id "
        " AND a.attacker_tag = m.player_tag) AS used "
        "FROM war_members m JOIN wars w ON w.id = m.war_id "
        f"WHERE m.is_opponent = 0 AND m.player_tag IN ({_marks(tags)}) AND w.war_type = 'cwl' "
        f"AND w.state = 'warEnded' AND w.cwl_season IN ({_marks(months)})",
        (*tags, *months),
    ):
        x = out[r["player_tag"]]
        missed, unsure = (max(0, r["allowed"] - r["used"]), 0) if r["all_seen"] else (0, 1)
        out[x.tag] = CwlRecord(x.tag, x.rounds + 1, x.missed + missed, x.unsure + unsure)
    return out


async def other_accounts(db: Database, tags: Collection[str]) -> dict[str, list[OtherAccount]]:
    """Each player's other accounts: those linked to the same Discord user, oldest link first."""
    out: dict[str, list[OtherAccount]] = {t: [] for t in tags}
    for r in await db.fetchall(
        "SELECT mine.player_tag, other.player_tag AS tag, COALESCE(p.name, other.player_tag) AS name, "
        "mine.verified AND other.verified AS verified FROM player_links mine "
        "JOIN player_links other ON other.discord_user_id = mine.discord_user_id "
        "AND other.player_tag != mine.player_tag LEFT JOIN players p ON p.player_tag = other.player_tag "
        f"WHERE mine.player_tag IN ({_marks(tags)}) ORDER BY other.linked_at, other.rowid",
        tuple(tags),
    ):
        out[r["player_tag"]].append(OtherAccount(r["tag"], r["name"], bool(r["verified"])))
    return out
