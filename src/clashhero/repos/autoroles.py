"""Autorole + nickname storage and the pure logic that decides roles and nicknames."""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime

from clashhero.db.database import Database, Row
from clashhero.utils.ranked import is_legend_tier, tier_key, trophy_order

KINDS = (
    "clan_role",
    "town_hall",
    "builder_hall",
    "league",
    "trophy_band",
    "builder_league",
    "family",
    "war",
)
CLAN_ROLE_KEYS = ("leader", "coLeader", "admin", "member", "everyone")
FAMILY_KEYS = ("family", "exclusive", "guest", "verified", "linked", "leaders")
NICK_ROLE_LABELS = {"leader": "Lead", "coLeader": "Co-Lead", "admin": "Eld", "member": "Mem"}
NICK_MAX = 32
IDS_AT_ONCE = 10_000  # in one question to the database, which takes about 32,000

_SETTING_COLUMNS = frozenset(
    {
        "auto_update",
        "removal_delay_hours",
        "allow_not_linked",
        "allow_non_family",
        "only_verified_clan_roles",
        "nick_enabled",
        "family_format",
        "non_family_format",
        "nick_preference",
    }
)


# ------------------------------------------------------------------ storage


async def set_mapping(
    db: Database, guild_id: int, kind: str, scope: str, key: str, role_id: int | None
) -> None:
    if kind not in KINDS:
        raise ValueError(kind)
    if role_id is None:
        await db.execute(
            "DELETE FROM autoroles WHERE guild_id = ? AND kind = ? AND scope = ? AND key = ?",
            (guild_id, kind, scope, key),
        )
        return
    await db.execute(
        "INSERT INTO autoroles (guild_id, kind, scope, key, role_id) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT (guild_id, kind, scope, key) DO UPDATE SET role_id = excluded.role_id",
        (guild_id, kind, scope, key, role_id),
    )


async def get_mappings(db: Database, guild_id: int) -> list[Row]:
    return await db.fetchall(
        "SELECT * FROM autoroles WHERE guild_id = ? ORDER BY kind, scope, key", (guild_id,)
    )


async def delete_kind(
    db: Database, guild_id: int, kind: str, scope: str | None = None, role_id: int | None = None
) -> int:
    """Take off all autoroles of a kind, or only one clan's (``scope``) or the ones that give a role."""
    sql = "DELETE FROM autoroles WHERE guild_id = ? AND kind = ?"
    params: list = [guild_id, kind]
    if scope is not None:
        sql += " AND scope = ?"
        params.append(scope)
    if role_id is not None:
        sql += " AND role_id = ?"
        params.append(role_id)
    return await db.execute_rowcount(sql, params)


async def guilds_with_war_role(db: Database, clan_tag: str) -> list[Row]:
    """The clan's war roles, in the servers that (still) have the clan."""
    return await db.fetchall(
        "SELECT a.* FROM autoroles a JOIN guild_clans c ON c.guild_id = a.guild_id AND c.clan_tag = a.scope "
        "WHERE a.kind = 'war' AND a.scope = ?",
        (clan_tag,),
    )


async def war_role_clans(db: Database, guild_id: int, role_id: int) -> list[str]:
    """The clans of the server whose war lineup gets this role."""
    rows = await db.fetchall(
        "SELECT a.scope FROM autoroles a JOIN guild_clans c ON c.guild_id = a.guild_id "
        "AND c.clan_tag = a.scope WHERE a.kind = 'war' AND a.guild_id = ? AND a.role_id = ?",
        (guild_id, role_id),
    )
    return [r["scope"] for r in rows]


async def latest_war(db: Database, clan_tag: str) -> Row | None:
    """The war that decides who has the clan's war role."""
    return await db.fetchone(
        "SELECT * FROM wars WHERE clan_tag = ? ORDER BY preparation_start DESC LIMIT 1", (clan_tag,)
    )


async def running_war(db: Database, clan_tag: str, now: datetime) -> Row | None:
    """The clan's latest war while it's in preparation or battle. One whose end the bot missed is still
    stored as running; its end time tells that it's over."""
    war = await latest_war(db, clan_tag)
    if war is None or war["state"] not in ("preparation", "inWar") or not war["end_time"]:
        return None
    return war if datetime.fromisoformat(war["end_time"]) > now else None


async def lineup_users(db: Database, war_id: int) -> set[int]:
    """The Discord users with an account in the clan's own lineup."""
    rows = await db.fetchall(
        "SELECT DISTINCT l.discord_user_id FROM war_members m JOIN player_links l "
        "ON l.player_tag = m.player_tag WHERE m.war_id = ? AND m.is_opponent = 0",
        (war_id,),
    )
    return {r["discord_user_id"] for r in rows}


async def get_settings(db: Database, guild_id: int) -> Row:
    await db.execute("INSERT OR IGNORE INTO autorole_settings (guild_id) VALUES (?)", (guild_id,))
    row = await db.fetchone("SELECT * FROM autorole_settings WHERE guild_id = ?", (guild_id,))
    assert row is not None
    return row


async def update_settings(db: Database, guild_id: int, **cols) -> None:
    cols = {k: v for k, v in cols.items() if v is not None}
    bad = set(cols) - _SETTING_COLUMNS
    if bad:
        raise ValueError(f"Unknown settings: {bad}")
    if not cols:
        return
    await get_settings(db, guild_id)
    sets = ", ".join(f"{k} = ?" for k in cols)
    await db.execute(f"UPDATE autorole_settings SET {sets} WHERE guild_id = ?", (*cols.values(), guild_id))


async def schedule_removal(
    db: Database, guild_id: int, user_id: int, role_id: int, remove_after: str
) -> None:
    await db.execute(
        "INSERT OR IGNORE INTO autorole_pending_removals (guild_id, user_id, role_id, "
        "remove_after) VALUES (?, ?, ?, ?)",
        (guild_id, user_id, role_id, remove_after),
    )


async def cancel_removals(db: Database, guild_id: int, user_id: int, role_ids: Iterable[int]):
    for rid in role_ids:
        await db.execute(
            "DELETE FROM autorole_pending_removals WHERE guild_id = ? AND user_id = ? AND role_id = ?",
            (guild_id, user_id, rid),
        )


async def restart_removals(db: Database, guild_id: int, role_ids: Iterable[int]) -> None:
    """Whoever waits to lose one of these roles waits the whole delay again, from the next update on."""
    await db.executemany(
        "DELETE FROM autorole_pending_removals WHERE guild_id = ? AND role_id = ?",
        [(guild_id, rid) for rid in role_ids],
    )


async def pending_removals(db: Database, guild_id: int, user_id: int) -> dict[int, datetime]:
    """The roles that wait to be taken from somebody -> when their time is over."""
    rows = await db.fetchall(
        "SELECT role_id, remove_after FROM autorole_pending_removals WHERE guild_id = ? AND user_id = ?",
        (guild_id, user_id),
    )
    return {r["role_id"]: datetime.fromisoformat(r["remove_after"]) for r in rows}


async def clear_removal(db: Database, guild_id: int, user_id: int, role_id: int) -> None:
    await cancel_removals(db, guild_id, user_id, [role_id])


# ------------------------------------------------------------------ pure logic


@dataclass(frozen=True)
class Account:
    tag: str
    name: str
    verified: bool
    is_default: bool
    clan_tag: str | None
    clan_role: str | None
    town_hall: int
    builder_hall: int
    trophies: int
    league: str | None
    builder_league: str | None

    @classmethod
    def from_row(cls, r: Row) -> Account:
        return cls(
            tag=r["player_tag"],
            name=r["name"] or r["player_tag"],
            verified=bool(r["verified"]),
            is_default=bool(r["is_default"]),
            clan_tag=r["clan_tag"],
            clan_role=r["clan_role"],
            town_hall=r["town_hall"] or 0,
            builder_hall=r["builder_hall"] or 0,
            trophies=r["trophies"] or 0,
            league=r["league"],
            builder_league=r["builder_league"],
        )


async def linked_users(db: Database, player_tag: str) -> list[int]:
    """The Discord users who linked ``player_tag`` (one, unless links ever overlap)."""
    rows = await db.fetchall("SELECT discord_user_id FROM player_links WHERE player_tag = ?", (player_tag,))
    return [r["discord_user_id"] for r in rows]


async def accounts_by_user(db: Database, user_ids: Iterable[int] | None = None) -> dict[int, list[Account]]:
    """The linked accounts of these Discord users (default: of everybody), each one's default first."""
    sql = (
        "SELECT l.player_tag, l.discord_user_id, l.verified, l.is_default, p.name, p.clan_tag, "
        "p.clan_role, p.town_hall, p.builder_hall, p.trophies, p.league, p.builder_league "
        "FROM player_links l LEFT JOIN players p ON p.player_tag = l.player_tag{} "
        "ORDER BY l.is_default DESC, l.linked_at"
    )
    if user_ids is None:
        rows = await db.fetchall(sql.format(""))
    else:
        ids, rows = list(user_ids), []
        for i in range(0, len(ids), IDS_AT_ONCE):
            chunk = ids[i : i + IDS_AT_ONCE]
            where = f" WHERE l.discord_user_id IN ({','.join('?' * len(chunk))})"
            rows += await db.fetchall(sql.format(where), chunk)
    out: dict[int, list[Account]] = {}
    for r in rows:
        out.setdefault(r["discord_user_id"], []).append(Account.from_row(r))
    return out


@dataclass(frozen=True)
class Mapping:
    kind: str
    scope: str
    key: str
    role_id: int

    @classmethod
    def from_row(cls, r: Row) -> Mapping:
        return cls(r["kind"], r["scope"], r["key"], r["role_id"])


def parse_band(key: str) -> tuple[int, int] | None:
    m = re.fullmatch(r"(\d+)-(\d+)", key)
    return (int(m.group(1)), int(m.group(2))) if m else None


def managed_roles(mappings: Sequence[Mapping]) -> set[int]:
    """Roles the periodic sync owns (war roles are handled by war events)."""
    return {m.role_id for m in mappings if m.kind != "war"}


def desired_roles(
    accounts: Sequence[Account],
    family_clans: Collection[str],
    mappings: Sequence[Mapping],
    *,
    only_verified_clan_roles: bool = False,
    allow_non_family: bool = False,
) -> set[int]:
    """Roles a Discord user should hold given their linked accounts."""
    by: dict[tuple[str, str, str], int] = {(m.kind, m.scope, m.key): m.role_id for m in mappings}
    # League roles match by tier key, so a role set up as "Legend I" still matches "Legend League I".
    league_roles = {tier_key(m.key): m.role_id for m in mappings if m.kind == "league"}
    out: set[int] = set()
    family = [a for a in accounts if a.clan_tag in family_clans]
    considered = accounts if allow_non_family else family
    # The accounts whose clan rank counts.
    trusted = [a for a in family if a.verified or not only_verified_clan_roles]

    for a in trusted:
        for key in (a.clan_role, "everyone"):
            if key and (rid := by.get(("clan_role", a.clan_tag, key))):
                out.add(rid)

    for a in considered:
        if rid := by.get(("town_hall", "", str(a.town_hall))):
            out.add(rid)
        if a.builder_hall and (rid := by.get(("builder_hall", "", str(a.builder_hall)))):
            out.add(rid)
        if a.league and (rid := league_roles.get(tier_key(a.league))):
            out.add(rid)
        if a.builder_league and (rid := by.get(("builder_league", "", a.builder_league.lower()))):
            out.add(rid)
        if is_legend_tier(a.league):
            for m in mappings:
                if m.kind == "trophy_band" and (band := parse_band(m.key)):
                    if band[0] <= a.trophies <= band[1]:
                        out.add(m.role_id)

    fam_keys: set[str] = set()
    if accounts:
        fam_keys.add("linked")
        fam_keys.add("family" if family else "guest")
        if family and len(family) == len(accounts):
            fam_keys.add("exclusive")
        if any(a.verified for a in accounts):
            fam_keys.add("verified")
        if any(a.clan_role in ("leader", "coLeader") for a in trusted):
            fam_keys.add("leaders")
    for key in fam_keys:
        if rid := by.get(("family", "", key)):
            out.add(rid)
    return out


def role_diff(current: set[int], desired: set[int], managed: set[int]) -> tuple[set[int], set[int]]:
    """(to_add, to_remove). Only roles we manage are ever removed."""
    return desired - current, (current & managed) - desired


def pick_account(
    accounts: Sequence[Account], family_clans: Collection[str], preference: str = "default"
) -> tuple[Account | None, bool]:
    """Account used for the nickname, and whether it's a family account."""
    if not accounts:
        return None, False
    family = [a for a in accounts if a.clan_tag in family_clans]
    pool = family or list(accounts)

    def best(xs: Sequence[Account]) -> Account:
        return min(xs, key=lambda a: (-a.town_hall, *trophy_order(a.league, a.trophies)))

    if preference == "best":
        chosen = best(pool)
    else:
        default = next((a for a in pool if a.is_default), None)
        chosen = default or pool[0]
    return chosen, bool(family)


_VARS = {
    "NAME": "name",
    "PLAYER_NAME": "name",
    "TH": "th",
    "TOWN_HALL": "th",
    "ROLE": "role",
    "CLAN_ROLE": "role",
    "ALIAS": "alias",
    "CLAN": "clan",
    "CLAN_NAME": "clan",
    "DISCORD": "discord",
    "DISCORD_NAME": "discord",
}
CLAN_VARS = {"ROLE", "CLAN_ROLE", "ALIAS", "CLAN", "CLAN_NAME"}
_VAR = re.compile(r"\{([^{}]*)\}")
LEAVE_OUT = ("clan", "role", "th", "alias")  # in this order when a nickname is too long; the names stay

# A format is made of pieces with a bar between them; a bracket holds pieces of its own. A bar is one of
# these signs, or any other sign that stands on its own.
_BARS = "|·•/~,:;–—-"
_BRACKETS = dict(["()", "[]", "{}", "<>", "«»", "「」", "『』", "【】", "《》", "（）"])
_GAP = "\0"  # a variable without a value, while the format is tidied; \1 to \6 are the ones with one
_MARKS = "\0-\6"


def _variables(fmt: str) -> set[str]:
    return {v.strip().upper() for v in _VAR.findall(fmt)}


def uses_alias(fmt: str | None) -> bool:
    return "ALIAS" in _variables(fmt or "")


def validate_format(fmt: str, *, family: bool) -> str | None:
    """Error message for an invalid nickname format, or None."""
    if unknown := {f"{{{v}}}" for v in _VAR.findall(fmt) if v.strip().upper() not in _VARS}:
        return f"Unknown variable(s): {', '.join(sorted(unknown))}"
    rest = _VAR.sub("", fmt)
    if rest.count("{") != rest.count("}"):
        return "A variable needs both brackets, for example {NAME}."
    used = _variables(fmt)
    if not used & {"NAME", "PLAYER_NAME", "DISCORD", "DISCORD_NAME"}:
        return "The format must include {NAME} or {DISCORD}."
    if not family and used & CLAN_VARS:
        return "Non-family formats can't use clan variables ({ROLE}, {ALIAS}, {CLAN})."
    return None


def _without_gaps(text: str) -> str:
    """The format without its gaps, so that ``Alice [] TH18`` or ``Alice | | TH18`` can't come out. The
    words that belong to a gap go with it (``TH{TH}``), and a piece or bracket that held nothing else goes
    with the bar in front of it."""
    if _GAP not in text:
        return text
    pairs = {o: c for o, c in _BRACKETS.items() if o in text and c in text}
    brackets = "".join(re.escape(o + c) for o, c in pairs.items())
    bars = rf"[{_BARS}]+|(?<!\S)(?:[^\w\s{_MARKS}{brackets}]|_)+(?!\S)"
    parts = re.split(rf"(\s*(?:{bars})\s*{f'|[{brackets}]' if pairs else ''})", text)
    return _tidied(iter(parts), pairs, "")


def _tidied(parts: Iterator[str], pairs: dict[str, str], closing: str) -> str:
    """The pieces up to the ``closing`` bracket, "" when all of them were gaps."""
    out = bar = piece = ""
    gap = False
    while True:
        words, sign = next(parts, ""), next(parts, "")  # the bar or bracket stands behind the words
        if _GAP in words:
            gap = True
            others = re.search(r"[\1-\6]", words)
            words = re.sub(rf"[^{_MARKS}]*{_GAP}[^\s{_MARKS}]*", "", words) if others else " "
        piece += words
        if sign in pairs:
            inside = _tidied(parts, pairs, pairs[sign])
            piece += f"{sign}{inside}{pairs[sign]}" if inside else " "
            gap = gap or not inside
            continue
        if piece.strip() or not gap:
            out += bar + piece.strip()
            bar = sign
        elif bar == f" {sign.rstrip()}":  # Alice |{ALIAS}|
            bar = " "
        else:
            bar = sign if out else ""
        if sign in ("", closing):
            return out
        piece, gap = "", False


def _filled(fmt: str, values: dict[str, str]) -> str:
    marks = {key: chr(n) for n, key in enumerate(values, 1)}  # so that only the format is tidied, no name

    def mark(m: re.Match[str]) -> str:
        key = _VARS.get(m[1].strip().upper())
        return marks[key] if key and values[key] else _GAP

    text = _without_gaps(_VAR.sub(mark, fmt)).translate({ord(m): values[key] for key, m in marks.items()})
    return re.sub(r"\s+", " ", text).strip()


def format_nickname(
    fmt: str,
    *,
    name: str = "",
    th: int | str = "",
    role: str | None = None,
    alias: str | None = None,
    clan: str | None = None,
    discord: str = "",
) -> str:
    """The nickname a format gives. What has no value leaves nothing behind, and in a nickname that is too
    long whole parts are left out before anything is cut."""
    values = {
        "name": name,
        "th": str(th or ""),  # 0: the bot doesn't know it yet
        "role": NICK_ROLE_LABELS.get(role or "", role or ""),
        "alias": alias or "",
        "clan": clan or "",
        "discord": discord,
    }
    out = _filled(fmt, values)
    for key in LEAVE_OUT:
        if len(out) > NICK_MAX:
            values[key] = ""
            out = _filled(fmt, values)
    if 0 < (over := len(out) - NICK_MAX) < len(discord):
        out = _filled(fmt, values | {"discord": discord[:-over]})
    return out[:NICK_MAX].strip()
