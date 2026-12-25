"""/cwl members: the group's Town Halls as one table (strongest clan first), our place, the next
round's matchup, 🔄, a button to that round's lineup, and a menu to open one clan's CWL roster."""

import re
from datetime import UTC, datetime
from types import SimpleNamespace as NS

import discord
from test_cwl import GROUP, ROUND_4, A, B, C, D, coc_war, fake_interaction
from test_cwl_season_views import clicker

from clashhero.cogs import _war_views as V
from clashhero.cogs._war_embeds import (
    SMALL_PHONE_WIDTH,
    cwl_next_round_line,
    cwl_place_line,
    cwl_roster_text,
    cwl_th_table,
)
from clashhero.cogs.cwl import CWL
from clashhero.repos.war import Standing
from clashhero.utils.fmt import clan_link, display_width

BATTLE_DAY = datetime(2026, 11, 8, 9, tzinfo=UTC)


def code_lines(text: str) -> list[str]:
    start = text.index("```\n") + 4
    return text[start : text.index("\n```", start)].split("\n")


def clan(tag, name, ths, *, names=None):
    names = names or [f"{name[:1]}{i}" for i in range(len(ths))]
    return NS(
        tag=tag,
        name=name,
        badge=NS(medium=f"https://b/{tag[1:]}.png"),
        members=[
            NS(tag=f"{tag}{i}", name=n, town_hall=th)
            for i, (n, th) in enumerate(zip(names, ths, strict=True))
        ],
    )


# ------------------------------------------------------------------ the table


def test_th_table_lines_the_clans_up_strongest_first():
    clans = [
        clan("#X", "Top", [17] * 15),
        clan("#C", "Us", [18, 18, 17, 16, 12]),
        clan("#Y", "Low", [18, 13, 13]),
    ]
    assert code_lines(cwl_th_table(clans, "#C")) == [
        "  18 17 16 15 ≤14 CLAN",
        "»  2  1  1  ·   1 Us",  # ours, marked
        "   1  ·  ·  ·   2 Low",
        "   · 15  ·  ·   · Top",
    ]
    five = [clan("#C", "Us", [18, 17, 16, 15, 14])]  # five levels in all: each has its column
    assert code_lines(cwl_th_table(five, "#C"))[0] == "  18 17 16 15 14 CLAN"


def test_th_table_stops_at_the_lowest_town_hall_in_the_group():
    clans = [clan("#X", "Top", [17, 16, 15]), clan("#C", "Us", [17, 17])]
    assert code_lines(cwl_th_table(clans, "#C")) == [
        "   17  16  15  CLAN",
        "»   2   ·   ·  Us",
        "    1   1   1  Top",
    ]


# ------------------------------------------------------------------ the lines above it


def test_place_line_has_the_place_stars_destruction_and_movement():
    rows = [
        Standing("#X", "Top", stars=20, destruction=1500.0, wins=2),
        Standing("#C", "Us", stars=19, destruction=4005.0, wins=1),
    ]
    assert cwl_place_line(rows, "#C") == "🏆 **2nd** of 2\n★ **29** stars · **4,005%**"
    assert cwl_place_line(rows, "#C", {"#C": "down"}) == (
        "🏆 **2nd** of 2\n★ **29** stars · **4,005%** · moved down"
    )
    assert cwl_place_line(rows, "#Q") == ""


def round_war(state):
    us = clan("#C", "Us", [19] * 14 + [18])
    them = clan("#T", "Rivals", [19] * 15)
    return NS(state=state, clan=them, opponent=us, start_time=BATTLE_DAY, end_time=BATTLE_DAY)


def test_next_round_line_compares_the_two_lineups():
    stamp = f"<t:{int(BATTLE_DAY.timestamp())}:R>"
    assert cwl_next_round_line(4, round_war("preparation"), "#C") == (
        f"⚔️ **Round 4** vs Rivals · battle day {stamp} · TH19 **14**  TH18 **1** vs TH19 **15**"
    )
    assert cwl_next_round_line(7, round_war("inWar"), "#C") == (
        f"⚔️ **Round 7** vs Rivals · ends {stamp} · TH19 **14**  TH18 **1** vs TH19 **15**"
    )


def test_the_two_lineups_stay_in_one_line():
    """Unlike in the posts of a preparation day, where each has a heading and lines of its own."""
    war = round_war("preparation")
    war.clan = clan("#T", "Rivals", [19, 18, 17, 16, 15, 14])
    assert "\n" not in cwl_next_round_line(4, war, "#C")


def test_roster_text_ranks_by_town_hall_then_heroes():
    members = clan("#T", "Them", [16, 17, 17], names=["Bix", "Bo", "Bea"]).members
    heroes = {"#T1": 480, "#T2": 500}  # Bix's aren't known
    assert cwl_roster_text(members, heroes).split("\n") == [
        "🏰 **3** players · TH17 **2**  TH16 **1**",
        "```",
        "#  TH  HERO  NAME",
        "1  17   500  Bea",
        "2  17   480  Bo",
        "3  16     —  Bix",
        "```",
    ]
    assert code_lines(cwl_roster_text(members, None))[0] == "#  TH  NAME"


# ------------------------------------------------------------------ the views


def ids(view):
    return [getattr(c, "custom_id", None) or c.item.custom_id for c in view.children]


def test_members_view_has_refresh_the_lineup_button_and_the_roster_menu():
    options = V.roster_options([clan(A, "Us", [17]), clan(B, "Them", [17, 16])])
    view = V.cwl_members_view(A, "2026-12", options, 4)
    assert ids(view) == [
        "cm:group:2PP:2612",
        "cv:lineup:2PP:2612:4",
        "cs:r:stats:2PP:2612",
        "cm:roster:2PP:2612",
    ]
    refresh, lineup, standings, menu = (c.item for c in view.children)
    assert str(refresh.emoji) == "🔄" and lineup.label == "Round 4 lineup"
    assert standings.label == "Standings"
    assert menu.placeholder == "Pick a clan's roster"
    assert [(o.label, o.value, o.description) for o in menu.options] == [
        ("Us", A, "1 player · 1 at TH17"),
        ("Them", B, "2 players · 1 at TH17"),
    ]
    assert re.fullmatch(V.MEMBERS_TEMPLATE, ids(view)[0])
    assert re.fullmatch(V.ROSTER_TEMPLATE, ids(view)[-1])
    without = V.cwl_members_view(A, "2026-12", options, None)  # the season is over
    assert ids(without) == ["cm:group:2PP:2612", "cs:r:stats:2PP:2612", "cm:roster:2PP:2612"]


def test_roster_view_goes_back_to_the_group():
    options = V.roster_options([clan(A, "Us", [17]), clan(B, "Them", [17])], shown=B)
    view = V.cwl_roster_view(A, "2026-12", options)
    assert ids(view) == ["cm:group:2PP:2612", "cm:roster:2PP:2612"]
    back, menu = (c.item for c in view.children)
    assert back.label == "All clans"
    assert [o.default for o in menu.options] == [False, True]


class Pages:
    def __init__(self, db):
        self.db, self.shown = db, []

    async def render_members(self, guild_id, tag, *, season=None):
        self.shown.append(("group", tag, season))
        return discord.Embed(title="group"), discord.ui.View()

    async def render_roster(self, guild_id, tag, roster_of, *, season=None):
        self.shown.append(("roster", tag, roster_of, season))
        return discord.Embed(title="roster"), discord.ui.View()


async def test_the_buttons_and_menu_show_what_they_name(db):
    pages = Pages(db)
    interaction, edited, _ = clicker(pages, [B])
    button = await V.CwlGroupButton.from_custom_id(
        interaction, None, re.fullmatch(V.MEMBERS_TEMPLATE, "cm:group:2PP:2611")
    )
    await button.callback(interaction)
    menu = await V.CwlRosterSelect.from_custom_id(
        interaction, discord.ui.Select(), re.fullmatch(V.ROSTER_TEMPLATE, "cm:roster:2PP:2611")
    )
    await menu.callback(interaction)
    assert pages.shown == [("group", A, "2026-11"), ("roster", A, B, "2026-11")]
    assert [e["embed"].title for e in edited] == ["group", "roster"]


# ------------------------------------------------------------------ the command


def group_with_round_4(interaction):
    """The test group, with round 4 (us against B) in preparation and real Town Halls."""
    coc = interaction.client.coc
    w = coc_war(ROUND_4[0], "#W30")
    w.start_time = w.end_time = BATTLE_DAY
    w.clan.members = clan(A, "Us", [17, 16, 16, 16, 15]).members
    w.opponent.members = clan(B, "Them", [17, 17, 16, 16, 16]).members
    coc.wars["#W30"] = w
    coc.group.rounds.append(["#W30"])
    ths = {A: [17, 16, 16], B: [17, 17, 16], C: [16, 16, 15], D: [17, 16, 16, 14]}
    coc.group.clans = [clan(t, f"Clan {t}", ths.get(t, [14])) for t in GROUP]
    return coc


async def test_members_shows_the_table_our_place_and_the_next_round(db):
    interaction = fake_interaction(db)
    group_with_round_4(interaction)
    await CWL.members.callback(CWL(interaction.client), interaction, A)
    [msg] = interaction.followup.sent
    e, view = msg["embed"], msg["view"]
    assert e.title == "CWL group · November 2026"
    assert (e.author.name, e.author.url) == (f"Clan {A}", clan_link(A))
    place, stars, matchup, table, *_ = e.description.split("\n")
    assert place == "🏆 **2nd** of 8 · ▲ promotion spot"
    assert stars == "★ **17** stars · **1,100%** · moved up"  # 3rd when round 2 ended
    assert matchup.startswith(f"⚔️ **Round 4** vs Clan {B} · battle day <t:")
    assert matchup.endswith("TH17 **1**  TH16 **3**  TH15 **1** vs TH17 **2**  TH16 **3**")
    assert table == "```"  # no hole above it
    assert code_lines(e.description) == [
        "  17 16 15 14 CLAN",
        f"   2  1  ·  · Clan {B}",
        f"   1  2  ·  1 Clan {D}",
        f"»  1  2  ·  · Clan {A}",
        f"   ·  2  1  · Clan {C}",
        *(f"   ·  ·  ·  1 Clan {t}" for t in GROUP[4:]),
    ]
    assert e.footer.text == "Players at each Town Hall level · » this clan"
    assert ids(view)[:3] == ["cm:group:2PP:2611", "cv:lineup:2PP:2611:4", "cs:r:stats:2PP:2611"]


async def test_a_finished_cwl_doesnt_say_who_moved_in_its_last_round(db):
    interaction = fake_interaction(db)
    group_with_round_4(interaction).group.state = "ended"
    await CWL.members.callback(CWL(interaction.client), interaction, A)
    await CWL.stats.callback(CWL(interaction.client), interaction, A)
    members, stats = (msg["embed"].description for msg in interaction.followup.sent)
    assert "★ **17** stars · **1,100%**\n" in members and "moved" not in members
    assert "★ **17** stars\n" in stats and "moved" not in stats


async def test_members_still_shows_the_table_when_the_wars_wont_load(db):
    interaction = fake_interaction(db)
    coc = group_with_round_4(interaction)

    async def broken(tags):
        raise __import__("coc").GatewayError(504, {"reason": "gateway"})
        yield  # an async generator, like coc.py's

    coc.get_league_wars = broken
    await CWL.members.callback(CWL(interaction.client), interaction, A)
    [msg] = interaction.followup.sent
    warning, table = msg["embed"].description.split("\n", 1)
    assert warning.startswith("⚠️ The game didn't answer for 7 of 7 wars")
    assert table.startswith("```\n")
    assert "cv:lineup" not in "".join(ids(msg["view"]))  # no round is known


async def test_roster_page_lists_one_clan(db, monkeypatch):
    monkeypatch.setattr(V, "HEROES", V.HeroTotals())
    interaction = fake_interaction(db)
    coc = group_with_round_4(interaction)

    async def get_player(tag):
        return NS(tag=tag, _raw_data={"heroes": [{"level": 400 + int(tag[-1]), "village": "home"}]})

    coc.get_player = get_player
    e, view = await CWL(interaction.client).render_roster(1, A, B, season="2026-11")
    assert e.title == "CWL roster · November 2026"
    assert (e.author.name, e.author.url) == (f"Clan {B}", clan_link(B))
    assert code_lines(e.description) == [
        "#  TH  HERO  NAME",
        "1  17   401  C1",
        "2  17   400  C0",
        "3  16   402  C2",
    ]
    assert e.footer.text == "HERO = hero levels added up"
    assert ids(view) == ["cm:group:2PP:2611", "cm:roster:2PP:2611"]
    assert [o.value for o in view.children[1].item.options if o.default] == [B]


async def test_roster_of_a_clan_no_longer_in_the_group(db):
    interaction = fake_interaction(db)
    group_with_round_4(interaction)
    try:
        await CWL(interaction.client).render_roster(1, A, "#2RR", season="2026-11")
    except Exception as e:
        assert str(e) == "That clan isn't in this CWL group."
    else:
        raise AssertionError("expected an error")


async def test_no_place_before_the_first_battle_day(db):
    interaction = fake_interaction(db)
    coc = group_with_round_4(interaction)
    coc.group.rounds = [["#W30"]]  # round 1, in preparation: nobody has a star yet
    await CWL.members.callback(CWL(interaction.client), interaction, A)
    [msg] = interaction.followup.sent
    first = msg["embed"].description.split("\n")[0]
    assert first.startswith(f"⚔️ **Round 1** vs Clan {B} · battle day")


def test_th_table_fits_a_phone_with_long_names():
    clans = [
        clan("#C", "SunflowerFields", [19, 19, 18, 17, 16, 15, 14]),
        clan("#X", "Moonlit Valley!", [19, 13]),
    ]
    lines = code_lines(cwl_th_table(clans, "#C"))
    assert lines[0] == "  19 18 17 16 ≤15 CLAN"
    assert lines[1].endswith("SunflowerFields")  # the whole name
    assert max(display_width(line) for line in lines) <= SMALL_PHONE_WIDTH
    without_lump = code_lines(cwl_th_table([clan("#C", "SunflowerFields", [19, 18])], "#C"))
    assert without_lump[1].endswith("SunflowerFields")  # room for the whole name


def test_roster_menu_shows_each_clans_top_town_hall(monkeypatch):
    from clashhero.services.emojis import EMOJIS

    monkeypatch.setattr(EMOJIS, "_by_name", {"th17": "<:th17:1234567890123456789>"})
    options = V.roster_options([clan(A, "Us", [17]), clan(B, "Them", [16])])
    assert [str(o.emoji) if o.emoji else None for o in options] == ["<:th17:1234567890123456789>", None]
