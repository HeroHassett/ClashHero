"""Player battle log (``GET /players/{tag}/battlelog``): parsing and bookkeeping.

The endpoint returns a player's most recent battles (the last 50, every type, but of the ranked ones
only the last 16 attacks and the last 16 defenses), newest first, with opponent, stars, destruction,
loot and the attacking army's share code. coc.py 4.0 doesn't wrap it, so :func:`fetch_battles` calls
it directly.

``battleType`` values seen: ``legend`` (Legend I), ``ranked`` (other ranked tiers) and
``homeVillage`` (regular multiplayer). It does not include the trophy change per battle: that
follows from the stars and the destruction (:func:`rule_trophies`).
"""

from __future__ import annotations

import logging
import math
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import quote

import coc

from clashhero.utils.ranked import LEGEND_ONE, daily_attack_cap
from clashhero.utils.seasons import BATTLE_OVERRUN, battle_day_id, legend_day_bounds

log = logging.getLogger(__name__)

# What the API returns at most; the battles before those are gone.
BATTLE_LOG_SIZE = 50  # of every type (checked 2026-11-30)
LOG_BATTLES_PER_SIDE = 16  # ranked attacks, and as many defenses (checked 2026-12-24, over 200 logs)

RANKED_TYPES = frozenset({"legend", "ranked"})
KNOWN_TYPES = RANKED_TYPES | {"homeVillage"}
# If trophies move but no ranked battle shows up within this window (e.g. a new battle type after
# a game update), the collector falls back to inferring the battle from the trophy change.
PENDING_TIMEOUT = timedelta(minutes=30)
# A battle is dated by its end and can take the API some minutes to show: one that ended this long
# before a read of the player may still be missing from it.
BATTLE_LAG = timedelta(minutes=10)

_warned_types: set[str] = set()


def note_unknown_types(battles: Iterable[Battle]) -> set[str]:
    """Log each battle type this version doesn't recognise, once. Returns the new ones."""
    new = {b.battle_type for b in battles if b.unknown} - _warned_types
    for t in sorted(new):
        log.warning(
            "Unknown battle log type %r; it isn't treated as ranked. "
            "See 'What to change after a game update' in docs/self-hosting.md.",
            t,
        )
    _warned_types.update(new)
    return new


@dataclass(frozen=True)
class Battle:
    timestamp: str  # API format, e.g. "20261104T020237.000Z" (sorts chronologically)
    battle_type: str
    attack: bool
    opponent_tag: str
    opponent_name: str
    opponent_th: int | None
    stars: int
    destruction: int
    army_share_code: str | None

    @property
    def key(self) -> str:
        return f"{self.timestamp}|{'A' if self.attack else 'D'}|{self.opponent_tag}"

    @property
    def ranked(self) -> bool:
        return self.battle_type in RANKED_TYPES

    @property
    def unknown(self) -> bool:
        """Whether its type is new to this version: after a game update it may well be a ranked one."""
        return self.battle_type not in KNOWN_TYPES

    @property
    def kind(self) -> str:
        return "attack" if self.attack else "defense"

    @property
    def occurred_at(self) -> datetime:
        """When it ended."""
        return parse_timestamp(self.timestamp)

    @property
    def legend_day(self) -> str:
        """The legend day it counts for."""
        return battle_day_id(self.occurred_at, weekly=self.battle_type == "ranked")


def parse_timestamp(raw: str) -> datetime:
    return datetime.strptime(raw, "%Y%m%dT%H%M%S.%fZ").replace(tzinfo=UTC)


def _town_hall(raw: Any) -> int | None:
    """The log's ``opponentTownHallLevel`` counts from zero (a Town Hall 18 opponent reads 17),
    unlike ``townHallLevel`` on a player's profile."""
    return raw + 1 if isinstance(raw, int) else None


def parse_battles(items: Iterable[dict[str, Any]]) -> list[Battle]:
    out = []
    for it in items or ():
        ts = it.get("battleTimestamp")
        if not ts:
            continue
        out.append(
            Battle(
                timestamp=ts,
                battle_type=str(it.get("battleType") or ""),
                attack=bool(it.get("attack")),
                opponent_tag=it.get("opponentPlayerTag") or "",
                opponent_name=it.get("opponentName") or "?",
                opponent_th=_town_hall(it.get("opponentTownHallLevel")),
                stars=int(it.get("stars") or 0),
                destruction=int(it.get("destructionPercentage") or 0),
                army_share_code=it.get("armyShareCode"),
            )
        )
    return out


def known_opponent(
    tag: str | None, name: str | None, town_hall: int | None
) -> tuple[str | None, str | None, int | None]:
    """A stored opponent's tag, name and Town Hall, as far as the game gave them. For about one battle in a
    thousand its log names nobody: ``parse_battles`` made "", "?" and a Town Hall 1 of that."""
    name = None if name == "?" else name
    return tag or None, name, town_hall if tag or name else None


async def fetch_battles(client: coc.Client, tag: str, *, fresh: bool = False) -> tuple[list[Battle], int]:
    """A player's battle log and how many items the API returned (see :func:`log_reaches`).
    ``fresh``: not from coc.py's cache. Raises coc.py's errors (maintenance, not found, ...); the
    collector guards its own calls."""
    http = client.http
    route = coc.http.Route("GET", http.base_url, f"/players/{quote(tag, safe='')}/battlelog")
    data = await http.request(route, **({"lookup_cache": False} if fresh else {}))
    items = (data.get("items") or []) if isinstance(data, dict) else []
    return parse_battles(items), len(items)


def log_reaches(
    battles: Sequence[Battle],
    start: datetime,
    items: int,
    end: datetime | None = None,
    cap: int | None = None,
) -> bool:
    """Whether a battle log read with ``items`` entries still has every ranked battle since ``start``:
    a full log, or a full side of it (attacks, defenses), only goes back to its oldest battle. With
    ``end`` and ``cap``, whether it has those of a day: a side with ``cap`` Legend League I battles
    that day has all."""
    log_cut = items >= BATTLE_LOG_SIZE and not any(b.occurred_at < start for b in battles)
    for attack in (True, False):
        side = [b for b in battles if b.ranked and b.attack == attack]
        if end is not None and cap:
            if sum(b.battle_type == "legend" and start <= b.occurred_at < end for b in side) >= cap:
                continue
        if log_cut or (len(side) >= LOG_BATTLES_PER_SIDE and min(b.occurred_at for b in side) >= start):
            return False
    return True


def shows_day(battles: Sequence[Battle], day: str, *, defenses: bool = False) -> bool:
    """Whether the battle log shows every battle (or every defense) of a legend day."""
    start, end = legend_day_bounds(datetime.fromisoformat(f"{day}T12:00:00+00:00"))
    shown = [b for b in battles if not (defenses and b.ranked and b.attack)]
    cap = daily_attack_cap(LEGEND_ONE)
    return log_reaches(shown, start + BATTLE_OVERRUN, len(battles), end + BATTLE_OVERRUN, cap)


@dataclass
class Cursor:
    """What we've already processed for a player: newest timestamp seen, the battle keys at that
    timestamp, the trophy change no battle explains yet, and how far their legend days are worked
    out (services.legend_days)."""

    timestamp: str | None = None
    keys: list[str] = field(default_factory=list)
    pending_delta: int = 0
    pending_since: str | None = None  # ISO time that change was first seen
    settled_day: str | None = None  # the last legend day whose start the trophy count confirmed
    first_day: str | None = None  # the first day kept at the first look: the log had cut the ones before
    first_look: str | None = None  # ISO time of that look

    @property
    def blank(self) -> bool:
        """Whether this player's days haven't been looked at yet."""
        return self.timestamp is None and self.settled_day is None

    def to_json(self) -> dict:
        return asdict(self)

    @classmethod
    def from_json(cls, d: dict | None) -> Cursor:
        d = d or {}
        return cls(
            d.get("timestamp"),
            list(d.get("keys") or []),
            int(d.get("pending_delta") or 0),
            d.get("pending_since"),
            d.get("settled_day"),
            d.get("first_day"),
            d.get("first_look"),
        )


def take_new(battles: Sequence[Battle], cursor: Cursor | None) -> tuple[list[Battle], Cursor]:
    """Battles newer than ``cursor``, oldest first, plus the advanced cursor.

    With no cursor (first look at this player) everything is treated as already seen, so a
    newly tracked player doesn't flood alerts with old battles.
    """
    if not battles:
        return [], cursor or Cursor()
    newest = max(b.timestamp for b in battles)
    keys_at_newest = sorted(b.key for b in battles if b.timestamp == newest)
    if cursor is None or cursor.timestamp is None:
        return [], replace(cursor or Cursor(), timestamp=newest, keys=keys_at_newest)
    fresh = [
        b
        for b in battles
        if b.timestamp > cursor.timestamp or (b.timestamp == cursor.timestamp and b.key not in cursor.keys)
    ]
    fresh.sort(key=lambda b: b.timestamp)
    if newest < cursor.timestamp:  # stale response; keep our cursor
        return fresh, cursor
    if newest == cursor.timestamp:
        keys_at_newest = sorted(set(cursor.keys) | set(keys_at_newest))
    return fresh, replace(cursor, timestamp=newest, keys=keys_at_newest)


def battles_since(battles: Iterable[Battle], read: datetime) -> list[Battle]:
    """The battles a read of the player at ``read`` may not have shown yet: for a log there's no
    :class:`Cursor` for."""
    return [b for b in battles if b.occurred_at >= read - BATTLE_LAG]


def starts_over(battles: Sequence[Battle], cursor: Cursor | None) -> bool:
    """Whether the log can't be read on from ``cursor``: nobody read it before, it was empty then although
    there had been battles, or it was cut after the newest battle known, so the ones in between are lost.
    None are if it shows every day in full, from the last certain one or its first new battle on: in Legend
    League I it always holds today and the day before."""
    if cursor is None or cursor.blank:
        return True
    if cursor.timestamp is None:
        looked = cursor.first_look
        return bool(looked) and any(b.occurred_at < datetime.fromisoformat(looked) for b in battles)
    if log_reaches(battles, parse_timestamp(cursor.timestamp) + timedelta(seconds=1), len(battles)):
        return False
    if cursor.settled_day is None:
        return True
    new = {b.legend_day for b in battles if b.ranked and b.timestamp > cursor.timestamp}
    day, newest = min(new | {cursor.settled_day}), max(b.legend_day for b in battles)
    while day <= newest:
        if not shows_day(battles, day):
            return True
        day = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
    return False


def even_split(total: int, n: int) -> list[int]:
    """``total`` trophies over ``n`` battles, as evenly as whole numbers allow."""
    if n <= 0:
        return []
    sign = 1 if total >= 0 else -1
    base, rem = divmod(abs(total), n)
    return [sign * (base + (1 if i < rem else 0)) for i in range(n)]


def army_link(share_code: str | None) -> str | None:
    """In-game "copy army" deep link for a battle's army share code."""
    if not share_code:
        return None
    return f"https://link.clashofclans.com/en?action=CopyArmy&army={share_code}"


# ------------------------------------------------------------------ trophies per battle

# Trophies an attack earns by stars and destruction %, in steps (the game's ranked curve):
#   3★: 40
#   2★: 16 at 50%, +1 for every full 3% above that (99% = 32)
#   1★: 5 at 1%, +1 for every full 9% above that (88% = 14, 99% = 15)
# Checked against the game's battle log: 2★ 69/83/86/92/97/99% = 22/27/28/30/31/32 and
# 1★ 56/88% = 11/14. (A share of destruction such as 0.32 x 92% = 29 is a trophy off in places.)
# In Legend I the defender loses what the attacker earns, and nothing at 0★. What a 0★ attack earns
# there isn't known (1 trophy at 15% and at 19%): the trophy count tells.
RANKED_BATTLE_TROPHIES = 40


def attack_trophies(stars: int, destruction: int) -> int | None:
    """Trophies for 1-3 stars at ``destruction`` %, or None for other star counts."""
    d = max(0, min(100, int(destruction or 0)))
    if stars == 3:
        return RANKED_BATTLE_TROPHIES
    if stars == 2:
        return 16 + max(0, d - 50) // 3
    if stars == 1:
        return 5 + max(0, d - 1) // 9
    return None


# Tiers below Legend I (battle type "ranked"): the attacker earns the same, 0★ earning 8% of the
# destruction (0-4 trophies), and the defender gains what's left of 40 (0 against a triple). The
# API's trophy count adds them all up over the week, so a rise doesn't say what each battle of
# several brought: this rule does. db/fixes.sql applies it to stored rows; keep the two in step.
RANKED_ZERO_STAR_RATE = 0.08


def legend_trophies(b: Battle) -> int | None:
    """Signed trophies for a Legend I battle (+ attack, - defense), or None when unknown
    (other battle types, or 0-star attacks)."""
    if b.battle_type != "legend":
        return None
    if b.stars == 0 and not b.attack:
        return 0
    value = attack_trophies(b.stars, b.destruction)
    if value is None:
        return None
    return value if b.attack else -value


def ranked_trophies(b: Battle) -> int | None:
    """Trophies gained in a battle below Legend I (attack or defense; both gain), or None for
    other battle types. A base that held (0 stars) gets all 40, whatever its attacker earned."""
    if b.battle_type != "ranked" or not 0 <= b.stars <= 3:
        return None
    if b.stars == 0 and not b.attack:
        return RANKED_BATTLE_TROPHIES
    gain = attack_trophies(b.stars, b.destruction)
    if gain is None:  # 0 stars
        gain = math.floor(max(0, b.destruction) * RANKED_ZERO_STAR_RATE + 0.5)
    return gain if b.attack else RANKED_BATTLE_TROPHIES - gain


def rule_trophies(b: Battle) -> int | None:
    """Trophies from the stars/destruction rule (Legend I or the tiers below), or None."""
    return legend_trophies(b) if b.battle_type == "legend" else ranked_trophies(b)


def estimate_legend_result(trophies: int) -> tuple[int, int] | None:
    """(stars, destruction %) a Legend I battle most likely had, from its trophy change alone, for
    battles inferred from trophy changes (the battle log can lag behind for defenses). The amount
    fixes the stars (see attack_trophies): 40 is a triple, 16-32 two stars, 5-15 one star; 0-4
    and 33-39 aren't from the rule (None). The % is the middle of the step's range."""
    t = abs(trophies)
    if t == 40:
        return 3, 100
    if 16 <= t <= 32:
        return 2, min(99, 51 + 3 * (t - 16))
    if 5 <= t <= 15:
        return 1, min(99, 5 + 9 * (t - 5))
    return None
