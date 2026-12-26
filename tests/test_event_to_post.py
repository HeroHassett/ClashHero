"""The last step from an event, a command or the clock to what people get: a post, a saved setting, a
deleted record, a role. The pieces before it have their own tests."""

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, create_autospec

import discord
import pytest
from discord import app_commands
from test_autoroles import MEMBER, clan_world, role_ids, store_player
from test_logs import raid_events, raid_weekend
from test_resilience import restore_tiers  # noqa: F401  (fixture)
from test_war import add_war

from clashhero import events as ev
from clashhero.bot import ClashHeroBot
from clashhero.cogs.accounts import Accounts
from clashhero.cogs.autoroles import Autoroles
from clashhero.cogs.legends import BOARD_KIND, Legends
from clashhero.cogs.live import Live
from clashhero.cogs.logs import Logs
from clashhero.cogs.privacy import ConfirmDelete, Privacy
from clashhero.cogs.reminders import Reminders
from clashhero.cogs.rosters import Rosters
from clashhero.cogs.setup import Setup
from clashhero.cogs.todo import Todo
from clashhero.cogs.war import War
from clashhero.config import Config
from clashhero.repos import autoroles as autorole_repo
from clashhero.repos import legends as legend_repo
from clashhero.repos import reminders as reminder_repo
from clashhero.repos import rosters as roster_repo
from clashhero.repos import war as war_repo
from clashhero.services.outbox import send_clan_log
from clashhero.utils import ranked
from clashhero.utils.checks import MissingManagerRole
from clashhero.utils.resolve import ResolveError

CLAN, ALICE, BOB = "#2PPPP", "#8QQQQ", "#9LLLL"
SAM = NS(id=20, mention="<@20>")


class Channel:
    """A Discord channel that keeps what is sent to it and which of its messages are edited."""

    def __init__(self, channel_id):
        self.id, self.name, self.mention = channel_id, "legends", f"<#{channel_id}>"
        self.posts, self.edited = [], []

    async def send(self, **kwargs):
        self.posts.append(kwargs)
        return NS(id=len(self.posts))

    def get_partial_message(self, message_id):
        async def edit(**kwargs):
            self.edited.append(message_id)

        return NS(edit=edit)

    def permissions_for(self, who):
        return discord.Permissions.all()


def bot(db, *channels, **extra):
    known = {c.id: c for c in channels}
    return NS(**{"db": db, "get_channel": known.get, "get_guild": lambda gid: None, "guilds": [], **extra})


def used_by(client, user_id, *, manager=False):
    """An interaction of somebody in server 1: with Manage Server, or without any manager role."""
    member = create_autospec(discord.Member, instance=True)
    member.id, member.roles = user_id, []
    member.guild_permissions = discord.Permissions(manage_guild=manager)
    i = create_autospec(discord.Interaction, instance=True)
    i.user, i.guild_id, i.client, i.channel = member, 1, client, Channel(1)
    i.guild = NS(id=1, me=member, chunked=True, get_member=lambda uid: NS(id=uid))
    i.response = create_autospec(discord.InteractionResponse, instance=True)
    i.response.is_done.return_value = False
    i.followup = NS(send=AsyncMock())
    return i


# ------------------------------------------------------------------ the bot starts


def real_bot():
    return ClashHeroBot(Config("-", "-", "-", "-", Path(":memory:"), None, 60, 60, 120, 600, "WARNING"))


async def test_reading_the_game_starts_once_signed_in():
    b = real_bot()
    b.collector.start = AsyncMock()
    await b.on_ready()
    b.collector.start.assert_not_awaited()
    b.clash_ready = True
    await b.on_ready()
    b.collector.start.assert_awaited_once()


async def test_a_new_league_is_learned_from_the_api(restore_tiers):  # noqa: F811
    items = [{"id": n, "name": name} for n, name in enumerate([*ranked.LEAGUE_TIERS, "Mythic League 40"])]
    b = real_bot()
    b.coc.http = NS(base_url="https://api", request=AsyncMock(return_value={"items": items}))
    assert ranked.tier_number("Mythic League 40") is None
    await b._refresh_league_tiers()
    assert ranked.tier_number("Mythic League 40") > ranked.tier_number("Legend League I")


# ------------------------------------------------------------------ clan logs


async def test_a_clan_log_reaches_every_server_with_its_role_and_colour(db):
    one, two = Channel(100), Channel(200)
    await db.set_clan_log(1, CLAN, "donations", 100, 7, 0xFF0000)
    await db.set_clan_log(2, CLAN, "donations", 200)
    await send_clan_log(bot(db, one, two), CLAN, "donations", discord.Embed(title="x", color=1))
    assert [(p["content"], p["embed"].color.value) for p in one.posts] == [("<@&7>", 0xFF0000)]
    assert [(p["content"], p["embed"].color.value) for p in two.posts] == [(None, 1)]


async def test_logs_clan_saves_the_channel_and_role_and_turns_off(db):
    await db.add_guild_clan(1, CLAN)
    client = bot(db)
    cog, i = Logs(client), used_by(client, 10, manager=True)
    kind = app_commands.Choice(name="Donations", value="donations")
    await cog.logs_clan.callback(cog, i, CLAN, kind, Channel(100), NS(id=7, mention="<@&7>"))
    [row] = await db.clan_log_targets(CLAN, "donations")
    assert (row["guild_id"], row["channel_id"], row["ping_role_id"]) == (1, 100, 7)
    await cog.logs_clan.callback(cog, i, CLAN, kind, disable=True)
    assert await db.clan_log_targets(CLAN, "donations") == []


async def test_raid_attacks_are_counted_from_one_read_to_the_next(db):
    end = datetime.now(UTC) + timedelta(days=1)
    reads = [raid_weekend(end, 2), raid_weekend(end, 4)]
    for [weekend], loot in zip(reads, (9000, 15000), strict=True):
        [alice] = weekend.members
        alice.bonus_attack_limit, alice.capital_resources_looted = 1, loot
    # Not the two before the first read. Six in all: the bonus attack counts too.
    assert await raid_events(db, *reads) == [ev.RaidAttacksMade("#C", "#A", "Alice", 2, 6000, 4, 6, end)]
    stored = await db.fetchone("SELECT attacks, attack_limit, loot FROM raid_members")
    assert tuple(stored) == (4, 6, 15000)


# ------------------------------------------------------------------ reminders


async def raid_that_ends_soon(db):
    """Alice (user 10) and Bob (user 20) have attacks left in it, and a reminder is due."""
    now = datetime.now(UTC)
    start, end = (now - timedelta(days=3)).isoformat(), (now + timedelta(hours=1)).isoformat()
    await db.add_guild_clan(1, CLAN)
    await db.execute(
        "INSERT INTO raid_seasons (clan_tag, start_time, end_time, state) VALUES (?, ?, ?, 'ongoing')",
        (CLAN, start, end),
    )
    for tag, name, user_id in ((ALICE, "Alice", 10), (BOB, "Bob", 20)):
        await db.link_player(tag, user_id)
        await db.execute(
            "INSERT INTO raid_members (clan_tag, start_time, player_tag, name, attacks, attack_limit, loot) "
            "VALUES (?, ?, ?, ?, 2, 6, 9000)",
            (CLAN, start, tag, name),
        )
    await reminder_repo.create_reminder(db, 1, "raid", [CLAN], 7200, "Raid now!", 100, False, 1)


async def test_a_reminder_goes_out_once(db):
    channel = Channel(100)
    await raid_that_ends_soon(db)
    cog = Reminders(bot(db, channel))
    for _ in range(2):  # two minutes
        await cog.reminder_loop()
    [post] = channel.posts
    assert post["content"].startswith("Raid now!")
    assert "**4 attacks left (2)**\n<@10> Alice\n<@20> Bob" in post["content"]


@pytest.mark.parametrize(("mode", "pinged"), [("optin", "<@10>"), ("optout", "<@20>")])
async def test_a_reminder_role_lets_people_in_or_keeps_them_out(db, mode, pinged):
    """Alice has the role, Bob doesn't."""
    channel = Channel(100)
    await raid_that_ends_soon(db)
    await reminder_repo.set_config(db, 1, "raid", 5, mode)
    members = {10: NS(roles=[NS(id=5)]), 20: NS(roles=[])}
    cog = Reminders(bot(db, channel, get_guild=lambda gid: NS(get_member=members.get)))
    await cog.reminder_loop()
    [post] = channel.posts
    assert re.findall(r"<@\d+>", post["content"]) == [pinged]


# ------------------------------------------------------------------ battle alerts


@pytest.fixture
async def track(db):
    """``run`` /track add, edit or remove for Alice's battles as somebody in the server."""
    alice = NS(tag=ALICE, name="Alice", league=NS(name="Legend League I"))
    client = bot(db, Channel(100), coc=NS(get_player=AsyncMock(return_value=alice)))
    cog = Legends(client)

    async def run(command, user_id=10, *, manager=False, **options):
        await getattr(cog, f"track_{command}").callback(
            cog, used_by(client, user_id, manager=manager), ALICE, **options
        )
        return [
            (s["user_id"], s["channel_id"], s["ping_role_id"])
            for s in await legend_repo.subscriptions_for_player(db, ALICE)
        ]

    return run


async def test_an_alert_is_saved_with_its_channel_and_removed_again(track):
    assert await track("add", channel=Channel(100)) == [(10, 100, None)]
    assert await track("remove") == []


async def test_only_a_manager_makes_an_alert_ping_a_role(track):
    pinging = {"channel": Channel(100), "ping_role": NS(id=7)}
    with pytest.raises(ResolveError, match="Only managers can set a ping role"):
        await track("add", **pinging)
    assert await track("add", manager=True, **pinging) == [(10, 100, 7)]


async def test_only_a_manager_gives_an_alert_a_ping_role_later(track):
    await track("add", channel=Channel(100))
    with pytest.raises(ResolveError, match="Only managers can set a ping role"):
        await track("edit", ping_role=NS(id=7))
    assert await track("edit", manager=True, ping_role=NS(id=7)) == [(10, 100, 7)]


async def test_only_a_manager_removes_someone_elses_alert(track):
    await track("add", channel=Channel(100))
    with pytest.raises(ResolveError, match="You have no alerts"):
        await track("remove", 20)
    assert await track("remove", 20, manager=True) == []


@pytest.mark.parametrize("manager", [False, True])
async def test_only_a_manager_sees_someone_elses_alerts(track, db, manager):
    channel = Channel(100)
    await track("add", channel=channel)
    cog = Legends(bot(db, channel))
    sam = used_by(cog.bot, 20, manager=manager)
    await cog.track_list.callback(cog, sam)
    [embed] = sam.response.send_message.call_args.kwargs["embeds"]
    assert (ALICE in embed.description) == manager
    offered = await cog._sub_autocomplete(sam, "")  # by /track edit and /track remove
    assert [choice.name for choice in offered] == [f"{ALICE}: #legends, set up by somebody else"] * manager


# ------------------------------------------------------------------ privacy


async def test_delete_my_data_deletes_it(db):
    await db.link_player(ALICE, 10)
    view = ConfirmDelete(Privacy(bot(db)), 10)
    await view.confirm.callback(used_by(view.cog.bot, 10))
    assert await db.get_links(10) == []


async def test_leaving_a_server_deletes_its_settings(db):
    await db.add_guild_clan(1, CLAN)
    await db.add_guild_clan(2, CLAN)
    await Privacy(bot(db)).on_guild_remove(NS(id=1))
    assert await db.guilds_for_clan(CLAN) == [2]


async def test_the_daily_clean_up_deletes_old_data(db):
    await db.execute(
        "INSERT INTO activity (player_tag, hour, count) VALUES (?, '2020-01-01T00', 1)", (ALICE,)
    )
    await Privacy(bot(db)).retention_loop()
    assert await db.fetchval("SELECT COUNT(*) FROM activity") == 0


# ------------------------------------------------------------------ who may do what


@pytest.mark.parametrize(
    ("role", "verified", "added"), [("leader", False, []), ("member", True, []), ("coLeader", True, [CLAN])]
)
async def test_without_a_manager_role_only_a_verified_leader_adds_a_clan(db, role, verified, added):
    clan = NS(tag=CLAN, name="Meadow", get_member=lambda tag: NS(role=NS(value=role)))
    client = bot(
        db,
        coc=NS(get_clan=AsyncMock(return_value=clan)),
        collector=NS(refresh_clan_now=AsyncMock()),
    )
    await db.link_player(ALICE, 10, verified=verified)
    cog = Setup(client)
    try:
        await cog.setup_clan.callback(cog, used_by(client, 10), CLAN)
    except app_commands.CheckFailure as refusal:
        assert "verified Leader" in str(refusal)
    assert await db.get_guild_clans(1) == added


async def test_nobody_unlinks_someone_elses_account(db):
    await db.link_player(ALICE, 10)
    client = bot(db)
    cog = Accounts(client)
    with pytest.raises(MissingManagerRole):
        await cog.link_delete.callback(cog, used_by(client, 20), ALICE)
    assert await db.get_linked_tags(10) == [ALICE]


@pytest.mark.parametrize(
    ("kind", "command", "options", "role"),
    [
        (Accounts, "link_create", {"player_tag": ALICE, "user": SAM}, "Links"),
        (Autoroles, "refresh", {"user": SAM}, "Links"),
        (Autoroles, "refresh", {"everyone": True}, "Bot"),
        (Rosters, "suggest", {"roster": "CWL", "apply": True}, "Roster"),
        (Todo, "inactive", {"clan": CLAN, "ping": True}, "Bot"),
    ],
)
async def test_a_command_for_everyone_keeps_its_part_for_managers(db, kind, command, options, role):
    await roster_repo.create_roster(db, 1, CLAN, "CWL")
    cog = kind(bot(db))
    with pytest.raises(app_commands.CheckFailure, match=f"need Manage Server or the {role} Manager role"):
        await getattr(cog, command).callback(cog, used_by(cog.bot, 10), **options)


async def test_only_a_manager_clears_someone_elses_claim(db):
    await db.add_guild_clan(1, CLAN)
    war = await add_war(db, CLAN, state="inWar")
    await war_repo.set_caller(db, 1, war, 3, player_tag=None, user_id=SAM.id, note=None, assigned_by=SAM.id)
    cog = War(bot(db))
    with pytest.raises(ResolveError, match="Only the person who claimed that base"):
        await cog.caller_clear.callback(cog, used_by(cog.bot, 10), 3, CLAN)
    with pytest.raises(MissingManagerRole):  # all claims
        await cog.caller_clear.callback(cog, used_by(cog.bot, 10), None, CLAN)
    assert len(await war_repo.get_callers(db, 1, war)) == 1
    await cog.caller_clear.callback(cog, used_by(cog.bot, 10, manager=True), 3, CLAN)
    assert await war_repo.get_callers(db, 1, war) == []


# ------------------------------------------------------------------ roles, live messages, rosters


async def test_auto_update_off_leaves_roles_alone(db):
    cog, alex = await clan_world(db, auto_update=False)
    await store_player(db, "#C", "member")
    await cog.sync_loop()
    assert role_ids(alex) == []
    await autorole_repo.update_settings(db, 1, auto_update=1)
    await cog.sync_loop()
    assert role_ids(alex) == [MEMBER]


async def test_the_live_war_message_follows_the_war(db):
    channel = Channel(100)
    await db.upsert_live_message(1, "war_embed", CLAN, 100, 55)
    await Live(bot(db, channel)).on_clash_war_update(ev.WarUpdated(CLAN, {"war_type": "random"}))
    assert channel.edited == [55]


async def test_the_live_legend_leaderboard_is_brought_up_to_date(db):
    channel = Channel(100)
    await db.upsert_live_message(1, BOARD_KIND, "", 100, 66)
    await Legends(bot(db, channel)).board_loop()
    assert channel.edited == [66]


async def test_signups_close_in_time_when_the_pings_before_that_fail(db):
    past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    roster = await roster_repo.create_roster(db, 1, CLAN, "CWL", end_time=past)
    cog = Rosters(bot(db))
    cog.run_autopings = AsyncMock(side_effect=RuntimeError("no luck"), __name__="run_autopings")
    await cog.roster_loop()
    assert (await roster_repo.get_roster(db, roster))["closed"] == 1
