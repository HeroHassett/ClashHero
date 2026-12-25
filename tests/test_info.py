from datetime import UTC, datetime, timedelta

import pytest

from clashhero.cogs._info_embeds import (
    UnitLevel,
    activity_histogram,
    ago,
    render_histogram,
    rushed_progress,
    th_distribution,
    upgrade_progress,
)
from clashhero.cogs.summary import missed_by_clan, missed_by_player, win_rate
from clashhero.repos import stats

NOW = datetime(2026, 11, 7, 12, tzinfo=UTC)


def iso(at):
    return at.isoformat()


def test_ago():
    assert ago(None, NOW) == "—"
    assert ago(NOW - timedelta(minutes=5), NOW) == "5m"
    assert ago((NOW - timedelta(hours=3)).isoformat(), NOW) == "3h"
    assert ago(NOW - timedelta(days=2, hours=1), NOW) == "2d"


def test_activity_histogram_with_offset():
    rows = [("2026-11-06T23", 2), ("2026-11-07T00", 3), ("2026-11-05T23", 1)]
    assert activity_histogram(rows)[23] == 3
    shifted = activity_histogram(rows, offset_minutes=60)  # UTC+1
    assert shifted[0] == 3 and shifted[1] == 3
    text = render_histogram(shifted)
    assert text.count("\n") == 25 and "00:00" in text


def test_th_distribution():
    assert th_distribution([16, 15, 16, None, 14]) == [(16, 2), (15, 1), (14, 1)]


def units():
    return [
        UnitLevel("Barbarian", "troops", 10, 12, 11),  # rushed by 1, 2 remaining
        UnitLevel("Archer Queen", "heroes", 90, 95, 85),  # fine, 5 remaining
        UnitLevel("New Troop", "troops", 1, 3, None),  # new at this TH, not rushable
        UnitLevel("Giant Gauntlet", "equipment", 5, 18, 15),  # equipment excluded from rush
    ]


def test_rushed_progress():
    rushed, prog = rushed_progress(units())
    assert [u.name for u in rushed] == ["Barbarian"]
    assert (prog.done, prog.total) == (1, 11 + 85)
    assert round(prog.percent, 2) == round(100 / 96, 2)


def test_upgrade_progress():
    pending, prog = upgrade_progress(units())
    assert [u.name for u in pending] == ["Barbarian", "Archer Queen", "New Troop", "Giant Gauntlet"]
    assert prog.total == 12 + 95 + 3 + 18
    assert prog.done == 10 + 90 + 1 + 5


def test_summary_aggregations():
    rows = [
        {"clan_tag": "#A", "war_id": 1, "player_tag": "#P1", "name": "Ann", "missed": 2},
        {"clan_tag": "#A", "war_id": 2, "player_tag": "#P1", "name": "Ann", "missed": 1},
        {"clan_tag": "#A", "war_id": 2, "player_tag": "#P2", "name": "Bob", "missed": 1},
    ]
    assert missed_by_clan(rows) == {"#A": {"attacks": 4, "players": 2, "wars": 2}}
    assert missed_by_player(rows)[0] == ("Ann", "#P1", 3, 2)
    assert win_rate(3, 4) == "75%" and win_rate(0, 0) == "—"


async def seed_wars(db):
    await db.execute(
        "INSERT INTO wars (id, clan_tag, opponent_name, war_type, state, team_size, attacks_per_member, "
        "preparation_start, end_time, result) VALUES "
        "(1, '#C', 'Opp', 'random', 'warEnded', 2, 2, '2026-11-03T00:00:00+00:00', "
        "'2026-11-05T00:00:00+00:00', 'win'), "
        "(2, '#C', 'Opp2', 'random', 'inWar', 2, 2, '2026-11-06T00:00:00+00:00', NULL, NULL)"
    )
    await db.executemany(
        "INSERT INTO war_members (war_id, player_tag, name, town_hall, map_position, is_opponent) "
        "VALUES (?, ?, ?, 16, ?, ?)",
        [(1, "#A", "Ann", 1, 0), (1, "#B", "Bob", 2, 0), (1, "#X", "Xeno", 1, 1)],
    )
    await db.executemany(
        "INSERT INTO war_attacks (war_id, attack_order, attacker_tag, defender_tag, stars, destruction, "
        "is_fresh, new_stars, is_opponent, seen_at) VALUES (?, ?, ?, ?, ?, 90, 1, ?, ?, 'x')",
        [(1, 1, "#A", "#X", 3, 3, 0), (1, 2, "#X", "#A", 2, 2, 1)],
    )


async def test_stats_wars(db):
    await seed_wars(db)
    start = datetime(2026, 11, 2, 5, tzinfo=UTC)
    end = datetime(2026, 11, 30, 5, tzinfo=UTC)
    missed = await stats.missed_attacks(db, ["#C"], start, end)
    assert sorted((r["player_tag"], r["missed"]) for r in missed) == [("#A", 1), ("#B", 2)]
    results = await stats.war_results(db, ["#C"], start, end)
    assert (results[0]["wins"], results[0]["total"]) == (1, 1)
    current = await stats.current_wars(db, ["#C"])
    assert [r["id"] for r in current] == [2]
    leaders = await stats.war_star_leaders(db, ["#C"], start, end)
    assert [(r["player_tag"], r["value"]) for r in leaders] == [("#A", 3)]
    attacks = await stats.attack_rows(db, ["#C"], start, end)
    assert [(r["attacker_name"], r["defender_name"]) for r in attacks] == [("Ann", "Xeno")]


async def seed_typed_wars(db):
    rows = [
        (11, "random", "win", "2026-11-03T00:00:00+00:00"),
        (12, "cwl", "win", "2026-11-04T00:00:00+00:00"),
        (13, "friendly", "lose", "2026-11-05T00:00:00+00:00"),
    ]
    for war_id, kind, result, prep in rows:
        await db.execute(
            "INSERT INTO wars (id, clan_tag, opponent_name, war_type, state, team_size, attacks_per_member, "
            "preparation_start, end_time, result) VALUES (?, '#T', 'Opp', ?, 'warEnded', 1, 1, ?, ?, ?)",
            (war_id, kind, prep, prep, result),
        )
        await db.execute(
            "INSERT INTO war_members (war_id, player_tag, name, town_hall, map_position, is_opponent) "
            "VALUES (?, '#M', 'Mia', 16, 1, 0)",
            (war_id,),
        )


async def test_war_results_and_missed_attacks_take_a_war_type(db):
    await seed_typed_wars(db)
    start, end = datetime(2026, 11, 2, 5, tzinfo=UTC), datetime(2026, 11, 30, 5, tzinfo=UTC)
    [regular] = await stats.war_results(db, ["#T"], start, end, war_type="random")
    assert (regular["wins"], regular["losses"]) == (1, 0)
    [every] = await stats.war_results(db, ["#T"], start, end)
    assert (every["wins"], every["losses"], every["total"]) == (2, 1, 3)
    missed = await stats.missed_attacks(db, ["#T"], start, end, war_type="cwl")
    assert [r["war_type"] for r in missed] == ["cwl"]
    assert len(await stats.missed_attacks(db, ["#T"], start, end)) == 3


async def test_war_star_leaders_leave_out_friendly_wars(db):
    await seed_typed_wars(db)
    for war_id, tag, new in ((11, "#M", 0), (12, "#M", 2), (13, "#M", 3)):
        await db.execute(
            "INSERT INTO war_attacks (war_id, attack_order, attacker_tag, defender_tag, stars, destruction, "
            "is_fresh, new_stars, is_opponent, seen_at) VALUES (?, 1, ?, '#X', 3, 90, 1, ?, 0, 'x')",
            (war_id, tag, new),
        )
    start, end = datetime(2026, 11, 2, 5, tzinfo=UTC), datetime(2026, 11, 30, 5, tzinfo=UTC)
    [row] = await stats.war_star_leaders(db, ["#T"], start, end)
    assert row["value"] == 2  # the CWL war counts, the friendly war's 3 don't


async def test_war_results_leave_out_wars_with_no_known_result(db):
    await seed_wars(db)
    await db.execute(  # its end was missed and the war log didn't have it
        "INSERT INTO wars (id, clan_tag, opponent_name, war_type, state, preparation_start, result) "
        "VALUES (3, '#C', 'Opp3', 'random', 'warEnded', '2026-11-08T00:00:00+00:00', NULL)"
    )
    start, end = datetime(2026, 11, 2, 5, tzinfo=UTC), datetime(2026, 11, 30, 5, tzinfo=UTC)
    [row] = await stats.war_results(db, ["#C"], start, end)
    assert (row["wins"], row["losses"], row["ties"], row["total"]) == (1, 0, 0, 1)


async def test_stats_season_and_activity(db):
    await db.executemany(
        "INSERT INTO players (player_tag, name, town_hall, trophies, clan_tag, last_seen, updated_at) "
        "VALUES (?, ?, 16, ?, '#C', ?, 'x')",
        [("#A", "Ann", 5000, NOW.isoformat()), ("#B", "Bob", 4000, None)],
    )
    await db.executemany(
        "INSERT INTO season_stats (season_id, player_tag, clan_tag, donations, received, activity) "
        "VALUES ('s1', ?, '#C', ?, ?, ?)",
        [("#A", 100, 10, 5), ("#B", 300, 0, 1)],
    )
    await db.executemany(
        "INSERT INTO activity (player_tag, hour, clan_tag, count) VALUES (?, ?, '#C', ?)",
        [("#A", "2026-11-07T10", 2), ("#A", "2026-11-01T10", 9)],
    )
    don = await stats.clan_donations(db, "#C", "s1", NOW)
    assert [r["name"] for r in don] == ["Bob", "Ann"]
    seen = await stats.lastseen_rows(db, "#C", NOW)
    assert [(r["name"], r["day_activity"]) for r in seen] == [("Ann", 2), ("Bob", 0)]
    assert await stats.activity_week(db, ["#C"], NOW) == [("2026-11-01T10", 9), ("2026-11-07T10", 2)]
    top = await stats.top_season_players(db, ["#C"], "s1", "donations", 1)
    assert top[0]["name"] == "Bob"
    trophies = await stats.clan_trophy_summary(db, ["#C"])
    assert (trophies[0]["members"], trophies[0]["total"]) == (2, 9000)


async def test_membership_history(db):
    await db.execute(
        "INSERT INTO clan_membership_events (clan_tag, player_tag, kind, occurred_at) VALUES "
        "('#C', '#A', 'join', '2026-11-01'), ('#C', '#A', 'leave', '2026-11-03')"
    )
    rows = await stats.membership_history(db, "#A")
    assert [r["kind"] for r in rows] == ["leave", "join"]


async def moves(db, *events):
    """Stores (clan, "join" or "leave", time) of the player #A, in this order."""
    await db.executemany(
        "INSERT INTO clan_membership_events (clan_tag, player_tag, kind, occurred_at) VALUES (?, '#A', ?, ?)",
        events,
    )


async def history(db):
    return [(r["clan_tag"], r["kind"]) for r in await stats.membership_history(db, "#A")]


@pytest.mark.parametrize("stored", [("leave", "join"), ("join", "leave")])
async def test_a_move_seen_in_one_moment_ends_with_the_join(db, stored):
    halves = {"leave": ("#OLD", "leave", iso(NOW)), "join": ("#NEW", "join", iso(NOW))}
    await moves(db, *(halves[half] for half in stored))
    assert await history(db) == [("#NEW", "join"), ("#OLD", "leave")]


async def test_a_move_whose_join_was_seen_first_ends_with_the_join(db):
    """The clans are read one after the other. Nobody is in two of them."""
    await moves(
        db,
        ("#A1", "join", iso(NOW - timedelta(days=3))),
        ("#B1", "join", iso(NOW - timedelta(minutes=2))),  # over to B ...
        ("#C1", "join", iso(NOW - timedelta(minutes=1))),  # ... and at once to C
        ("#A1", "leave", iso(NOW)),
        ("#B1", "leave", iso(NOW + timedelta(minutes=1))),
    )
    assert await history(db) == [
        ("#C1", "join"),
        ("#B1", "leave"),
        ("#B1", "join"),
        ("#A1", "leave"),
        ("#A1", "join"),
    ]


async def test_a_quick_visit_ends_with_the_leave(db):
    await moves(db, ("#C", "join", iso(NOW)), ("#C", "leave", iso(NOW + timedelta(minutes=1))))
    assert await history(db) == [("#C", "leave"), ("#C", "join")]


@pytest.mark.parametrize(
    ("moves", "since"),
    [
        ([("join", 0)], 0),
        ([("join", 0), ("leave", 500), ("join", 501)], 0),  # an hour away
        ([("join", 0), ("leave", 500), ("join", 548)], 548),  # two days away
        ([("join", 0), ("leave", 500), ("join", 548), ("leave", 600), ("join", 623)], 548),
        ([("leave", 0), ("join", 1)], None),  # was there before the bot, and only away for an hour
        ([("leave", 0), ("join", 48)], 48),
        ([("join", 0), ("join", 500)], 0),  # the bot missed the leave
        ([("join", 0), ("leave", 500)], None),  # ... or when they came back
    ],
)
def test_a_stay_begins_with_the_first_join_after_a_day_away(moves, since):
    events = [{"kind": kind, "occurred_at": iso(NOW + timedelta(hours=hours))} for kind, hours in moves]
    assert stats.stay_since(events) == (None if since is None else iso(NOW + timedelta(hours=since)))


# ------------------------------------------------------------------ displays


def icons(monkeypatch, *names):
    from clashhero.services.emojis import EMOJIS

    monkeypatch.setattr(EMOJIS, "_by_name", {n: f"<:{n}:1>" for n in names})


def sample_clan(**extra):
    from types import SimpleNamespace as NS

    fields = dict(
        name="Meadow", tag="#2J8", level=25, member_count=48, type="inviteOnly",
        war_league=NS(name="Gold League I"), capital_league=NS(name="Gold League II"),
        location=NS(name="United States", country_code="US"), war_wins=120, war_losses=30,
        war_ties=5, war_win_streak=3, public_war_log=True, war_frequency="always",
        required_townhall=13, required_trophies=2000, points=45000, capital_points=3200,
        _raw_data={"labels": [{"name": "Clan Wars"}]},
        members=[NS(town_hall=16), NS(town_hall=17), NS(town_hall=16)],
    )  # fmt: skip
    return NS(**{**fields, **extra})


def test_clan_info_fields(monkeypatch):
    from clashhero.cogs.info import clan_info_fields

    icons(
        monkeypatch,
        *(
            "cwl_gold_i",
            "capital_gold_ii",
            "res_trophy",
            "th13",
            "ui_arrow_up",
            "ui_arrow_down",
            "ui_draw",
            "ui_sword",
            "lbl_clan_wars",
        ),
    )
    fields = {name: (value, inline) for name, value, inline in clan_info_fields(sample_clan())}
    assert fields["Members"] == ("**48**/50", True)
    assert fields["War League"][0] == "<:cwl_gold_i:1> Gold League I"
    assert fields["Capital League"][0] == "<:capital_gold_ii:1> Gold League II"
    assert fields["Location"][0] == "🇺🇸 United States"
    assert fields["War Record"][0].splitlines() == [
        "<:ui_arrow_up:1> **120** won",  # green ▲ wins, red ▼ losses
        "<:ui_arrow_down:1> **30** lost",
        "<:ui_draw:1> **5** tied",  # every line begins with a sign
        "<:ui_sword:1> **3** win streak",
    ]
    assert fields["Requirements"][0] == "<:th13:1> **TH13+**\n<:res_trophy:1> **2,000**"
    assert fields["Clan Points"][0] == "<:res_trophy:1> **45,000**"
    assert fields["Capital Trophies"][0] == "<:res_trophy:1> **3,200**"  # as the game calls them
    assert fields["Labels"] == ("<:lbl_clan_wars:1> Clan Wars", False)
    assert fields["Town Hall Spread"][1] is False and "**2**" in fields["Town Hall Spread"][0]
    assert all(len(value) <= 1024 for value, _ in fields.values())


def test_clan_info_fields_private_log_and_no_icons():
    from clashhero.cogs.info import clan_info_fields

    clan = sample_clan(public_war_log=False, required_townhall=None, location=None, war_league=None)
    fields = {name: value for name, value, _ in clan_info_fields(clan)}
    assert fields["War Record"].splitlines() == ["▲ **120** won", "⚔️ **3** win streak"]  # losses unknown
    assert fields["Requirements"] == "🏆 **2,000**"
    assert fields["War League"] == "—" and fields["Location"] == "—"
    assert fields["Capital League"] == "Gold League II"  # no badge uploaded: just the name


def test_clan_info_of_a_clan_that_asks_for_builder_base_trophies():
    from clashhero.cogs.info import clan_info_fields

    asks = sample_clan(required_townhall=13, required_trophies=2000, required_builder_base_trophies=5500)
    fields = {name: value for name, value, _ in clan_info_fields(asks)}
    assert fields["Requirements"] == "**TH13+**\n🏆 **2,000**\n🏆 **5,500** Builder Base"


def test_clan_info_of_a_clan_that_asks_for_nothing():
    """The game has Town Hall 1 and 0 trophies for it."""
    from clashhero.cogs.info import clan_info_fields

    open_to_all = sample_clan(required_townhall=1, required_trophies=0, required_builder_base_trophies=0)
    assert ("Requirements", "None", True) in clan_info_fields(open_to_all)


def test_clan_info_league_badges_for_the_top_leagues(monkeypatch):
    from types import SimpleNamespace as NS

    from clashhero.cogs.info import clan_info_fields

    icons(monkeypatch, "cwl_titan_i", "capital_titan_iii", "cwl_legend", "capital_legend")
    titan = sample_clan(war_league=NS(name="Titan League I"), capital_league=NS(name="Titan League III"))
    fields = {name: value for name, value, _ in clan_info_fields(titan)}
    assert fields["War League"] == "<:cwl_titan_i:1> Titan League I"
    assert fields["Capital League"] == "<:capital_titan_iii:1> Titan League III"
    legend = sample_clan(war_league=NS(name="Legend League"), capital_league=NS(name="Legend League"))
    fields = {name: value for name, value, _ in clan_info_fields(legend)}
    assert fields["War League"] == "<:cwl_legend:1> Legend League"
    assert fields["Capital League"] == "<:capital_legend:1> Legend League"
    unranked = sample_clan(war_league=NS(name="Unranked"), capital_league=NS(name="Unranked"))
    fields = {name: value for name, value, _ in clan_info_fields(unranked)}
    assert fields["War League"] == fields["Capital League"] == "Unranked"


def test_clan_heading_with_badge_and_maintenance():
    import discord

    from clashhero.cogs.info import clan_heading
    from clashhero.utils.fmt import clan_link

    e = clan_heading(discord.Embed(description="body"), "Meadow", "#2J8", "https://badge")
    assert (e.author.name, e.author.url, e.author.icon_url) == (
        "Meadow (#2J8)",
        clan_link("#2J8"),
        "https://badge",
    )
    assert e.description == "body"
    assert clan_heading(discord.Embed(), None, "#2J8", None).author.name == "#2J8"  # untracked clan
    # make_embed's maintenance notice moves from the author line to the top of the description.
    notice = discord.Embed(description="```\ntable\n```").set_author(name="🛠️ maintenance")
    clan_heading(notice, "Meadow", "#2J8", None)
    assert notice.author.name == "Meadow (#2J8)"
    assert notice.description == "-# 🛠️ maintenance\n```\ntable\n```"
    full = discord.Embed(description="x" * 4090).set_author(name="🛠️ maintenance")
    assert clan_heading(full, "Meadow", "#2J8", None).author.name == "🛠️ maintenance"  # no room to move


def test_membership_lines_and_donation_totals(monkeypatch):
    from clashhero.cogs.info import donation_totals, membership_lines
    from clashhero.utils.fmt import clan_link

    row = {
        "kind": "join",
        "clan_tag": "#C",
        "clan_name": "Mea_dow",
        "occurred_at": "2026-11-01T00:00:00+00:00",
    }
    unnamed = {**row, "kind": "leave", "clan_tag": "#D", "clan_name": None}
    assert membership_lines([row, unnamed, row]) == [
        f"▲ Joined **[Mea\\_dow]({clan_link('#C')})** <t:1793491200:d>",
        f"▼ Left **[#D]({clan_link('#D')})** <t:1793491200:d>",
        "▲ Joined **Mea\\_dow** <t:1793491200:d>",  # linked above
    ]
    icons(monkeypatch, "ui_arrow_up_blue", "ui_arrow_down")
    assert donation_totals(12345, 678) == (
        "<:ui_arrow_up_blue:1> **12,345** donated · <:ui_arrow_down:1> **678** received"
    )


WAR = {
    "opponent_name": "Red_Rocks",
    "opponent_tag": "#OPP",
    "team_size": 15,
    "war_type": "cwl",
    "cwl_round": 3,
    "state": "inWar",
    "clan_stars": 42,
    "opponent_stars": 39,
    "clan_destruction": 95.33,
    "opponent_destruction": 90.1,
    "start_time": "2026-11-10T00:00:00+00:00",
    "end_time": "2026-11-11T00:00:00+00:00",
}


def test_war_block(monkeypatch):
    from clashhero.cogs.summary import war_block
    from clashhero.utils.fmt import clan_link

    icons(monkeypatch, "ui_sword", "ui_war_star", "ui_stopwatch", "ui_arrow_up", "ui_arrow_down")
    assert war_block("Meadow", WAR) == [
        f"**Meadow** vs **[Red\\_Rocks]({clan_link('#OPP')})**",
        "<:ui_sword:1> CWL round 3 · 15 vs 15",
        "<:ui_arrow_up:1> <:ui_war_star:1> **42** – **39** · 95.3% – 90.1%",  # ahead: green ▲
        "<:ui_stopwatch:1> Battle day · ends <t:1794355200:R>",
    ]
    behind = war_block("Meadow", {**WAR, "clan_stars": 30})
    assert behind[2].startswith("<:ui_arrow_down:1> ")
    level = war_block("Meadow", {**WAR, "opponent_stars": 42, "opponent_destruction": 95.33})
    assert level[2].startswith("<:ui_war_star:1> ")  # level: no arrow
    prep = war_block("Meadow", {**WAR, "state": "preparation", "war_type": "random", "opponent_tag": None})
    assert prep == [
        "**Meadow** vs **Red\\_Rocks**",
        "<:ui_sword:1> War · 15 vs 15",
        "<:ui_stopwatch:1> Preparation · battle day starts <t:1794268800:R>",
    ]
    assert war_block("Mea_dow", None) == ["**Mea\\_dow** · not in war"]


def test_cwl_and_best_blocks(monkeypatch):
    from clashhero.cogs.summary import best_field, cwl_status_body, section

    clans = [("Mea_dow", "Gold League I", True, "Season over")]
    assert cwl_status_body(clans).split("\n")[2:] == ["**Gold League I**", "✅ **Mea\\_dow** · Season over"]
    icons(monkeypatch, "cwl_gold_i", "ui_donate_troops")
    assert cwl_status_body(clans).split("\n")[2] == "<:cwl_gold_i:1> **Gold League I**"
    assert best_field("Donations", [{"name": "A_b", "value": 1234}]) == (
        "<:ui_donate_troops:1> Donations",
        "`  1,234` A\\_b",  # values right-aligned in chips so the column lines up
    )
    assert best_field("Clan Games", []) == ("Clan Games", "—")  # no icon uploaded: the name alone
    assert section("Top donors") == "\n**Top donors**\n"  # a table's code block ends without a newline


# ------------------------------------------------------------------ /clan commands


def info_cog(db, clan=None):
    from types import SimpleNamespace as NS

    from clashhero.cogs.info import Info

    async def get_clan(tag):
        return clan

    return Info(NS(db=db, coc=NS(get_clan=get_clan), collector=None))


def command_interaction(db):
    from types import SimpleNamespace as NS

    sent = []

    class Response:
        done = False

        async def defer(self, **kwargs):
            self.done = True

        async def send_message(self, **kwargs):
            sent.append(kwargs)

        def is_done(self):
            return self.done

    async def followup_send(**kwargs):
        sent.append(kwargs)

    interaction = NS(
        client=NS(db=db),
        guild_id=None,
        channel_id=None,
        user=NS(id=1),
        response=Response(),
        followup=NS(send=followup_send),
    )
    return interaction, sent


async def test_a_clans_description_is_shown_as_typed(db):
    """Any clan can write one in the game: no formatting and no hidden links under the bot's name."""
    typed = "*** WAR CLAN *** [loot](https://a.example) [gems](https://evil.example)"
    cog = info_cog(db, sample_clan(description=typed))
    interaction, sent = command_interaction(db)
    await cog.clan_info.callback(cog, interaction, "#2J8")
    shown = sent[0]["embed"].description
    assert shown.startswith("\\*\\*\\* WAR CLAN") and "](" not in shown


async def test_member_tables_show_dashes_not_question_marks(db):
    cog = info_cog(db)
    rows = [
        {"player_tag": "#A", "name": "青竹_`x`", "town_hall": None, "trophies": None, "clan_role": None,
         "heroes_total": None, "war_opted_in": None, "league": None},
        {"player_tag": "#B", "name": "Bo", "town_hall": 15, "trophies": 4000, "clan_role": "admin",
         "heroes_total": 200, "war_opted_in": 1, "league": "Legend League I"},
    ]  # fmt: skip
    for mode in ("th", "trophies", "role", "heroes", "war-pref", "join-date"):
        body = await cog._members_table("#C", [dict(r) for r in rows], mode)
        assert "?" not in body and "None" not in body, mode
        boxes = 1 if mode in ("heroes", "join-date") else 2
        assert body.count("```") == 2 * boxes, mode  # the backtick in a name can't end the code block
        assert body.split("```")[1].splitlines()[1].split()[-1] == "NAME", mode  # names last
    known = {"th": "**Town Hall 15** (1)", "trophies": "**Legend League I** (1)", "role": "**Elders** (1)"}
    unknown = {"th": "Town Hall not known", "trophies": "League not known", "role": "Role not known"}
    for mode, heading in known.items():
        lines = (await cog._members_table("#C", [dict(r) for r in rows], mode)).splitlines()
        assert [line for line in lines if "**" in line] == [heading, f"**{unknown[mode]}** (1)"]


async def test_activity_title_stays_under_the_title_limit(db):
    cog = info_cog(db)
    assert await cog._activity_title([f"#C{i}" for i in range(40)]) == "Activity · 40 clans"
    await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES ('#C1', 'Al_pha', 'x')")
    assert await cog._activity_title(["#C1"]) == "Activity · Al\\_pha"
    assert await cog._activity_title(["#ZZZ"]) == "Activity · #ZZZ"


async def test_clan_info_title_is_escaped(db):
    clan = sample_clan(name="*Best*_Clan", tag="#2J8", description="hi", badge=None)
    cog = info_cog(db, clan)
    interaction, sent = command_interaction(db)
    await cog.clan_info.callback(cog, interaction, "#2J8")
    assert sent[0]["embed"].title == "\\*Best\\*\\_Clan (#2J8)"


async def test_clan_donations_before_the_first_one_of_a_season(db):
    from clashhero.utils.seasons import game_season

    cog = info_cog(db)
    interaction, sent = command_interaction(db)
    await cog.clan_donations.callback(cog, interaction, "#2J8")
    start = game_season().start
    text = f"No donations recorded since the season started on {start:%b} {start.day}."
    assert sent[0]["embed"].description == text


async def test_clan_history_lists_the_newest_and_counts_the_rest(db):
    from clashhero.utils.fmt import clan_link

    cog = info_cog(db)
    interaction, sent = command_interaction(db)
    await db.store_player_row("#2PP", {"name": "Ann"}, "x")
    await cog.clan_history.callback(cog, interaction, "#2PP")
    assert sent[0]["embed"].description == "No join/leave events recorded for this player."
    await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES ('#2J8', 'Best Clan', 'x')")
    first = datetime(2026, 11, 1, tzinfo=UTC)
    await db.executemany(
        "INSERT INTO clan_membership_events (clan_tag, player_tag, kind, occurred_at) "
        "VALUES ('#2J8', '#2PP', ?, ?)",
        [("leave" if i % 2 else "join", (first + timedelta(hours=i)).isoformat()) for i in range(121)],
    )
    await cog.clan_history.callback(cog, interaction, "#2PP")
    lines = sent[1]["embed"].description.splitlines()
    newest = int(first.timestamp()) + 120 * 3600
    assert lines[:2] == [
        f"▲ Joined **[Best Clan]({clan_link('#2J8')})** <t:{newest}:d>",
        f"▼ Left **Best Clan** <t:{newest - 3600}:d>",
    ]
    assert len(lines) == 21 and lines[-1] == "-# and 101 earlier ones"


async def test_donations_footer_names_the_season(db):
    from clashhero.utils.seasons import game_season, season_label

    cog = info_cog(db)
    interaction, sent = command_interaction(db)
    await cog.clan_donations.callback(cog, interaction, "#2J8")
    footer = sent[0]["embed"].footer.text
    assert footer == f"Season · {season_label(game_season())}"  # not "Season ending 2026-11-30"
