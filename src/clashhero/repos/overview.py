"""What a server has set up, for the pages that go through all of it: /setup list, /setup remove-clan,
/debug and the next steps in /help."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from clashhero.db.database import Database, Row
from clashhero.repos import autoboards, autoroles, bases, cwl_bases, legends, push_events, reminders, rosters
from clashhero.repos import requirements as rules


@dataclass(frozen=True)
class Post:
    """Something the bot posts in a channel by itself, or keeps up to date there."""

    channel_id: int
    what: str  # "log", to count ("3 logs"); one that ends in s is a word for all of them
    embeds: bool = True  # False: plain text
    files: bool = False  # with a picture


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
    requirements: list[rules.Setup]  # of the clans that have some
    autoroles: list[Row]

    def of(self, tag: str) -> SetUp:
        """The part of it for one clan, or with "" what isn't for clans one by one: the server's own
        logs, a board for all clans."""
        return SetUp(
            clans=[t for t in self.clans if t == tag],
            logs=[r for r in self.logs if r["clan_tag"] == tag],
            server_logs=[] if tag else self.server_logs,
            live=[r for r in self.live if r["scope"] == tag],
            reminders=[r for r in self.reminders if tag in r["clans"].split()],
            boards=[r for r in self.boards if tag in (autoboards.board_clans(r) or [""])],
            rosters=[r for r in self.rosters if r["clan_tag"] == tag],
            pinging=[r for r in self.pinging if r["clan_tag"] == tag],
            cwl_bases=[r for r in self.cwl_bases if r["clan_tag"] == tag],
            requirements=[r for r in self.requirements if r.clan_tag == tag],
            autoroles=[r for r in self.autoroles if r["scope"] == tag],
        )

    def ends_with(self, tag: str) -> list[str]:
        """What stops when this clan is taken off the server."""
        its = self.of(tag)
        # A board goes on for the other clans it shows.
        shown = [autoboards.board_clans(r) or self.clans for r in self.boards]
        stops = {
            "logs": its.logs,
            "live messages": its.live,
            "scheduled boards": [b for b in shown if [t for t in self.clans if t in b] == [tag]],
            "reminders": its.reminders,
            "roster pings": its.pinging,
            "war role": [r for r in its.autoroles if r["kind"] == "war"],
            "CWL bases": its.cwl_bases,
            "requirement reports": [r for r in its.requirements if r.channel_id and r.posts],
        }
        return [name for name, there in stops.items() if there]

    def posts(self) -> list[Post]:
        """What all this posts by itself, and where."""
        rosters = [r for r in self.rosters if r["message_id"]]
        out = [
            *(Post(r["channel_id"], "log") for r in self.logs),
            *(Post(r["channel_id"], "server log") for r in self.server_logs),
            *(Post(r["channel_id"], "live message") for r in self.live),
            *(Post(r["channel_id"], "reminder", embeds=False) for r in self.reminders),
            *(Post(r["channel_id"], "scheduled board") for r in self.boards),
            *(Post(r["channel_id"], "roster") for r in rosters),
            *(
                Post(r["autoping_channel_id"] or r["channel_id"], "roster ping", embeds=False)
                for r in self.pinging
            ),
            *(Post(r["channel_id"], "CWL bases", files=True) for r in self.cwl_bases),
            *(Post(r.channel_id, "requirement reports") for r in self.requirements if r.posts),
        ]
        return [p for p in out if p.channel_id]


async def set_up(db: Database, guild_id: int) -> SetUp:
    """Without what rests: a reminder, a board or an autorole that is only for clans that were taken off the
    server does nothing until one of them is added again."""
    clans = await db.get_guild_clans(guild_id)
    here = set(clans)
    return SetUp(
        clans=clans,
        logs=await db.get_clan_logs(guild_id),
        server_logs=await db.fetchall("SELECT * FROM server_logs WHERE guild_id = ?", (guild_id,)),
        live=await db.fetchall("SELECT * FROM live_messages WHERE guild_id = ?", (guild_id,)),
        reminders=[
            r for r in await reminders.list_reminders(db, guild_id) if here.intersection(r["clans"].split())
        ],
        boards=[
            r
            for r in await autoboards.guild_boards(db, guild_id)
            if here.intersection(autoboards.board_clans(r) or clans)
        ],
        rosters=await rosters.list_rosters(db, guild_id),
        pinging=[r for r in await rosters.autoping_rosters(db) if r["guild_id"] == guild_id],
        cwl_bases=await cwl_bases.enabled_settings(db, guild_id),
        requirements=list((await rules.of_server(db, guild_id)).values()),
        autoroles=[r for r in await autoroles.get_mappings(db, guild_id) if r["scope"] in {"", *here}],
    )


async def other_posts(db: Database, guild_id: int, now: datetime) -> list[Post]:
    """What else the bot posts by itself in a server: what single commands and people start."""
    alerts = await legends.list_subscriptions(db, guild_id=guild_id)
    events = await push_events.list_events(db, guild_id, open_at=now)
    return [
        *(Post(r["channel_id"], "base layout", files=r["picture"]) for r in await bases.posted(db, guild_id)),
        *(Post(r["channel_id"], "legend alert") for r in alerts if r["attacks"] or r["defenses"]),
        *(Post(r["channel_id"], "legend reminder", files=True) for r in alerts if r["day_end_reminder"]),
        # Once in each channel: the standings and the winners mostly share one.
        *(
            Post(c, "push event")
            for e in events
            for c in {e.channel_id, e.leaders_channel_id, e.winners_channel_id or e.channel_id}
        ),
    ]
