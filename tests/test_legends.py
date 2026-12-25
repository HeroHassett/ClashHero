import re
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace as NS

import discord
import pytest
from test_legend_phone_tables import week_rows, week_totals

from clashhero.cogs import _legend_embeds as E
from clashhero.cogs import legends as cog
from clashhero.repos import legends as repo
from clashhero.services.emojis import EMOJIS
from clashhero.utils.fmt import clan_link, player_link
from clashhero.utils.resolve import ResolveError

DAY = "2026-11-07"
SEASON = "2026-11-30"


def ev(tag, kind, trophies, day=DAY):
    return {"player_tag": tag, "kind": kind, "trophies": trophies, "legend_day": day}


async def insert_event(db, tag, kind, trophies, after, day=DAY, at="2026-11-07T10:00:00+00:00"):
    await db.execute(
        "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, "
        "trophies_after, occurred_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (tag, day, SEASON, kind, trophies, after, at),
    )


async def insert_player(db, tag, name, trophies, clan="#C", league="Legend League", th=16):
    await db.execute(
        "INSERT INTO players (player_tag, name, town_hall, trophies, league, clan_tag, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, 'x')",
        (tag, name, th, trophies, league, clan),
    )


def test_aggregate_day():
    stats = repo.aggregate_day(
        [ev("#A", "attack", 40), ev("#A", "defense", -20), ev("#A", "attack", 32), ev("#B", "defense", -5)]
    )
    a = stats["#A"]
    assert (a.attacks, a.defenses, a.offense, a.defense, a.net) == ([40, 32], [-20], 72, -20, 52)
    assert a.attacks_left == 6 and a.defenses_left == 7
    assert stats["#B"].net == -5


def test_build_season_and_metrics():
    days = [
        {"player_tag": "#A", "legend_day": "2026-11-06", "start_trophies": 5000, "end_trophies": 5040},
        {"player_tag": "#A", "legend_day": DAY, "start_trophies": 5040, "end_trophies": 5050},
    ]
    events = [ev("#A", "attack", 40, "2026-11-06"), ev("#A", "attack", 30), ev("#A", "defense", -20)]
    s = repo.build_season(days, events)
    assert [d.day for d in s.days] == ["2026-11-06", DAY]
    assert s.days[1].stats.net == 10
    assert s.triple_rate == 0.5
    assert s.avg_offense == 35
    assert s.avg_defense_per_day == -20
    rows = E.season_rows(s)
    assert rows[0] == ["Nov 6", "5000", "5040", "+40", "-0", "1/0"]


def test_sort_board():
    d = repo.DayStats
    entries = [
        repo.BoardEntry("#A", "amy", 16, 5100, d("#A", [40])),
        repo.BoardEntry("#B", "bob", 16, 5200, d("#B")),
        repo.BoardEntry("#C", "cat", 16, 5100, d("#C", [10])),
    ]
    assert [e.player_tag for e in repo.sort_board(entries)] == ["#B", "#A", "#C"]


def test_alert_embed():
    stats = repo.DayStats("#A", [40, 25], [-10])
    e = E.alert_embed(
        name="Amy",
        tag="#A",
        kind="attack",
        trophies=25,
        trophies_after=5055,
        stats=stats,
        occurred_at=datetime(2026, 11, 7, tzinfo=UTC),
    )
    assert e.title == "Amy (#A)" and "**Attack**" in e.description
    assert "+25" in e.description and "5,055" in e.description and e.color == E.GAIN_COLOR
    fields = {f.name: f.value for f in e.fields}
    assert fields["Attacks"] == "**2/8** · ▲ **+65**"
    assert fields["Defenses"] == "**1/8** · ▼ **-10**"
    assert fields["Net today"] == "▲ **+55**"
    d = E.alert_embed(name="Amy", tag="#A", kind="defense", trophies=-10, trophies_after=5045, stats=stats)
    assert "**Defense**" in d.description and d.color == E.LOSS_COLOR


def defense_alert(trophies, battle_type):
    stats = repo.DayStats("#A", defenses=[trophies], weekly=battle_type == "ranked")
    kw = dict(kind="defense", trophies=trophies, trophies_after=640, stats=stats, battle_type=battle_type)
    return E.alert_embed(name="Amy", tag="#A", **kw)


def test_a_defense_that_gains_trophies_has_the_color_of_its_arrow():
    """Below Legend League I: a red stripe stood beside a green arrow."""
    e = defense_alert(40, "ranked")
    assert "▲ **+40**" in e.description and e.color == E.GAIN_COLOR


@pytest.mark.parametrize(("battle_type", "change"), [("legend", "-0"), ("ranked", "+0")])
def test_a_defense_without_any_trophies_is_no_gain(battle_type, change):
    e = defense_alert(0, battle_type)
    assert f"**Defense** · **{change}** →" in e.description and e.color == E.LOSS_COLOR  # and no arrow


@pytest.mark.parametrize(
    ("kind", "battle_type", "stars", "trophies", "won"),
    [
        ("attack", "legend", 0, 0, False),  # it was green, and the held defense red
        ("attack", "ranked", 0, 4, False),
        ("attack", "legend", 1, 8, True),
        ("defense", "legend", 0, 0, True),
        ("defense", "ranked", 0, 40, True),
        ("defense", "legend", 1, -8, False),
        ("defense", "ranked", 2, 12, True),
        ("defense", "ranked", 3, 0, False),
    ],
)
def test_a_held_defense_is_green_and_an_attack_without_stars_red(kind, battle_type, stars, trophies, won):
    """As people see a battle: a defense is won when the attacker gets no star."""
    e = E.alert_embed(
        name="Amy",
        tag="#A",
        kind=kind,
        trophies=trophies,
        trophies_after=5000,
        stats=repo.DayStats("#A", weekly=battle_type == "ranked"),
        battle_type=battle_type,
        opponent_tag="#B",
        opponent_name="Bob",
        stars=stars,
        destruction=40,
    )
    assert e.color == (E.GAIN_COLOR if won else E.LOSS_COLOR)


def test_top_players_embed_highlight():
    players = [NS(tag="#A", rank=1, name="Amy", trophies=6000, clan=None)]
    e = E.top_players_embed(title="t", players=players, page=0, pages=1, highlight={"#A"})
    assert "★1" in e.description


async def test_subscriptions(db):
    sid = await repo.add_subscription(db, guild_id=1, user_id=10, player_tag="#A", created_by=10)
    again = await repo.add_subscription(
        db, guild_id=1, user_id=10, player_tag="#A", attacks=False, created_by=10
    )
    assert sid == again
    assert (await repo.get_subscription(db, sid))["attacks"] == 0
    await repo.add_subscription(
        db, guild_id=1, user_id=11, player_tag="#A", channel_id=5, ping_role_id=7, created_by=11
    )
    assert len(await repo.subscriptions_for_player(db, "#A")) == 2
    assert len(await repo.list_subscriptions(db, user_id=10)) == 1
    assert [r["user_id"] for r in await repo.list_subscriptions(db, guild_id=1)] == [11]  # 10's are private
    await repo.update_subscription(db, sid, attacks=1, bogus=3)
    assert (await repo.get_subscription(db, sid))["attacks"] == 1
    await repo.delete_subscription(db, sid)
    assert len(await repo.subscriptions_for_player(db, "#A")) == 1
    assert await repo.all_tracked_tags(db) == {"#A"}


ALICE, MANAGER = 10, 20
AMY, BOB, CAT = "#PY2", "#PY8", "#PY9"


@pytest.fixture
async def track(db, monkeypatch):
    """/track in server 1, where Alice gets alerts for Amy in her DMs and in #general (7), and for
    Bob only in her DMs. The manager's own DMs get alerts for Cat."""

    async def managers(interaction, scope="bot"):
        return interaction.user.id == MANAGER

    monkeypatch.setattr(cog, "has_permission", managers)
    monkeypatch.setattr(cog, "check_can_post", lambda interaction, channel, **needs: None)
    for tag, name in ((AMY, "Amy"), (BOB, "Bob"), (CAT, "Cat")):
        await insert_player(db, tag, name, 5000)
    for who, tag, channel in ((ALICE, AMY, 0), (ALICE, AMY, 7), (ALICE, BOB, 0), (MANAGER, CAT, 0)):
        await repo.add_subscription(
            db, guild_id=1, user_id=who, player_tag=tag, channel_id=channel, created_by=who
        )

    async def get_player(tag):
        return NS(tag=tag, name="Someone", league=None, league_tier=None)

    known = {"get_channel": lambda cid: NS(name="general")}
    known["get_guild"] = lambda gid: NS(get_member=lambda uid: NS(display_name="Alice"))
    legends = cog.Legends(NS(db=db, coc=NS(get_player=get_player), **known))

    async def run(command, who, *args, server=1, pages=False, **options):
        """What the command answers; ``server`` None: in a direct message with the bot. ``pages``: each of
        its boxes on its own."""
        sent = []

        async def send(**kw):
            sent.extend(kw.get("embeds") or [kw["embed"]])

        async def defer(**kw):
            pass

        reply = NS(send_message=send, send=send, defer=defer, is_done=lambda: False)
        where = {"guild_id": server, "response": reply, "followup": reply}
        interaction = NS(client=legends.bot, user=NS(id=who), **where)
        await getattr(cog.Legends, f"track_{command}").callback(legends, interaction, *args, **options)
        texts = [e.description for e in sent]
        return texts if pages else "\n".join(texts)

    async def offered(who):
        """The alerts Discord suggests for /track remove and edit."""
        interaction = NS(client=legends.bot, guild_id=1, user=NS(id=who))
        return [choice.name for choice in await legends._sub_autocomplete(interaction, "")]

    return NS(run=run, offered=offered)


async def alerts_left(db, tag):
    subs = await repo.subscriptions_for_player(db, tag)
    return sorted((s["user_id"], s["channel_id"], s["attacks"]) for s in subs)


async def test_managers_dont_see_alerts_to_other_peoples_dms(track):
    seen = await track.run("list", MANAGER)
    assert "Amy" in seen and "<#7>" in seen  # the server's channel
    assert "Cat" in seen and seen.count("DM") == 1  # the manager's own
    assert "Bob" not in seen
    assert await track.offered(MANAGER) == [
        "Cat (#PY9): your DMs",
        "Amy (#PY2): #general, set up by Alice",
    ]


async def test_the_list_has_an_empty_line_after_each_alert(track):
    """As in /reminders list and /autoboard list."""
    amy, bob = f"[Amy]({player_link(AMY)}) `{AMY}`", f"[Bob]({player_link(BOB)}) `{BOB}`"
    both = "⚔️ on · 🛡️ on"
    assert (await track.run("list", ALICE)).rstrip() == (
        f"{amy} → DM\n{both}\n\n{amy} → <#7>\n{both}\n\n{bob} → DM\n{both}"
    )


async def test_a_list_of_100_alerts_cuts_none_of_them(track, db):
    for channel in range(10**18, 10**18 + 97):
        await track.run("add", ALICE, AMY, channel=NS(id=channel), reminder=True)
    pages = await track.run("list", ALICE, pages=True)
    assert sum(page.count("⚔️ on · 🛡️ on") for page in pages) == 100
    assert all(page.startswith("[") and page.endswith("\n") and len(page) <= 4096 for page in pages)


async def test_managers_cant_remove_or_change_alerts_to_other_peoples_dms(track, db):
    for command, change in (("remove", {}), ("edit", {"attacks": False})):
        with pytest.raises(ResolveError, match=f"You have no alerts for `{BOB}`"):
            await track.run(command, MANAGER, BOB, **change)
    assert await alerts_left(db, BOB) == [(ALICE, 0, 1)]
    await track.run("edit", MANAGER, AMY, attacks=False)
    assert await alerts_left(db, AMY) == [(ALICE, 0, 1), (ALICE, 7, 0)]  # only the one in the channel
    assert (await track.run("remove", MANAGER, AMY)).startswith("✅ Alert removed:\n[Amy]")
    assert await alerts_left(db, AMY) == [(ALICE, 0, 1)]


async def test_people_still_see_and_change_the_alerts_to_their_own_dms(track, db):
    seen = await track.run("list", ALICE)
    assert seen.count("Amy") == 2 and "Bob" in seen and "Cat" not in seen
    assert await track.offered(ALICE) == [
        "Amy (#PY2): your DMs",
        "Amy (#PY2): #general",
        "Amy (#PY2): all 2 alerts",
        "Bob (#PY8): your DMs",
    ]
    await track.run("edit", ALICE, BOB, attacks=False)
    assert await alerts_left(db, BOB) == [(ALICE, 0, 0)]
    await track.run("remove", ALICE, BOB)
    assert await alerts_left(db, BOB) == []


async def test_alerts_to_dms_take_no_place_from_the_servers(track, db, monkeypatch):
    """Nobody but their owner can remove them, so they mustn't fill up the server's list."""
    monkeypatch.setattr(cog, "SUBS_PER_GUILD", 2)
    await track.run("add", MANAGER, BOB, channel=NS(id=8))
    full = "This server's channels already have 2 alerts. You can still get alerts by DM."
    with pytest.raises(ResolveError, match=full):
        await track.run("add", ALICE, CAT, channel=NS(id=8))
    await track.run("add", ALICE, CAT)
    assert await alerts_left(db, CAT) == [(ALICE, 0, 1), (MANAGER, 0, 1)]


async def test_everybody_gets_alerts_to_their_dms_for_a_limited_number_of_players(track, db, monkeypatch):
    """The bot reads every player who has an alert in every cycle, so nobody can add any number of
    them, in a server or in a direct message with the bot. Alice has two."""
    monkeypatch.setattr(cog, "SUBS_PER_USER", 2)
    for server in (1, None):
        with pytest.raises(ResolveError, match="You already have 2 alerts to your DMs. Remove one first."):
            await track.run("add", ALICE, CAT, server=server)
    assert await alerts_left(db, CAT) == [(MANAGER, 0, 1)]
    await track.run("add", ALICE, CAT, channel=NS(id=7))  # one of the server's
    assert await alerts_left(db, CAT) == [(ALICE, 7, 1), (MANAGER, 0, 1)]
    await track.run("add", MANAGER, BOB)  # others have places of their own
    assert await alerts_left(db, BOB) == [(ALICE, 0, 1), (MANAGER, 0, 1)]


async def test_an_alert_can_be_added_again_to_change_it_when_there_are_enough(track, db, monkeypatch):
    monkeypatch.setattr(cog, "SUBS_PER_USER", 2)
    monkeypatch.setattr(cog, "SUBS_PER_GUILD", 1)
    await track.run("add", ALICE, BOB, attacks=False)
    assert await alerts_left(db, BOB) == [(ALICE, 0, 0)]
    await track.run("add", ALICE, AMY, channel=NS(id=7), attacks=False)
    assert await alerts_left(db, AMY) == [(ALICE, 0, 1), (ALICE, 7, 0)]


async def test_two_alerts_moved_to_the_same_channel_stay_where_they_are(track, db):
    """Also what else the command would have changed. The one to Alice's DMs was moved into the channel."""
    refusal = f"Two alerts for [Amy]({player_link(AMY)}) would post in <#8>, so nothing was changed."
    with pytest.raises(ResolveError, match=re.escape(refusal)):
        await track.run("edit", ALICE, AMY, channel=NS(id=8, mention="<#8>"), attacks=False)
    assert await alerts_left(db, AMY) == [(ALICE, 0, 1), (ALICE, 7, 1)]


async def test_an_alert_moved_from_dms_to_a_channel_needs_a_place_there(track, db, monkeypatch):
    monkeypatch.setattr(cog, "SUBS_PER_GUILD", 1)
    with pytest.raises(ResolveError, match="This server's channels already have 1 alerts"):
        await track.run("edit", ALICE, BOB, channel=NS(id=8))
    assert await alerts_left(db, BOB) == [(ALICE, 0, 1)]
    await track.run("edit", MANAGER, AMY, channel=NS(id=8))  # from #general: the server has it already
    assert await alerts_left(db, AMY) == [(ALICE, 0, 1), (ALICE, 8, 1)]


async def test_board_limit_and_tags(db, monkeypatch):
    monkeypatch.setattr(repo, "BOARD_LIMIT", 2)
    assert await repo.board_add(db, 1, ["#A", "#B", "#C"]) == 2
    assert await repo.board_tags(db, 1) == ["#A", "#B"]
    assert await repo.board_remove(db, 1, "#A")
    assert not await repo.board_remove(db, 1, "#A")
    assert await repo.all_tracked_tags(db) == {"#B"}


async def test_a_finished_days_board_has_the_trophies_the_day_ended_with(db):
    await insert_player(db, "#A", "Amy", 4960)
    await insert_player(db, "#B", "Bob", 5000)
    await db.execute(
        "INSERT INTO legend_days (player_tag, legend_day, season_id, start_trophies, end_trophies) "
        "VALUES ('#A', ?, ?, 5600, 5611)",
        (DAY, SEASON),
    )
    entries = await repo.board_entries(db, ["#A", "#B"], DAY)
    # nothing is stored of Bob's day: his trophies now
    assert [(e.name, e.trophies) for e in entries] == [("Amy", 5611), ("Bob", 5000)]


async def test_todays_board_has_the_trophies_now(db, monkeypatch):
    today = "2026-12-24"  # a Thursday
    monkeypatch.setattr("clashhero.utils.seasons.utcnow", lambda: datetime(2026, 12, 24, 12, tzinfo=UTC))
    await insert_player(db, "#A", "Amy", 4960)
    await db.execute(
        "INSERT INTO legend_days (player_tag, legend_day, season_id, start_trophies, end_trophies) "
        "VALUES ('#A', ?, 'x', 5000, 4930)",
        (today,),
    )
    assert [e.trophies for e in await repo.board_entries(db, ["#A"], today)] == [4960]


@pytest.mark.parametrize(
    ("monday", "bob"),
    [("2026-12-28", 5000), ("2026-12-21", 5120)],  # a season's first day | any other Monday
)
async def test_mondays_board_does_not_have_the_counts_from_before_the_reset(db, monkeypatch, monday, bob):
    """The game shows them for minutes, and they're all there is until ClashHero reads a player again: the
    board had last season's order above "today 0"."""
    now = datetime.fromisoformat(f"{monday}T05:01:00+00:00")
    monkeypatch.setattr("clashhero.utils.seasons.utcnow", lambda: now)
    await insert_player(db, "#A", "Amy", 5410)  # read since, with a battle
    await db.execute("INSERT INTO legend_days VALUES ('#A', ?, 'x', 5000, 5040)", (monday,))
    await insert_player(db, "#B", "Bob", 5120)
    await insert_player(db, "#C", "Cid", 4856)
    await insert_player(db, "#D", "Dan", 1114, league="Legend League II")  # counts from 0 each week
    await insert_player(db, "#E", "Eve", 300, league="Crystal League 12")  # ClashHero stores no days there
    entries = await repo.board_entries(db, ["#A", "#B", "#C", "#D", "#E"], monday)
    now_at = {e.name: e.trophies for e in entries}
    assert now_at == {"Amy": 5040, "Bob": bob, "Cid": 5000, "Dan": 0, "Eve": 300}


PERSON, BOT = discord.Member.__new__(discord.Member), NS(id=99)
PERSON._user = NS(id=7)


@pytest.mark.parametrize(
    ("closed_to", "refusal"), [(PERSON, "You can't send messages in #new"), (BOT, "I can't post in #new")]
)
async def test_the_board_only_moves_to_a_channel_it_can_be_in(db, closed_to, refusal):
    """The board that works is only taken down once the new one can go up."""
    await db.upsert_live_message(1, cog.BOARD_KIND, "", 50, 500)
    old = []

    async def delete():
        old.append("deleted")

    bot = NS(db=db, get_channel=lambda cid: NS(get_partial_message=lambda mid: NS(delete=delete)))
    writer = discord.Permissions(view_channel=True, send_messages=True, embed_links=True)
    new = NS(
        id=60,
        mention="#new",
        permissions_for=lambda who: discord.Permissions.none() if who is closed_to else writer,
    )
    interaction = NS(guild_id=1, user=PERSON, guild=NS(me=BOT))
    legends = cog.Legends(bot)
    with pytest.raises(discord.app_commands.AppCommandError, match=refusal):
        await legends.board_setchannel.callback(legends, interaction, new)
    [board] = await db.live_messages(cog.BOARD_KIND)
    assert (board["channel_id"], board["message_id"], old) == (50, 500, [])


async def test_board_entries_and_clan_day(db):
    await insert_player(db, "#A", "Amy", 5030)
    await insert_player(db, "#B", "Bob", 5100)
    await insert_player(db, "#Z", "Zed", 3000, league="Crystal League I")
    await insert_event(db, "#A", "attack", 40, 5040)
    await insert_event(db, "#A", "defense", -10, 5030, at="2026-11-07T11:00:00+00:00")
    for tag, start, end in (("#A", 5000, 5030), ("#B", 5100, 5100)):
        await db.execute(
            "INSERT INTO legend_days (player_tag, legend_day, season_id, start_trophies, end_trophies) "
            "VALUES (?, ?, ?, ?, ?)",
            (tag, DAY, SEASON, start, end),
        )
    assert sorted(await repo.legend_members(db, ["#C"])) == ["#A", "#B"]
    entries = await repo.board_entries(db, ["#A", "#B"], DAY)
    assert [e.player_tag for e in entries] == ["#B", "#A"]
    assert entries[1].stats.net == 30
    rows = await repo.clan_day_rows(db, "#C", DAY)
    assert [(r["player_tag"], r["offense"], r["defense"]) for r in rows] == [("#B", 0, 0), ("#A", 40, -10)]
    e = E.clan_day_embed(clan_name="Clan", clan_tag="#C", day=DAY, rows=rows, badge_url="https://b/x.png")
    assert "Amy" in e.description and e.title == "Legend day summary · Nov 7"
    assert (e.author.name, e.author.url, e.author.icon_url) == ("Clan", clan_link("#C"), "https://b/x.png")
    fields = {f.name: f.value for f in e.fields}
    assert fields == {"Clan offense": "▲ **+40**", "Clan defense": "▼ **-10**", "Net": "▲ **+30**"}
    assert e.footer.text is None  # the clan is the author
    empty = E.clan_day_embed(clan_name="Clan", clan_tag="#C", day=DAY, rows=[])
    assert empty.description == "No legend activity recorded." and empty.author.icon_url is None
    summary = await repo.season_summary(db, "#A", SEASON)
    assert summary.days[0].start == 5000
    hist = await repo.player_seasons(db, "#A")
    assert (hist[0]["final_trophies"], hist[0]["attacks"]) == (5030, 1)
    assert await repo.seasons_for_player(db, "#A") == [SEASON]


async def test_top_today_and_daily_posted(db):
    await insert_player(db, "#A", "Amy", 5030)
    await insert_player(db, "#B", "Bob", 5100)
    await insert_event(db, "#A", "attack", 40, 5040)
    await insert_event(db, "#B", "attack", 20, 5120)
    await insert_event(db, "#B", "attack", 30, 5150)
    await insert_event(db, "#A", "defense", -30, 5010)
    await insert_event(db, "#B", "defense", -5, 5145)
    off = await repo.top_today(db, DAY, "offense")
    assert [r["player_tag"] for r in off] == ["#B", "#A"]
    assert [r["player_tag"] for r in await repo.top_today(db, DAY, "offense", min_battles=2)] == ["#B"]
    dfn = await repo.top_today(db, DAY, "defense")
    assert [r["player_tag"] for r in dfn] == ["#B", "#A"]
    assert not await repo.daily_posted(db, "#C", DAY)
    await repo.mark_daily_posted(db, "#C", DAY)
    await repo.mark_daily_posted(db, "#C", DAY)
    assert await repo.daily_posted(db, "#C", DAY)
    await db.set_clan_log(1, "#C", "legend_daily", 9)
    assert await repo.clans_with_daily_log(db) == ["#C"]


def alert(**more):
    """An alert to Alice's DMs as she reads it: the text of the list and of every answer."""
    sub = {"name": "Amy", "player_tag": "#P", "channel_id": 0, "guild_id": 1, "user_id": ALICE}
    sub |= {"attacks": 1, "defenses": 0, "ping_role_id": None, **more}
    return cog.alert_block(NS(user=NS(id=ALICE), guild_id=1), sub)


def test_an_alert_has_its_player_and_place_first_and_its_switches_below():
    """One long line broke anywhere on a phone, often between an icon and its "on"."""
    amy = f"[Amy]({player_link('#P')}) `#P`"
    assert alert() == f"{amy} → DM\n⚔️ on · 🛡️ off"
    assert alert(channel_id=5, day_end_reminder=1, ping_role_id=7) == (
        f"{amy} → <#5>\n⚔️ on · 🛡️ off · ⏱️ 1h reminder\nPings <@&7>"
    )


@pytest.mark.parametrize("name", [None, "", "\u200b", "ㅤ"])
def test_a_player_whose_name_shows_nothing_is_listed_with_the_tag_alone(name):
    assert alert(name=name).startswith("`#P` → DM\n")


def test_an_alert_has_the_games_icons(monkeypatch):
    monkeypatch.setattr(EMOJIS, "_by_name", {"ui_sword": "<:ui_sword:1>", "ui_shield": "<:ui_shield:2>"})
    assert alert(attacks=0, defenses=1).endswith("→ DM\n<:ui_sword:1> off · <:ui_shield:2> on")


def test_fit_lines_cuts_long_lists():
    from clashhero.cogs.legends import fit_lines

    lines = [f"line {i:03d}" for i in range(100)]
    text = fit_lines(lines, 200)
    assert len(text) <= 200 and text.endswith(" more") and text.startswith("line 000")
    assert fit_lines(lines[:2], 200) == "line 000\nline 001"


def _week(**kw):
    days = [
        repo.WeekDay(f"2026-11-0{2 + i}", 3000, 3040, repo.DayStats("#P", [40], [-10], cap=None))
        for i in range(7)
    ]
    args = dict(name="P*", tag="#P", league="Legend II", week_id="2026-11-02", days=days, weekly_cap=30)
    return E.week_embed(**{**args, **kw})


def test_week_embed_layout():
    e = _week()
    assert e.title == "P\\* (#P)" and e.url == player_link("#P")  # the name markdown-escaped
    assert e.description.startswith("**Legend II** · Week of Nov\xa02 – Nov\xa09\n```")
    assert week_totals(e) == [
        "⚔️ **7/30** attacks · ▲ **+280**",
        "🛡️ **7/30** defenses · ▼ **-70**",
        "🏆 ▲ **+210** net",
    ]
    assert e.footer.text == "battles are inferred from trophy changes · days reset 05:00 UTC"
    assert _week(league=None, weekly_cap=None).description.startswith(
        "**Ranked week of Nov\xa02 – Nov\xa09**"
    )


@pytest.mark.parametrize(
    ("attacks", "defenses", "attacked", "defended", "net"),
    [
        (
            [40] * 32,
            [-30] * 40,
            "**32** attacks · ▲ **+1,280**",
            "**40** defenses · ▼ **-1,200**",
            "▲ **+80**",
        ),
        ([30], [-30], "**1** attack · ▲ **+30**", "**1** defense · ▼ **-30**", "**0**"),
        ([0], [], "**1** attack · **0**", "**0** defenses", "**0**"),
        ([], [], "**0** attacks", "**0** defenses", None),
    ],
)
def test_the_totals_of_a_week(attacks, defenses, attacked, defended, net):
    """A week without a battle read "0 · 0", and "+1280" had no comma."""
    day = repo.WeekDay("2026-11-02", 5000, 5080, repo.DayStats("#P", attacks, defenses))
    totals = [f"⚔️ {attacked}", f"🛡️ {defended}", *([f"🏆 {net} net"] if net else [])]
    assert week_totals(_week(league="Legend League I", days=[day], weekly_cap=None)) == totals


def test_week_embed_marks_a_day_recorded_only_in_part():
    """Its battles don't lead from its start to its end."""
    e = _week(cut_short={"2026-11-03"})
    assert {day: end for day, (_, end, *_) in week_rows(e).items() if "*" in end} == {"Nov 3": "3040*"}
    assert e.footer.text.endswith(" · days reset 05:00 UTC · * only part of this day was recorded")
    assert _week(cut_short={"2026-11-10"}).footer.text == _week().footer.text  # not in this week


def test_week_embed_league_icon(monkeypatch):
    monkeypatch.setattr(EMOJIS, "_by_name", {"lt_legend_ii": "<:lt_legend_ii:1>"})
    assert _week().description.startswith("<:lt_legend_ii:1> **Legend II** · Week of")


def test_history_embed():
    seasons = [
        {
            "season_id": "2026-11-02",
            "final_trophies": 5300,
            "official": True,
            "peak_trophies": 5400,
            "days": 20,
            "attacks": 160,
        }
    ]
    e = E.history_embed(name="Amy", tag="#A", seasons=seasons, best_trophies=6123, names=["Old_1", "Amy"])
    assert e.title == "Amy (#A)" and e.url == player_link("#A")
    assert e.description.startswith("**Legend history**\n```") and "5300" in e.description
    assert "\n2026\nNov 2–Nov 30 " in e.description and "2026-11-02" not in e.description  # by its dates
    fields = {f.name: f.value for f in e.fields}
    assert fields == {"All-time best": "🏆 **6,123**", "Name history": "Old\\_1 → Amy"}
    assert e.footer.text is None
    empty = E.history_embed(name="Amy", tag="#A", seasons=[], best_trophies=None, names=["Amy"])
    assert empty.description == "**Legend history**\nNo seasons recorded yet." and not empty.fields
    first = date(2026, 11, 2)
    many = [{**seasons[0], "season_id": str(first + timedelta(days=28 * i))} for i in range(200, 0, -1)]
    long = E.history_embed(name="Amy", tag="#A", seasons=many, best_trophies=None, names=[])
    assert len(long.description) <= 4000 and long.description.endswith(" more")
    assert "\n```\n… and " in long.description  # the code block closes, the seasons left off are counted


def test_history_seasons_ending_in_the_same_month_read_apart():
    seasons = [
        {
            **dict(final_trophies=5300, official=True, peak_trophies=5400, days=28, attacks=200),
            "season_id": sid,
        }
        for sid in ("2027-11-01", "2027-10-04")  # both end in November 2027
    ]
    e = E.history_embed(name="Amy", tag="#A", seasons=seasons, best_trophies=None, names=[])
    assert "\n2027\nNov 1–Nov 29 " in e.description and "\nOct 4–Nov 1 " in e.description
    assert "Nov 2027" not in e.description


def test_board_embed_clan_author():
    entries = [repo.BoardEntry("#A", "Amy", 17, 5100, repo.DayStats("#A", [40]))]
    e = E.board_embed(title="Legends today", entries=entries, clan_name="Clan", clan_tag="#C", badge_url="b")
    assert (e.author.name, e.author.url, e.author.icon_url) == ("Clan", clan_link("#C"), "b")
    assert "Amy" in e.description
    assert E.board_embed(title="t", entries=entries).author.name is None  # no clan, no author
