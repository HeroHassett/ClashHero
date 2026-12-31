"""Read-only queries over collected data for info, summary and export features."""

from __future__ import annotations

from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from functools import cache
from typing import Any

from clashhero.db.database import Database, Row
from clashhero.repos.autoboards import from_iso
from clashhero.repos.war import ALL_ATTACKS_SEEN, ATTACKS_PER_SQL, COMPETITIVE, type_clause
from clashhero.utils.ranked import trophy_order
from clashhero.utils.seasons import in_ranked_week, season_by_id, utcnow


def _in(values: Collection[str]) -> str:
    return ",".join("?" * len(values)) or "NULL"


def _asked(clan_tags: Sequence[str]) -> str:
    """SQL: the clans as a table ``asked``. A query that starts from it has a row for each of them, also
    for one without any numbers."""
    each = "VALUES " + ", ".join(["(?)"] * len(clan_tags)) if clan_tags else "SELECT NULL WHERE 0"
    return f"WITH asked(clan_tag) AS (SELECT DISTINCT * FROM ({each})) "


def _iso(dt: datetime) -> str:
    return dt.isoformat()


# ------------------------------------------------------------------ members


async def clan_names(db: Database, clan_tags: Collection[str]) -> dict[str, str]:
    """The names of those of these clans that the bot has one for."""
    rows = await db.fetchall(
        f"SELECT clan_tag, name FROM clans WHERE clan_tag IN ({_in(clan_tags)})", tuple(clan_tags)
    )
    return {r["clan_tag"]: r["name"] for r in rows}


async def members_now(db: Database, clan_tags: Collection[str]) -> dict[str, str]:
    """Everybody who is in one of these clans, with the clan."""
    rows = await db.fetchall(
        f"SELECT player_tag, clan_tag FROM players WHERE clan_tag IN ({_in(clan_tags)})", tuple(clan_tags)
    )
    return {r["player_tag"]: r["clan_tag"] for r in rows}


async def with_gone(
    db: Database, clan_tags: Collection[str], players: Iterable[Row | Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """The players of a list, each also with ``gone``: whether they're in none of these clans any more."""
    here = await members_now(db, clan_tags)
    return [{**dict(p), "gone": p["player_tag"] not in here} for p in players]


def in_clan_at(clan: str, at: str) -> str:
    """SQL: whether the player ``p`` was in a clan at some time. Their first join or leave there since
    tells (before a leave they were in it); if the bot saw none they were where they are now."""
    return (
        "COALESCE((SELECT m.kind = 'leave' FROM clan_membership_events m WHERE m.player_tag = p.player_tag "
        f"AND m.clan_tag = {clan} AND m.occurred_at > {at} ORDER BY m.occurred_at, m.id LIMIT 1), "
        f"p.clan_tag IS {clan})"
    )


def seen_in_clan(clan: str, since: str) -> str:
    """SQL: the tags of who is in a clan or has come or gone since some time. Nobody else can have been in it
    then, and :func:`in_clan_at` for every player the bot knows would hold up all other queries."""
    return (
        f"SELECT player_tag FROM players WHERE clan_tag = {clan} UNION SELECT player_tag "
        f"FROM clan_membership_events WHERE clan_tag = {clan} AND occurred_at > {since}"
    )


SHORT_BREAK = timedelta(days=1)  # away for less, somebody hasn't left their clan and joined it anew


def stay_since(moves: Sequence[Row], away: timedelta = SHORT_BREAK) -> str | None:
    """Since when a player is in a clan, by their joins and leaves there in order: whoever was gone for less
    than ``away`` stayed. None: not known, they were there before the first of them."""
    since = left = None
    for i, m in enumerate(moves):
        if m["kind"] == "leave":
            left = m["occurred_at"]
            continue
        if i == 0 or (left and from_iso(m["occurred_at"]) - from_iso(left) >= away):
            since = m["occurred_at"]
        left = None
    return None if left else since  # gone at last: the bot didn't see them come back


async def join_dates(db: Database, clan_tag: str) -> dict[str, str]:
    """Since when each player is in a clan (:func:`stay_since`), of those for whom it's known."""
    moves = defaultdict(list)
    for r in await db.fetchall(
        "SELECT player_tag, kind, occurred_at FROM clan_membership_events WHERE clan_tag = ? "
        "ORDER BY occurred_at, id",
        (clan_tag,),
    ):
        moves[r["player_tag"]].append(r)
    return {tag: since for tag, theirs in moves.items() if (since := stay_since(theirs))}


# How long after somebody joined their next clan the bot may see that they left the last one.
LEAVE_SEEN_WITHIN = timedelta(minutes=10)


def _as_it_happened(events: Sequence[Row]) -> list[Row]:
    """A player's joins and leaves in their order (``events``: the order they were seen in). The clans are
    read one after the other, so the join of a move can be seen before the leave. Nobody is in two clans:
    a leave that comes right after a join to another clan was before it."""
    done: list[Row] = []
    for e in events:
        place = len(done)
        if e["kind"] == "leave":
            earliest = from_iso(e["occurred_at"]) - LEAVE_SEEN_WITHIN
            while (
                place
                and (last := done[place - 1])["kind"] == "join"
                and last["clan_tag"] != e["clan_tag"]
                and from_iso(last["occurred_at"]) >= earliest
            ):
                place -= 1
        done.insert(place, e)
    return done


async def membership_history(db: Database, player_tag: str) -> list[Row]:
    """All of a player's joins and leaves, newest first."""
    events = await db.fetchall(
        "SELECT e.*, c.name AS clan_name FROM clan_membership_events e "
        "LEFT JOIN clans c ON c.clan_tag = e.clan_tag WHERE e.player_tag = ? "
        "ORDER BY e.occurred_at, e.id",
        (player_tag,),
    )
    return _as_it_happened(events)[::-1]


async def lastseen_rows(db: Database, clan_tag: str, now: datetime) -> list[Row]:
    """Clan members with last_seen and activity count over the past 24h."""
    since = (now - timedelta(hours=24)).strftime("%Y-%m-%dT%H")
    return await db.fetchall(
        "SELECT p.player_tag, p.name, p.town_hall, p.last_seen, "
        "COALESCE((SELECT SUM(a.count) FROM activity a WHERE a.player_tag = p.player_tag "
        "AND a.hour >= ?), 0) AS day_activity "
        "FROM players p WHERE p.clan_tag = ? "
        "ORDER BY p.last_seen IS NULL, p.last_seen DESC",
        (since, clan_tag),
    )


async def activity_week(db: Database, clan_tags: Sequence[str], now: datetime) -> list[tuple[str, int]]:
    """(hour "YYYY-MM-DDTHH", total count) of the last seven days, for players currently in ``clan_tags``.
    Without the running hour: it would be the only one that counts on eight days, or on less than seven.
    A clan that was only just added has nothing else yet, so there it's shown."""
    this_hour = now.strftime("%Y-%m-%dT%H")
    rows = await db.fetchall(
        "SELECT a.hour, SUM(a.count) AS n FROM activity a JOIN players p ON p.player_tag = a.player_tag "
        f"WHERE p.clan_tag IN ({_in(clan_tags)}) AND a.hour >= ? GROUP BY a.hour ORDER BY a.hour",
        (*clan_tags, (now - timedelta(days=7)).strftime("%Y-%m-%dT%H")),
    )
    week = [(r["hour"], r["n"]) for r in rows]
    return [(hour, n) for hour, n in week if hour < this_hour] or week


# ------------------------------------------------------------------ season stats


async def clan_donations(db: Database, clan_tag: str, season_id: str, at: datetime) -> list[Row]:
    """A season's donations in a clan, most first: of everybody who was a member then (``here``), also
    without any, and of who else gave or took some there."""
    # Who can be on it: whoever was a member then is one now, or has come or gone since. To work out
    # ``here`` for every player the bot knows would hold up all other queries.
    candidates = (
        "SELECT player_tag FROM season_stats WHERE season_id = ? AND clan_tag = ? "
        "UNION SELECT player_tag FROM players WHERE clan_tag = ? "
        "UNION SELECT player_tag FROM clan_membership_events WHERE clan_tag = ? AND occurred_at > ?"
    )
    then = _iso(at)
    return await db.fetchall(
        "SELECT * FROM (SELECT c.player_tag, COALESCE(p.name, c.player_tag) AS name, "
        "COALESCE(s.donations, 0) AS donations, COALESCE(s.received, 0) AS received, "
        f"{in_clan_at('?', '?')} AS here FROM ({candidates}) c "
        "LEFT JOIN players p ON p.player_tag = c.player_tag LEFT JOIN season_stats s "
        "ON s.player_tag = c.player_tag AND s.season_id = ? AND s.clan_tag = ?) "
        "WHERE here OR donations > 0 OR received > 0 "
        "ORDER BY donations DESC, received, name COLLATE NOCASE",
        (clan_tag, then, clan_tag, season_id, *[clan_tag] * 3, then, season_id, clan_tag),
    )


async def player_season_totals(db: Database, player_tag: str, season_id: str) -> Row | None:
    return await db.fetchone(
        "SELECT SUM(donations) AS donations, SUM(received) AS received, "
        "SUM(capital_gold) AS capital_gold, SUM(activity) AS activity "
        "FROM season_stats WHERE season_id = ? AND player_tag = ?",
        (season_id, player_tag),
    )


def _whereabouts(moves: Sequence[Row], now_in: str | None) -> Callable[[str], str | None]:
    """Which clan a player was in at a time (None: not known), by all their joins and leaves in order: the
    first one they left since, or the one they're in now if none, unless they only joined it since."""
    times = [m["occurred_at"] for m in moves]

    @cache
    def after(n: int) -> str | None:
        """After their first ``n`` moves."""
        since = [(m["kind"], m["clan_tag"]) for m in moves[n:]]
        clan = next((tag for kind, tag in since if kind == "leave"), now_in)
        return None if next((kind for kind, tag in since if tag == clan), None) == "join" else clan

    return lambda at: after(bisect_right(times, at))


async def _attack_wins(
    db: Database, season_id: str, who: str, params: Sequence[str]
) -> dict[str, Counter[str | None]]:
    """The ranked attacks that players (``who``: a SELECT of their tags) won in a season, by clan. Those
    nothing is known of are left out.

    By the stored battles, or what the bot saw the game's counter gain when that's more, as not every battle
    is stored. The counter itself is no season number: it stays at 0 for most, restarts every week below
    Legend League I and runs on for seasons in it.

    Each win counts for one clan: the one they were in, as the bot saw them come and go. What they won
    elsewhere (before they came, or on a visit to a clan it doesn't follow) counts for the clan they're in
    now, or were in when the season ended."""

    async def by_player(table: str, columns: str, where: str = "TRUE", *more: str) -> dict[str, list[Row]]:
        rows = defaultdict(list)
        for r in await db.fetchall(
            f"SELECT player_tag, {columns} FROM {table} WHERE player_tag IN ({who}) AND {where}",
            (*params, *more),
        ):
            rows[r["player_tag"]].append(r)
        return rows

    followed = "clan_tag IN (SELECT clan_tag FROM guild_clans)"
    moves = await by_player(
        "clan_membership_events", "clan_tag, kind, occurred_at", f"{followed} ORDER BY occurred_at, id"
    )
    battles = await by_player(
        "legend_events",
        "occurred_at, stars > 0 AS won",
        "kind = 'attack' AND stars IS NOT NULL AND season_id = ?",
        season_id,
    )
    gains = await by_player(
        "season_stats",
        f"CASE WHEN {followed} THEN clan_tag END AS clan_tag, attack_wins",
        "attack_wins > 0 AND season_id = ?",
        season_id,
    )
    players = await by_player("players", "clan_tag")

    out: dict[str, Counter[str | None]] = {}
    end = _iso(season_by_id(season_id).end)
    for tag in {*battles, *gains}:
        clan_at = _whereabouts(moves[tag], players[tag][0]["clan_tag"] if players[tag] else None)
        stored = Counter(clan_at(r["occurred_at"]) or clan_at(end) for r in battles[tag] if r["won"])
        counted: Counter[str | None] = Counter()
        for r in gains[tag]:
            counted[r["clan_tag"] or clan_at(end)] += r["attack_wins"]
        out[tag] = max(stored, counted, key=Counter.total)
    return out


async def player_season_wins(db: Database, player_tag: str, season_id: str) -> tuple[int | None, int | None]:
    """The ranked attacks and defenses a player won in a season (None: not known)."""
    attacks = (await _attack_wins(db, season_id, "SELECT ?", (player_tag,))).get(player_tag)
    defenses = await db.fetchval(
        "SELECT SUM(stars = 0) FROM legend_events "
        "WHERE player_tag = ? AND season_id = ? AND kind = 'defense'",
        (player_tag, season_id),
    )
    return None if attacks is None else attacks.total(), defenses


async def season_totals_by_clan(db: Database, clan_tags: Sequence[str], season_id: str) -> list[Row]:
    """Each clan's totals of a season (None where nothing is recorded)."""
    return await db.fetchall(
        f"{_asked(clan_tags)}SELECT a.clan_tag, SUM(s.donations) AS donations, SUM(s.received) AS received, "
        "SUM(s.capital_gold) AS capital_gold, SUM(s.activity) AS activity "
        "FROM asked a LEFT JOIN season_stats s ON s.clan_tag = a.clan_tag AND s.season_id = ? "
        "GROUP BY a.clan_tag ORDER BY donations DESC",
        (*clan_tags, season_id),
    )


async def top_season_players(
    db: Database, clan_tags: Sequence[str], season_id: str, column: str, limit: int = 10
) -> list[Row]:
    if column not in {"donations", "received", "capital_gold", "activity"}:
        raise ValueError(column)
    return await db.fetchall(
        f"SELECT s.player_tag, COALESCE(p.name, s.player_tag) AS name, s.clan_tag, "
        f"SUM(s.{column}) AS value FROM season_stats s "
        f"LEFT JOIN players p ON p.player_tag = s.player_tag "
        f"WHERE s.season_id = ? AND s.clan_tag IN ({_in(clan_tags)}) "
        f"GROUP BY s.player_tag HAVING value > 0 ORDER BY value DESC LIMIT ?",
        (season_id, *clan_tags, limit),
    )


async def season_stats_rows(db: Database, clan_tags: Sequence[str], season_id: str) -> list[dict]:
    """What everyone did in each of these clans in a season (``attack_wins`` None: not known)."""
    here, params = f"s.season_id = ? AND s.clan_tag IN ({_in(clan_tags)})", (season_id, *clan_tags)
    rows = await db.fetchall(
        f"SELECT s.season_id, s.player_tag, s.clan_tag, COALESCE(p.name, s.player_tag) AS name, p.town_hall, "
        f"s.donations, s.received, s.capital_gold, s.activity FROM season_stats s "
        f"LEFT JOIN players p ON p.player_tag = s.player_tag "
        f"WHERE {here} ORDER BY s.clan_tag, s.donations DESC",
        params,
    )
    wins = await _attack_wins(db, season_id, f"SELECT s.player_tag FROM season_stats s WHERE {here}", params)
    out = []
    for r in rows:
        won = wins.get(r["player_tag"])
        out.append({**dict(r), "attack_wins": None if won is None else won[r["clan_tag"]]})
    return out


async def top_attackers(db: Database, clan_tags: Sequence[str], season_id: str, limit: int) -> list[dict]:
    """Who won the most ranked attacks in these clans in a season."""
    won: Counter[tuple[str, str]] = Counter()
    for r in await season_stats_rows(db, clan_tags, season_id):
        won[r["player_tag"], r["name"]] += r["attack_wins"] or 0
    best = won.most_common(limit)
    return [{"player_tag": tag, "name": name, "value": wins} for (tag, name), wins in best if wins]


# One legend day (none: NULL) of the players ``p``.
_ON_DAY = "LEFT JOIN legend_days d ON d.player_tag = p.player_tag AND d.legend_day = ?"


def _trophies(legend_day: str | None) -> str:
    """SQL: the trophies of the player ``p`` now, or at the end of ``legend_day`` (``_ON_DAY``). Days are only
    stored from Dragon League 28 up. For the others the trophies they have now stand in, but not for a day
    before this week: the reset on Monday set them back, so theirs are unknown (NULL)."""
    if legend_day is None or in_ranked_week(legend_day):
        return "COALESCE(d.end_trophies, p.trophies)"
    return "d.end_trophies"


async def clan_trophy_summary(
    db: Database, clan_tags: Sequence[str], legend_day: str | None = None
) -> list[Row]:
    """Each clan's trophies, now or at the end of ``legend_day``, and of how many members they're known."""
    trophies = _trophies(legend_day)
    return await db.fetchall(
        f"{_asked(clan_tags)}SELECT a.clan_tag, c.name, COUNT({trophies}) AS members, "
        f"SUM({trophies}) AS total, AVG({trophies}) AS average, MAX({trophies}) AS best "
        f"FROM asked a LEFT JOIN players p ON p.clan_tag = a.clan_tag {_ON_DAY} "
        "LEFT JOIN clans c ON c.clan_tag = a.clan_tag GROUP BY a.clan_tag ORDER BY total DESC",
        (*clan_tags, legend_day),
    )


async def top_trophy_players(
    db: Database, clan_tags: Sequence[str], limit: int = 15, legend_day: str | None = None
) -> list[Row]:
    """The best players, by league and then trophies: now, or at the end of ``legend_day``. In an earlier
    week than this one no league is known, so it's by trophies alone."""
    trophies = _trophies(legend_day)
    league = "p.league" if legend_day is None or in_ranked_week(legend_day) else "NULL"
    rows = await db.fetchall(
        f"SELECT p.player_tag, p.name, p.town_hall, {league} AS league, {trophies} AS trophies, p.clan_tag "
        f"FROM players p {_ON_DAY} WHERE p.clan_tag IN ({_in(clan_tags)}) AND {trophies} IS NOT NULL",
        (legend_day, *clan_tags),
    )
    return sorted(rows, key=lambda r: trophy_order(r["league"], r["trophies"]))[:limit]


# ------------------------------------------------------------------ wars


async def current_wars(db: Database, clan_tags: Sequence[str]) -> list[Row]:
    """The war each clan is in: the one being fought, else the latest that isn't over. (The first CWL round
    can be in preparation while a regular war is still fought.)"""
    return await db.fetchall(
        f"SELECT w.*, c.name AS clan_name FROM wars w LEFT JOIN clans c ON c.clan_tag = w.clan_tag "
        f"WHERE w.clan_tag IN ({_in(clan_tags)}) AND w.state != 'warEnded' AND w.id = "
        f"(SELECT id FROM wars w2 WHERE w2.clan_tag = w.clan_tag "
        f"ORDER BY CASE WHEN w2.state = 'inWar' AND w2.end_time > ? THEN 0 ELSE 1 END, "
        f"w2.preparation_start DESC LIMIT 1)",
        (*clan_tags, _iso(utcnow())),
    )


async def war_results(
    db: Database, clan_tags: Sequence[str], start: datetime, end: datetime, *, war_type: str | None = None
) -> list[Row]:
    """Win/lose/tie counts per clan for wars that started in the window (``war_type`` None: every
    type). Wars with no known result (the bot missed the end and the war log didn't have it) aren't
    counted. A clan without a war has a row of zeros, after the others."""
    kind, kind_args = type_clause(war_type)
    return await db.fetchall(
        f"{_asked(clan_tags)}SELECT a.clan_tag, c.name AS clan_name, "
        "COUNT(CASE w.result WHEN 'win' THEN 1 END) AS wins, "
        "COUNT(CASE w.result WHEN 'lose' THEN 1 END) AS losses, "
        "COUNT(CASE w.result WHEN 'tie' THEN 1 END) AS ties, COUNT(w.result) AS total "
        "FROM asked a LEFT JOIN clans c ON c.clan_tag = a.clan_tag "
        "LEFT JOIN wars w ON w.clan_tag = a.clan_tag AND w.state = 'warEnded' "
        f"AND w.preparation_start >= ? AND w.preparation_start < ?{kind} "
        "GROUP BY a.clan_tag ORDER BY wins DESC, total DESC",
        (*clan_tags, _iso(start), _iso(end), *kind_args),
    )


async def missed_attacks(
    db: Database, clan_tags: Sequence[str], start: datetime, end: datetime, *, war_type: str | None = None
) -> list[Row]:
    """One row per (war, member) with unused attacks, for ended wars in the window (``war_type`` None:
    every type)."""
    kind, kind_args = type_clause(war_type)
    return await db.fetchall(
        f"SELECT w.id AS war_id, w.clan_tag, w.war_type, w.opponent_name, w.end_time, "
        f"wm.player_tag, wm.name, wm.town_hall, "
        f"{ATTACKS_PER_SQL} - COUNT(a.attack_order) AS missed "
        f"FROM wars w JOIN war_members wm ON wm.war_id = w.id AND wm.is_opponent = 0 "
        f"LEFT JOIN war_attacks a ON a.war_id = w.id AND a.attacker_tag = wm.player_tag "
        f"WHERE w.state = 'warEnded' AND {ALL_ATTACKS_SEEN} AND w.clan_tag IN ({_in(clan_tags)}) "
        f"AND w.preparation_start >= ? AND w.preparation_start < ?{kind} "
        f"GROUP BY w.id, wm.player_tag HAVING missed > 0 ORDER BY w.end_time DESC",
        (*clan_tags, _iso(start), _iso(end), *kind_args),
    )


async def finished_wars(
    db: Database, clan_tags: Sequence[str], start: datetime, end: datetime, *, war_type: str | None = None
) -> tuple[int, int]:
    """Ended wars that started in the window, and how many of them the bot saw every attack of: the
    ones :func:`missed_attacks` looks at."""
    kind, kind_args = type_clause(war_type)
    row = await db.fetchone(
        f"SELECT COUNT(*) AS ended, COALESCE(SUM({ALL_ATTACKS_SEEN}), 0) AS seen FROM wars w "
        f"WHERE w.state = 'warEnded' AND w.clan_tag IN ({_in(clan_tags)}) "
        f"AND w.preparation_start >= ? AND w.preparation_start < ?{kind}",
        (*clan_tags, _iso(start), _iso(end), *kind_args),
    )
    return row["ended"], row["seen"]


async def open_wars(
    db: Database, clan_tags: Sequence[str], start: datetime, end: datetime, *, war_type: str | None = None
) -> int:
    """How many wars that started in the window aren't over yet."""
    kind, kind_args = type_clause(war_type)
    return await db.fetchval(
        f"SELECT COUNT(*) FROM wars w WHERE w.state != 'warEnded' AND w.clan_tag IN ({_in(clan_tags)}) "
        f"AND w.preparation_start >= ? AND w.preparation_start < ?{kind}",
        (*clan_tags, _iso(start), _iso(end), *kind_args),
        0,
    )


async def recent_wars(db: Database, clan_tags: Sequence[str], until: datetime, limit: int) -> list[Row]:
    """The wars that ended last, the latest first, of those that started before ``until``."""
    return await db.fetchall(
        f"SELECT * FROM wars WHERE state = 'warEnded' AND clan_tag IN ({_in(clan_tags)}) "
        "AND preparation_start < ? ORDER BY end_time DESC, preparation_start DESC LIMIT ?",
        (*clan_tags, _iso(until), limit),
    )


async def wars_rows(db: Database, clan_tags: Sequence[str], start: datetime, end: datetime) -> list[Row]:
    return await db.fetchall(
        f"SELECT * FROM wars WHERE clan_tag IN ({_in(clan_tags)}) "
        f"AND preparation_start >= ? AND preparation_start < ? ORDER BY preparation_start",
        (*clan_tags, _iso(start), _iso(end)),
    )


async def attack_rows(db: Database, clan_tags: Sequence[str], start: datetime, end: datetime) -> list[Row]:
    """Our clans' attacks (not the opponent's) in the wars of a time window, with names and war
    context."""
    window = "w.preparation_start >= ? AND w.preparation_start < ?"
    return await _attack_rows(db, clan_tags, window, (_iso(start), _iso(end)))


async def cwl_attack_rows(db: Database, clan_tags: Sequence[str], season: str) -> list[Row]:
    """As :func:`attack_rows`, for a whole CWL ("YYYY-MM"), whichever 28-day season its rounds are in."""
    return await _attack_rows(db, clan_tags, "w.war_type = 'cwl' AND w.cwl_season = ?", (season,))


async def _attack_rows(
    db: Database, clan_tags: Sequence[str], where: str, params: Sequence[str]
) -> list[Row]:
    return await db.fetchall(
        f"SELECT w.clan_tag, w.war_type, w.opponent_name, w.cwl_season, w.cwl_round, "
        f"w.preparation_start, a.*, am.name AS attacker_name, dm.name AS defender_name "
        f"FROM war_attacks a JOIN wars w ON w.id = a.war_id "
        f"LEFT JOIN war_members am ON am.war_id = a.war_id AND am.player_tag = a.attacker_tag "
        f"LEFT JOIN war_members dm ON dm.war_id = a.war_id AND dm.player_tag = a.defender_tag "
        f"WHERE a.is_opponent = 0 AND w.clan_tag IN ({_in(clan_tags)}) AND {where} "
        f"ORDER BY w.preparation_start, a.attack_order",
        (*clan_tags, *params),
    )


async def war_star_leaders(
    db: Database, clan_tags: Sequence[str], start: datetime, end: datetime, limit: int = 10
) -> list[Row]:
    """New stars per attacker in regular wars and CWL (friendlies don't count)."""
    clause, params = type_clause(COMPETITIVE)
    return await db.fetchall(
        f"SELECT a.attacker_tag AS player_tag, COALESCE(p.name, a.attacker_tag) AS name, "
        f"SUM(a.new_stars) AS value FROM war_attacks a JOIN wars w ON w.id = a.war_id "
        f"LEFT JOIN players p ON p.player_tag = a.attacker_tag "
        f"WHERE a.is_opponent = 0 AND w.clan_tag IN ({_in(clan_tags)}){clause} "
        f"AND w.preparation_start >= ? AND w.preparation_start < ? "
        f"GROUP BY a.attacker_tag HAVING value > 0 ORDER BY value DESC LIMIT ?",
        (*clan_tags, *params, _iso(start), _iso(end), limit),
    )


# ------------------------------------------------------------------ capital & clan games


async def latest_raids(db: Database, clan_tags: Sequence[str], before: bool = False) -> list[Row]:
    """The newest raid weekend any of these clans has (or the one ``before``), with member totals: a row for
    each clan that has raided in it."""
    return await db.fetchall(
        f"SELECT r.*, c.name AS clan_name, "
        f"(SELECT COUNT(*) FROM raid_members m WHERE m.clan_tag = r.clan_tag "
        f"AND m.start_time = r.start_time) AS participants, "
        f"(SELECT SUM(m.attacks) FROM raid_members m WHERE m.clan_tag = r.clan_tag "
        f"AND m.start_time = r.start_time) AS member_attacks "
        f"FROM raid_seasons r LEFT JOIN clans c ON c.clan_tag = r.clan_tag "
        f"WHERE r.clan_tag IN ({_in(clan_tags)}) AND r.start_time = "
        f"(SELECT DISTINCT start_time FROM raid_seasons WHERE clan_tag IN ({_in(clan_tags)}) "
        f"ORDER BY start_time DESC LIMIT 1 OFFSET ?) "
        f"ORDER BY r.total_loot DESC",
        (*clan_tags, *clan_tags, int(before)),
    )


async def raid_member_rows(
    db: Database, clan_tags: Sequence[str], start: datetime, end: datetime
) -> list[Row]:
    """Who raided in the weekends that started in the period, newest weekend first."""
    return await db.fetchall(
        f"SELECT * FROM raid_members WHERE clan_tag IN ({_in(clan_tags)}) "
        f"AND start_time >= ? AND start_time < ? ORDER BY start_time DESC, loot DESC",
        (*clan_tags, _iso(start), _iso(end)),
    )


async def clan_games_players(
    db: Database, clan_tags: Sequence[str], games_id: str, limit: int | None = None
) -> list[Row]:
    lim = "LIMIT ?" if limit else ""
    params: tuple = (games_id, *clan_tags) + ((limit,) if limit else ())
    return await db.fetchall(
        f"SELECT g.*, COALESCE(p.name, g.player_tag) AS name FROM clan_games_points g "
        f"LEFT JOIN players p ON p.player_tag = g.player_tag "
        f"WHERE g.games_id = ? AND g.clan_tag IN ({_in(clan_tags)}) ORDER BY g.points DESC {lim}",
        params,
    )


# ------------------------------------------------------------------ users


async def guild_user_links(db: Database, clan_tags: Sequence[str]) -> list[Row]:
    """Linked accounts that are in (or were last seen in) the given clans, plus all links of
    those users."""
    return await db.fetchall(
        f"SELECT l.discord_user_id, l.player_tag, l.is_default, l.verified, l.linked_at, "
        f"p.name, p.town_hall, p.clan_tag FROM player_links l "
        f"LEFT JOIN players p ON p.player_tag = l.player_tag "
        f"WHERE l.discord_user_id IN (SELECT l2.discord_user_id FROM player_links l2 "
        f"JOIN players p2 ON p2.player_tag = l2.player_tag WHERE p2.clan_tag IN ({_in(clan_tags)})) "
        f"ORDER BY l.discord_user_id, l.is_default DESC",
        tuple(clan_tags),
    )
