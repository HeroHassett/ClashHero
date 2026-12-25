"""Typed events produced by the collector (services/collector.py).

Each event is dispatched on the bot as ``bot.dispatch(event.event_name, event)``, so a cog
listens with e.g.::

    @commands.Cog.listener()
    async def on_clash_member_join(self, event: MemberJoined): ...

Events describe what changed; consumers decide which guilds/channels care
(via ``db.clan_log_targets(clan_tag, log_type)``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import ClassVar

from clashhero.services.snapshots import MemberSnap


@dataclass(frozen=True)
class ClashEvent:
    event_name: ClassVar[str] = "clash_event"


@dataclass(frozen=True)
class Change(ClashEvent):
    """Something that differs between two reads of a clan, a player, a war or a raid weekend. ``since``: the
    earlier read, when that was a while ago (the bot was off, the API down, the player not followed): it
    happened some time after that. None: it was minutes ago, so this is news."""

    since: datetime | None = field(default=None, kw_only=True)


# ---------------------------------------------------------------- clan / membership


@dataclass(frozen=True)
class MemberJoined(Change):
    event_name: ClassVar[str] = "clash_member_join"
    clan_tag: str
    clan_name: str
    member: MemberSnap
    member_count: int


@dataclass(frozen=True)
class MemberLeft(Change):
    event_name: ClassVar[str] = "clash_member_leave"
    clan_tag: str
    clan_name: str
    member: MemberSnap
    member_count: int


@dataclass(frozen=True)
class RoleChanged(Change):
    event_name: ClassVar[str] = "clash_role_change"
    clan_tag: str
    clan_name: str
    player_tag: str
    name: str
    old_role: str
    new_role: str


@dataclass(frozen=True)
class NameChanged(Change):
    event_name: ClassVar[str] = "clash_name_change"
    clan_tag: str | None
    player_tag: str
    old_name: str
    new_name: str


@dataclass(frozen=True)
class DonationsChanged(Change):
    """Positive deltas since the previous poll."""

    event_name: ClassVar[str] = "clash_donations"
    clan_tag: str
    clan_name: str
    player_tag: str
    name: str
    donated: int
    received: int


@dataclass(frozen=True)
class TownHallUpgraded(Change):
    event_name: ClassVar[str] = "clash_town_hall_upgrade"
    clan_tag: str | None
    player_tag: str
    name: str
    old_level: int
    new_level: int


@dataclass(frozen=True)
class LeagueChanged(Change):
    event_name: ClassVar[str] = "clash_league_change"
    clan_tag: str | None
    player_tag: str
    name: str
    old_league: str | None
    new_league: str | None


@dataclass(frozen=True)
class WarPreferenceChanged(Change):
    event_name: ClassVar[str] = "clash_war_preference"
    clan_tag: str | None
    player_tag: str
    name: str
    opted_in: bool


@dataclass(frozen=True)
class ClanAttributeChanged(Change):
    """attribute is one of: level, war_league, capital_league, capital_hall."""

    event_name: ClassVar[str] = "clash_clan_change"
    clan_tag: str
    clan_name: str
    attribute: str
    old: object
    new: object


@dataclass(frozen=True)
class ClanSettingsChanged(Change):
    """Clan description, requirements, type, war frequency, location, labels, ... changed.
    ``changes`` items are (setting, old, new)."""

    event_name: ClassVar[str] = "clash_clan_settings"
    clan_tag: str
    clan_name: str
    changes: tuple[tuple[str, object, object], ...]


# ---------------------------------------------------------------- progression


@dataclass(frozen=True)
class ClanGamesProgress(Change):
    event_name: ClassVar[str] = "clash_clan_games"
    clan_tag: str | None
    player_tag: str
    name: str
    points: int  # delta since last poll
    total: int  # points this Clan Games so far


@dataclass(frozen=True)
class CapitalContribution(Change):
    event_name: ClassVar[str] = "clash_capital_contribution"
    clan_tag: str | None
    player_tag: str
    name: str
    amount: int


@dataclass(frozen=True)
class LegendBattle(ClashEvent):
    """A ranked attack or defense. ``trophies`` is signed.

    When the battle came from the player's battle log, the opponent/stars/destruction/army fields
    are set (``from_battle_log`` is True); otherwise it was inferred from a trophy change and those
    fields are None. ``event_id`` is the legend_events row id.
    """

    event_name: ClassVar[str] = "clash_legend_battle"
    player_tag: str
    name: str
    clan_tag: str | None
    kind: str  # attack | defense
    trophies: int
    trophies_after: int
    occurred_at: datetime
    legend_day: str
    event_id: int | None = None
    battle_type: str | None = None  # legend | ranked
    opponent_tag: str | None = None
    opponent_name: str | None = None
    opponent_th: int | None = None
    stars: int | None = None
    destruction: int | None = None
    army_share_code: str | None = None

    @property
    def from_battle_log(self) -> bool:
        return self.opponent_tag is not None


@dataclass(frozen=True)
class UnitsUpgraded(Change):
    """Home-village troop/spell/hero/pet/equipment levels that went up since the last poll.
    ``changes`` items are (kind, unit name, old level or None if newly unlocked, new level)."""

    event_name: ClassVar[str] = "clash_units_upgraded"
    clan_tag: str | None
    player_tag: str
    name: str
    town_hall: int
    changes: tuple[tuple[str, str, int | None, int], ...]


@dataclass(frozen=True)
class SuperTroopsBoosted(Change):
    event_name: ClassVar[str] = "clash_super_troops_boosted"
    clan_tag: str | None
    player_tag: str
    name: str
    troops: tuple[str, ...]  # newly active super troops


@dataclass(frozen=True)
class PlayerClanChanged(Change):
    """A player's clan changed between polls (left, joined, or moved). Either tag may be None."""

    event_name: ClassVar[str] = "clash_player_clan_changed"
    player_tag: str
    name: str
    old_clan_tag: str | None
    new_clan_tag: str | None
    new_clan_name: str | None


# ---------------------------------------------------------------- war / capital


@dataclass(frozen=True)
class WarAttackMade(Change):
    """A new attack in a tracked clan's war (by either side). ``attack`` is a war_attacks row
    as a dict; ``war`` is a wars row as a dict, with the score right after this attack."""

    event_name: ClassVar[str] = "clash_war_attack"
    clan_tag: str
    war: dict
    attack: dict
    attacker_name: str
    defender_name: str


@dataclass(frozen=True)
class WarStateChanged(ClashEvent):
    """old_state is None for a newly seen war. On ``warEnded`` consumers can query
    war_members/war_attacks for missed attacks."""

    event_name: ClassVar[str] = "clash_war_state"
    clan_tag: str
    war: dict
    old_state: str | None
    new_state: str


@dataclass(frozen=True)
class WarUpdated(ClashEvent):
    """Fired after every war poll (for live embeds)."""

    event_name: ClassVar[str] = "clash_war_update"
    clan_tag: str
    war: dict


@dataclass(frozen=True)
class CWLRoundPrepared(ClashEvent):
    """A CWL round entered preparation. ``lineup`` is (tag, name, Town Hall) in map order; only round 1
    is stored as a war before it starts (a later one would hide the round that's on)."""

    event_name: ClassVar[str] = "clash_cwl_round_prepared"
    clan_tag: str
    season: str
    round_no: int
    war_tag: str
    locks_at: datetime
    lineup: tuple[tuple[str, str, int], ...]
    opponent_tag: str | None = None
    opponent_name: str | None = None
    opponent_badge_url: str | None = None
    opponent_lineup: tuple[tuple[str, str, int], ...] = ()
    team_size: int | None = None
    prepared_at: datetime | None = None  # when the preparation began


@dataclass(frozen=True)
class RaidAttacksMade(Change):
    event_name: ClassVar[str] = "clash_raid_attack"
    clan_tag: str
    player_tag: str
    name: str
    attacks: int  # delta
    loot: int  # delta
    total_attacks: int
    attack_limit: int
    weekend_end: datetime


@dataclass(frozen=True)
class RaidWeekendEnded(ClashEvent):
    event_name: ClassVar[str] = "clash_raid_end"
    clan_tag: str
    start_time: str


@dataclass(frozen=True)
class MaintenanceChanged(ClashEvent):
    event_name: ClassVar[str] = "clash_maintenance"
    started: bool
    at: datetime
    since: datetime | None = None  # on the "ended" event: when the outage started
    outage: bool = False  # not maintenance: the API stopped responding
    refused: bool = False  # ... or it refuses the bot's key (an outage too)
