"""What a server has set up, for the pages that go through all of it: /setup list, /setup remove-clan
and /debug."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from clashhero.db.database import Database, Row
from clashhero.repos import autoboards, autoroles, bases, cwl_bases, legends, push_events, reminders, rosters


@dataclass(frozen=True)
class SetUp:
    clans: list[str]  # linked to the server, in display order
    logs: list[Row]
    server_logs: list[Row]
    live: list[Row]
    reminders: list[Row]
    boards: list[Row]
    rosters: list[Row]
    pinging: list[Row]  # the rosters that ping by themselves
    cwl_bases: list[Row]  # the settings of the clans whose CWL base layouts are on
    autoroles: list[Row]

    def only_for(self, tag: str) -> list[str]:
        """What there is for this one clan, so what stops when it's taken off the server."""
        boards = [autoboards.board_clans(r) or self.clans for r in self.boards]
        there = {
            "logs": any(r["clan_tag"] == tag for r in self.logs),
            "live messages": any(r["scope"] == tag for r in self.live),
            "scheduled boards": any([t for t in self.clans if t in shown] == [tag] for shown in boards),
            "reminders": any(tag in r["clans"].split() for r in self.reminders),
            "roster pings": any(r["clan_tag"] == tag for r in self.pinging),
            "war role": any((r["kind"], r["scope"]) == ("war", tag) for r in self.autoroles),
            "CWL base layouts": any(r["clan_tag"] == tag for r in self.cwl_bases),
        }
        return [name for name, on in there.items() if on]


async def set_up(db: Database, guild_id: int) -> SetUp:
    return SetUp(
        clans=await db.get_guild_clans(guild_id),
        logs=await db.get_clan_logs(guild_id),
        server_logs=await db.fetchall("SELECT * FROM server_logs WHERE guild_id = ?", (guild_id,)),
        live=await db.fetchall("SELECT * FROM live_messages WHERE guild_id = ?", (guild_id,)),
        reminders=await reminders.list_reminders(db, guild_id),
        boards=await autoboards.guild_boards(db, guild_id),
        rosters=await rosters.list_rosters(db, guild_id),
        pinging=[r for r in await rosters.autoping_rosters(db) if r["guild_id"] == guild_id],
        cwl_bases=await cwl_bases.enabled_settings(db, guild_id),
        autoroles=await autoroles.get_mappings(db, guild_id),
    )


@dataclass(frozen=True)
class Post:
    """Something the bot posts in a channel by itself, or keeps up to date there."""

    channel_id: int
    what: str  # "log", to count ("3 logs"); one that ends in s is a word for all of them
    embeds: bool = True  # False: plain text
    files: bool = False  # with a picture


async def posts(db: Database, guild_id: int, s: SetUp, now: datetime) -> list[Post]:
    """Everything the bot posts by itself in the channels of a server that has this set up."""
    events = await push_events.list_events(db, guild_id, open_at=now)
    out = [
        *(Post(r["channel_id"], "log") for r in s.logs),
        *(Post(r["channel_id"], "server log") for r in s.server_logs),
        *(Post(r["channel_id"], "live message") for r in s.live),
        *(Post(r["channel_id"], "reminder", embeds=False) for r in s.reminders),
        *(Post(r["channel_id"], "scheduled board") for r in s.boards),
        *(Post(r["channel_id"], "roster") for r in s.rosters if r["message_id"]),
        *(Post(r["autoping_channel_id"] or r["channel_id"], "roster ping", embeds=False) for r in s.pinging),
        *(Post(r["channel_id"], "base layout", files=r["picture"]) for r in await bases.posted(db, guild_id)),
        *(Post(r["channel_id"], "CWL bases", files=True) for r in s.cwl_bases),
        *(
            Post(r["channel_id"], "legend alert")
            for r in await legends.list_subscriptions(db, guild_id=guild_id)
        ),
        # Once in each channel: the standings and the winners mostly share one.
        *(
            Post(c, "push event")
            for e in events
            for c in {e.channel_id, e.leaders_channel_id, e.winners_channel_id or e.channel_id}
        ),
    ]
    return [p for p in out if p.channel_id]  # an alert by direct message has channel 0
