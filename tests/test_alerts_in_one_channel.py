"""A channel where several people follow the same player, or where the clan's log goes too: every battle
and every one-hour reminder comes there once, for all of them."""

from datetime import UTC, datetime, timedelta

import pytest
from test_event_to_post import Channel, bot

from clashhero.cogs import legends as cog
from clashhero.events import LegendBattle
from clashhero.repos import legends as repo
from clashhero.services import outbox

AMY, BOB = "#2PQ8VLYC0", "#8LQ2PYVGJ"
HERE, THERE = 55, 66  # channels
RESET = datetime(2026, 11, 8, 5, tzinfo=UTC)


class Server:
    """A server with two channels. Its people are 1, 2 and 3."""

    def __init__(self, db, monkeypatch):
        self.db, self.now = db, RESET - timedelta(hours=12)
        self.places = {place: Channel(place) for place in (HERE, THERE, 1, 2, 3)}
        app = bot(db, self.places[HERE], self.places[THERE], get_user=self.places.get)
        self.legends = cog.Legends(app)
        for module in (cog, outbox):
            monkeypatch.setattr(module, "_now", lambda: self.now)

        async def no_card(*_):
            return cog.DayCard(None, None)

        monkeypatch.setattr(cog, "stored_day_card", no_card)

    async def follow(self, who, channel=HERE, *, player=AMY, role=None, **options):
        await repo.add_subscription(
            self.db,
            guild_id=1,
            user_id=who,
            player_tag=player,
            channel_id=channel,
            ping_role_id=role,
            created_by=who,
            **options,
        )

    async def battle(self, kind="defense"):
        trophies = 40 if kind == "attack" else -40
        event = LegendBattle(AMY, "Amy", "#C", kind, trophies, 5000, self.now, "2026-11-07")
        await self.legends.on_clash_legend_battle(event)

    async def last_hour(self, minutes=50):
        """The bot's round so many minutes before the reset."""
        self.now = RESET - timedelta(minutes=minutes)
        await cog.Legends.reminder_loop.coro(self.legends)

    def said(self, place=HERE):
        """What stands above each post in a channel, or in somebody's direct messages."""
        return [post.get("content") for post in self.places[place].posts]


@pytest.fixture
async def server(db, monkeypatch):
    for tag, name in ((AMY, "Amy"), (BOB, "Bob")):
        await db.execute(
            "INSERT INTO players (player_tag, name, town_hall, trophies, league, updated_at) "
            "VALUES (?, ?, 18, 5000, 'Legend League I', 'x')",
            (tag, name),
        )
    return Server(db, monkeypatch)


# ------------------------------------------------------------------ battles


async def test_a_battle_comes_once_however_many_people_follow_the_player(server):
    for who, role in ((1, None), (2, 7), (3, 7)):
        await server.follow(who, role=role)
    await server.battle()
    assert server.said() == ["<@&7>"]


async def test_the_roles_of_all_alerts_are_pinged(server):
    for who, role in ((1, 7), (2, None), (3, 8)):
        await server.follow(who, role=role)
    await server.battle()
    assert server.said() == ["<@&7> <@&8>"]


async def test_the_clans_log_and_an_alert_make_one_post(server):
    """With the colour of the log. Another server's log pings only its own role."""
    await server.db.set_clan_log(1, "#C", "legend_battles", HERE, 8, 0x123456)
    await server.db.set_clan_log(2, "#C", "legend_battles", THERE, 9)
    for who, role in ((1, 7), (2, 8)):
        await server.follow(who, role=role)
    await server.battle()
    assert (server.said(), server.said(THERE)) == (["<@&8> <@&7>"], ["<@&9>"])
    assert server.places[HERE].posts[0]["embed"].color.value == 0x123456


async def test_an_attack_pings_only_the_logs_role(server):
    await server.db.set_clan_log(1, "#C", "legend_battles", HERE, 8)
    await server.follow(1, role=7)
    await server.battle("attack")
    assert server.said() == ["<@&8>"]


async def test_an_alert_that_isnt_for_this_battle_pings_nobody(server):
    await server.follow(1, role=7, defenses=False)
    await server.follow(2)
    await server.battle()
    assert server.said() == [None]


@pytest.mark.parametrize("league", ["Legend League I", "Legend League II"])
async def test_for_a_battle_that_nobody_wants_only_that_is_looked_up(server, monkeypatch, league):
    """In the clan's logs and the alerts for the player. That goes for most battles, and for each of them the
    whole week was read and a post built."""
    await server.db.execute("UPDATE players SET league = ?", (league,))
    await server.follow(1, defenses=False)
    await server.db.set_clan_log(1, "#C", "legend_daily", HERE)
    asked = []

    def counted(read):
        async def ask(sql, *params):
            asked.append(sql)
            return await read(sql, *params)

        return ask

    for name in ("fetchone", "fetchall"):
        monkeypatch.setattr(server.db, name, counted(getattr(server.db, name)))
    await server.battle("defense")
    assert (server.said(), len(asked)) == ([], 2)
    await server.battle("attack")
    assert len(server.said()) == 1


async def test_everybody_gets_their_own_direct_message(server):
    for who, channel in ((1, 0), (2, 0), (1, HERE), (2, HERE)):
        await server.follow(who, channel)
    await server.battle()
    assert [len(server.said(place)) for place in (1, 2, HERE)] == [1, 1, 1]


# ------------------------------------------------------------------ reminders


async def test_a_reminder_comes_once_however_many_people_asked_for_it(server):
    await server.db.link_player(AMY, 77)
    for who in (1, 2, 3):
        await server.follow(who, reminder=True)
    for minutes in (50, 49):
        await server.last_hour(minutes)
    assert server.said() == ["<@77>"]


async def test_somebody_new_doesnt_bring_the_reminder_again(server):
    await server.follow(1, reminder=True)
    await server.last_hour(50)
    await server.follow(2, reminder=True)
    await server.last_hour(40)
    assert len(server.said()) == 1


async def test_a_removed_alert_takes_nobody_elses_reminder_along(server):
    """Nor does the channel get it again."""
    for who in (1, 2):
        await server.follow(who, reminder=True)
    await server.last_hour(50)
    await server.db.execute("DELETE FROM legend_subscriptions WHERE user_id = 1")
    await server.last_hour(40)
    assert len(server.said()) == 1
    server.now += timedelta(days=1)
    await cog.Legends.reminder_loop.coro(server.legends)
    assert len(server.said()) == 2


async def test_each_player_and_each_place_has_its_own_reminder(server):
    for who, channel, player in ((1, HERE, AMY), (1, HERE, BOB), (1, THERE, AMY), (1, 0, AMY), (2, 0, AMY)):
        await server.follow(who, channel, player=player, reminder=True)
    await server.last_hour()
    assert [len(server.said(place)) for place in (HERE, THERE, 1, 2)] == [2, 1, 1, 1]
