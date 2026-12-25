"""The Attacks page of a war or CWL round (our attacks in map order, who's still to attack, the
star counts), and who's still to attack this round on /cwl attacks."""

import re
from datetime import UTC, datetime
from types import SimpleNamespace as NS

import discord
import pytest
from test_cwl import A, add_cwl_season, fake_interaction
from test_war_buttons import LeagueCoc, WarCoc, code_blocks, ids

from clashhero.cogs import _war_views as V
from clashhero.cogs import cwl as cwl_mod
from clashhero.cogs._war_embeds import attacks_embed
from clashhero.cogs.cwl import CWL
from clashhero.repos import war as war_repo
from clashhero.services.emojis import EMOJIS

END = datetime(2030, 1, 6, 9, tzinfo=UTC)  # a round still on, whenever the tests run
COLOR = discord.Color.blue()


def member(tag, name, th, pos):
    return NS(tag=tag, name=name, town_hall=th, map_position=pos)


def attack(attacker, defender, stars, destruction, order):
    return NS(attacker_tag=attacker, defender_tag=defender, stars=stars, destruction=destruction, order=order)


def round_war(state="inWar", attacks=None, *, per=1, cwl=True):
    us = NS(
        tag="#2QQ",
        name="Us",
        badge=None,
        members=[member("#A", "Alice", 19, 1), member("#B", "Bob", 18, 2), member("#C", "Cid", 17, 3)],
    )
    them = NS(
        tag="#2RR",
        name="Them",
        badge=None,
        members=[member("#X", "Xeno", 19, 1), member("#Y", "Yan", 19, 2), member("#Z", "Zed", 18, 3)],
    )
    if attacks is None:
        attacks = [
            attack("#B", "#Y", 2, 88.4, 1),
            attack("#X", "#A", 1, 50.0, 2),  # theirs: not on our page
            attack("#A", "#X", 3, 100.0, 3),
        ]
    return NS(
        state=state,
        clan=them,  # the API may list either clan first
        opponent=us,
        team_size=3,
        attacks_per_member=per,
        is_cwl=cwl,
        start_time=NS(time=END),
        end_time=NS(time=END),
        attacks=attacks,
    )


def below_the_table(e):
    return e.description.rsplit("\n```", 1)[-1].split("\n")[1:]


def test_attacks_page_lists_our_attacks_by_map_position():
    e = attacks_embed(round_war(), "#2QQ", COLOR, label="CWL round 2")
    assert e.title == "CWL round 2 attacks vs Them"
    assert e.author.name == "Us"
    head = e.description.split("\n```")[0].split("\n")
    assert head == [
        f"**Battle day** · ends <t:{int(END.timestamp())}:R>",
        "⚔️ **2**/3 attacks used",
        "★★★ **1** · ★★☆ **1**",
    ]
    [table] = code_blocks(e.description)
    assert [r.split() for r in table] == [
        ["#", "★", "DEST", "BASE", "NAME"],
        ["1", "★★★", "100%", "1", "Alice"],
        ["2", "★★☆", "88%", "2", "Bob"],
    ]
    assert below_the_table(e) == ["", "**Still to attack (1)**", "**3.** TH17 Cid"]
    assert e.footer.text == "BASE = the enemy base attacked (its map position)"


def test_an_ended_war_lists_who_missed():
    e = attacks_embed(round_war("warEnded"), "#2QQ", COLOR)
    assert e.title == "CWL attacks vs Them"
    assert e.description.startswith(f"**Ended** <t:{int(END.timestamp())}:R>\n")
    assert below_the_table(e) == ["", "**Missed (1)**", "**3.** TH17 Cid"]


def test_everyone_attacked():
    done = [attack("#A", "#X", 3, 100, 1), attack("#B", "#Y", 3, 100, 2), attack("#C", "#Z", 0, 30, 3)]
    e = attacks_embed(round_war(attacks=done), "#2QQ", COLOR)
    assert "⚔️ **3**/3 attacks used\n★★★ **2** · ☆☆☆ **1**\n" in e.description
    assert "✅ Everyone has attacked." in e.description and below_the_table(e) == []
    ended = attacks_embed(round_war("warEnded", attacks=done), "#2QQ", COLOR)
    assert "✅ No missed attacks." in ended.description


def test_two_attacks_a_member_in_a_regular_war():
    attacks = [attack("#A", "#X", 3, 100, 1), attack("#A", "#Y", 2, 90, 2)]
    e = attacks_embed(round_war(attacks=attacks, per=2, cwl=False), "#2QQ", COLOR)
    assert e.title == "War attacks vs Them"
    assert "⚔️ **2**/6 attacks used" in e.description
    assert [r.split()[-1] for r in code_blocks(e.description)[0][1:]] == ["Alice", "Alice"]
    assert below_the_table(e) == ["", "**2 attacks left (2)**", "**2.** TH18 Bob", "**3.** TH17 Cid"]


def test_who_has_the_most_attacks_left_stands_first():
    attacks = [attack("#A", "#X", 3, 100, 1), attack("#C", "#Y", 2, 90, 2)]
    e = attacks_embed(round_war(attacks=attacks, per=2, cwl=False), "#2QQ", COLOR)
    assert below_the_table(e) == [
        "",
        "**2 attacks left (1)**",
        "**2.** TH18 Bob",
        "",
        "**1 attack left (2)**",
        "**1.** TH19 Alice",
        "**3.** TH17 Cid",
    ]


def test_an_ended_regular_war_says_how_many_each_missed():
    attacks = [attack("#A", "#X", 3, 100, 1)]
    e = attacks_embed(round_war("warEnded", attacks=attacks, per=2, cwl=False), "#2QQ", COLOR)
    assert below_the_table(e) == [
        "",
        "**2 attacks missed (2)**",
        "**2.** TH18 Bob",
        "**3.** TH17 Cid",
        "",
        "**1 attack missed (1)**",
        "**1.** TH19 Alice",
    ]


def test_preparation_has_no_attacks_yet():
    e = attacks_embed(round_war("preparation", attacks=[]), "#2QQ", COLOR)
    assert (
        e.description
        == f"**Preparation day** · battle day starts <t:{int(END.timestamp())}:R>\nNo attacks yet."
    )
    assert not e.fields and "```" not in e.description


def test_fifty_a_side_with_two_attacks_each_fits():
    us = [member(f"#U{i}", f"A long player name {i}", 17, i) for i in range(1, 51)]
    them = [member(f"#T{i}", f"Enemy {i}", 17, i) for i in range(1, 51)]
    attacks = [attack(m.tag, them[i % 50].tag, 2, 75.5, n) for n, (i, m) in enumerate(enumerate(us * 2))]
    w = round_war(attacks=attacks, per=2, cwl=False)
    w.opponent.members, w.clan.members, w.team_size = us, them, 50
    e = attacks_embed(w, "#2QQ", COLOR)
    assert len(e.description) <= 4096 and len(e) <= 6000
    assert e.description.rstrip().endswith("more")  # rows that don't fit are counted, not cut off


@pytest.mark.parametrize("state", ["inWar", "warEnded"])
@pytest.mark.parametrize(("size", "per"), [(50, 2), (45, 2), (30, 1)])
def test_everyone_who_is_left_is_named_at_every_stage_of_a_big_war(monkeypatch, size, per, state):
    """With the longest names the game allows, icons, and a note behind each: none is cut off, and there's
    room left for a notice about the API."""
    names = ("th17", "ui_star_new", "ui_star_empty")
    monkeypatch.setattr(EMOJIS, "_by_name", {n: f"<:{n}:{10**18}>" for n in names})
    us = [member(f"#U{i}", f"{'W' * 13}{i:02}", 17, i) for i in range(1, size + 1)]
    them = [member(f"#T{i}", f"Enemy {i}", 17, i) for i in range(1, size + 1)]
    for made in range(size * per):
        attacks = [attack(us[n % size].tag, them[n % size].tag, n % 4, 75.5, n) for n in range(made)]
        w = round_war(state, attacks=attacks, per=per, cwl=per == 1)
        w.opponent.members, w.clan.members, w.team_size = us, them, size
        e = attacks_embed(w, "#2QQ", COLOR, outside={m.tag for m in us})
        parts = [e.description, *(f.value for f in e.fields)]
        listed = re.findall(r"^\*\*(\d+)\.\*\*", "\n".join(parts), re.M)
        left = [i for i in range(1, size + 1) if sum(n % size == i - 1 for n in range(made)) < per]
        assert sorted(map(int, listed)) == left, made
        assert len(e.description) <= 4096 and len(e) <= 5850, made
        assert not any(part.endswith("**") for part in parts), made  # a heading without its names


# ------------------------------------------------------------------ the page buttons


def test_the_views_have_an_attacks_button():
    assert ids(V.war_page_view("attacks", "#2PP")) == [
        "wv:overview:2PP",
        "wv:lineup:2PP",
        "wv:matchup:2PP",
        "wv:attacks:2PP",
        "wv:attacks:2PP:r",
    ]
    view = V.cwl_page_view("attacks", "#2PP", "2026-12", 2, [])
    assert [c.item.label for c in view.children[:4]] == ["Overview", "Lineup", "Matchup", "Attacks"]
    assert view.children[3].item.disabled  # the page shown
    assert re.fullmatch(V.CWL_PAGE_TEMPLATE, "cv:attacks:2PP:2612:2")


@pytest.fixture
def cwl_cog(db, monkeypatch):
    monkeypatch.setattr(V, "HEROES", V.HeroTotals())
    return CWL(NS(db=db, coc=LeagueCoc()))


async def test_cwl_attacks_page_opens_on_the_battle_day(cwl_cog):
    e, view = await cwl_cog.render_page(1, "#2QQ", "attacks")
    assert e.title == "CWL round 2 attacks vs Them#W3"  # not round 3, still in preparation
    assert ids(view)[3] == "cv:attacks:2QQ:2612:2"
    e, _ = await cwl_cog.render_page(1, "#2QQ", "attacks", 3)
    assert "No attacks yet." in e.description


async def test_the_attacks_button_from_a_round_in_preparation_opens_the_battle_day(cwl_cog):
    e, view = await cwl_cog.render_page(1, "#2QQ", "lineup")
    assert e.title == "CWL round 3 lineup vs Them#W5"  # the lineup opens on the round in preparation
    assert ids(view)[:4] == [
        "cv:overview:2QQ:2612:3",
        "cv:lineup:2QQ:2612:3",
        "cv:matchup:2QQ:2612:3",
        "cv:attacks:2QQ:2612:2",  # its attacks: the round on its battle day
    ]
    match = re.fullmatch(V.CWL_PAGE_TEMPLATE, ids(view)[3])
    button = await V.CwlPageButton.from_custom_id(None, None, match)
    e, _ = await cwl_cog.render_page(1, button.tag, button.page, button.round_no, season=button.season)
    assert e.title == "CWL round 2 attacks vs Them#W3"


async def test_before_any_battle_the_attacks_button_stays_on_the_round(cwl_cog):
    coc = cwl_cog.coc
    coc.group.rounds = [["#W5", "#W6"]]  # only a round in preparation so far
    _, view = await cwl_cog.render_page(1, "#2QQ", "lineup")
    assert ids(view)[3] == "cv:attacks:2QQ:2612:1"


async def test_war_attacks_page(db):
    from clashhero.cogs.war import War

    cog = War(NS(db=db, coc=WarCoc(round_war(cwl=False, per=2))))
    e, view = await cog.render_page(1, "#2QQ", "attacks")
    assert e.title == "War attacks vs Them"
    assert ids(view)[-1] == "wv:attacks:2QQ:r"


# ------------------------------------------------------------------ /cwl attacks: still to attack


async def add_battle_day(db, *, attacked=("#2PQ",)):
    """Round 3 of November 2026 on its battle day: Pat (1) and Sam (2) in the lineup."""
    w = await db.execute(
        "INSERT INTO wars (clan_tag, opponent_tag, opponent_name, war_type, cwl_season, cwl_round, "
        "state, team_size, attacks_per_member, preparation_start, end_time) "
        "VALUES (?, '#2YY', 'Opp', 'cwl', '2026-11', 3, 'inWar', 2, 1, '2026-11-03T00:00:00+00:00', ?)",
        (A, END.isoformat()),
    )
    await db.execute(
        "INSERT INTO war_members (war_id, player_tag, name, town_hall, map_position, is_opponent) "
        "VALUES (?, '#2PQ', 'Pat', 17, 1, 0), (?, '#2PR', 'Sam', 16, 2, 0), (?, '#2EE', 'Enemy', 17, 1, 1)",
        (w, w, w),
    )
    for n, tag in enumerate(attacked, 1):
        await db.execute(
            "INSERT INTO war_attacks (war_id, attack_order, attacker_tag, defender_tag, stars, "
            "destruction, is_fresh, new_stars, attacker_th, defender_th, is_opponent, seen_at) "
            "VALUES (?, ?, ?, '#2EE', 2, 80.0, 1, 2, 17, 17, 0, 'x')",
            (w, n, tag),
        )


async def test_round_in_battle_numbers_players_as_the_attacks_page_does(db):
    await add_cwl_season(db)
    await add_battle_day(db)
    await db.execute(
        "UPDATE war_members SET map_position = map_position + 3 WHERE player_tag IN ('#2PQ', '#2PR')"
    )
    battle = await war_repo.cwl_round_in_battle(db, A, "2026-11")
    assert [(m["map_position"], m["name"]) for m, _ in battle.left] == [(2, "Sam")]  # 2nd in the lineup


async def test_round_in_battle_skips_a_stale_round_and_needs_a_lineup(db):
    await add_cwl_season(db)
    await add_battle_day(db)
    await db.execute(  # round 4, newer, but stored as on long after its end
        "INSERT INTO wars (clan_tag, opponent_tag, war_type, cwl_season, cwl_round, state, team_size, "
        "attacks_per_member, preparation_start, end_time) "
        "VALUES (?, '#2LL', 'cwl', '2026-11', 4, 'inWar', 2, 1, "
        "'2026-11-04T00:00:00+00:00', '2026-11-05T00:00:00+00:00')",
        (A,),
    )
    assert (await war_repo.cwl_round_in_battle(db, A, "2026-11")).round_no == 3
    await db.execute("DELETE FROM war_members WHERE player_tag IN ('#2PQ', '#2PR') AND war_id IN "
                     "(SELECT id FROM wars WHERE cwl_round = 3)")  # fmt: skip
    assert await war_repo.cwl_round_in_battle(db, A, "2026-11") is None  # not "everyone has attacked"


def test_the_still_to_attack_line_leaves_the_table_room():
    from clashhero.cogs._war_embeds import cwl_stat_page, still_to_attack_line
    from clashhero.repos.war import CWLMemberStats

    rows = [
        CWLMemberStats(f"#P{i}", f"A very long member name {i}", 17, rounds=7, attacks=7) for i in range(150)
    ]
    left = [
        ({"tag": f"#P{i}", "map_position": i, "name": "A *very* long_member_name__"}, 1) for i in range(1, 16)
    ]
    note = still_to_attack_line(3, END.isoformat(), left, outside={r.tag for r in rows})
    description, _ = cwl_stat_page(rows, "attacks", note=note)
    assert len(description) <= 4096 and description.endswith("more")


async def test_round_in_battle_lists_who_is_still_to_attack(db):
    await add_cwl_season(db)
    assert await war_repo.cwl_round_in_battle(db, A, "2026-11") is None  # rounds 1 and 2 ended
    await add_battle_day(db)
    battle = await war_repo.cwl_round_in_battle(db, A, "2026-11")
    assert (battle.round_no, battle.end_time) == (3, END.isoformat())
    assert [(m["map_position"], m["name"], left) for m, left in battle.left] == [(2, "Sam", 1)]


async def test_cwl_attacks_says_who_is_still_to_attack_this_round(db, monkeypatch):
    monkeypatch.setattr(cwl_mod, "cwl_season_id", lambda: "2026-11")
    await add_cwl_season(db)
    await add_battle_day(db)
    cog = CWL(fake_interaction(db).client)
    e, view = await cog.render_season_page(1, A, "attacks", "2026-11")
    line = e.description.split("\n")[1]
    assert line == f"⏱️ **Round 3** ends <t:{int(END.timestamp())}:R> · still to attack: **2.** Sam"
    assert ids(view)[:2] == ["cs:r:attacks:2PP:2611", "cs:round:2PP:2611:3"]
    assert view.children[1].item.label == "Round 3 attacks"
    stars, _ = await cog.render_season_page(1, A, "stars", "2026-11")
    assert "still to attack" not in stars.description  # the attacks page only


async def test_cwl_attacks_says_who_of_them_is_outside_the_clan(db, monkeypatch):
    monkeypatch.setattr(cwl_mod, "cwl_season_id", lambda: "2026-11")
    await add_cwl_season(db)
    await add_battle_day(db, attacked=())
    await db.executemany(
        "INSERT INTO players (player_tag, name, clan_tag, updated_at) VALUES (?, ?, ?, 'x')",
        [("#2PQ", "Pat", None), ("#2PR", "Sam", A)],
    )
    cog = CWL(fake_interaction(db).client)
    e, _ = await cog.render_season_page(1, A, "attacks", "2026-11")
    assert e.description.split("\n")[1].endswith(
        " · still to attack: **1.** Pat (outside the clan), **2.** Sam"
    )


async def test_cwl_attacks_when_everyone_has_attacked_this_round(db, monkeypatch):
    monkeypatch.setattr(cwl_mod, "cwl_season_id", lambda: "2026-11")
    await add_cwl_season(db)
    await add_battle_day(db, attacked=("#2PQ", "#2PR"))
    cog = CWL(fake_interaction(db).client)
    e, _ = await cog.render_season_page(1, A, "attacks", "2026-11")
    assert e.description.split("\n")[1] == (
        f"⏱️ **Round 3** ends <t:{int(END.timestamp())}:R> · everyone has attacked"
    )


def test_a_long_still_to_attack_list_is_cut_short():
    from clashhero.cogs._war_embeds import still_to_attack_line

    left = [({"map_position": i, "name": f"P{i}"}, 1) for i in range(1, 16)]
    line = still_to_attack_line(3, END.isoformat(), left)
    assert line.endswith("**10.** P10 and 5 more")


async def test_a_round_stored_as_on_after_its_end_is_left_out(db):
    from datetime import timedelta

    await add_cwl_season(db)
    await add_battle_day(db)
    assert await war_repo.cwl_round_in_battle(db, A, "2026-11", now=END + timedelta(minutes=1)) is None


async def test_the_round_button_opens_a_private_copy_and_keeps_the_table(db):
    from test_war_buttons import click

    shown = []

    class Cog:
        async def render_page(self, guild_id, tag, page, round_no=None, *, season=None):
            shown.append((tag, page, round_no, season))
            return discord.Embed(title=page), discord.ui.View()

    interaction, edited, sent, _ = click(5, runner=5)  # the person who ran /cwl attacks
    interaction.client, interaction.guild_id = NS(get_cog=lambda name: Cog()), 1
    match = re.fullmatch(V.ROUND_ATTACKS_TEMPLATE, "cs:round:2PP:2611:3")
    button = await V.RoundAttacksButton.from_custom_id(interaction, None, match)
    await button.callback(interaction)
    assert shown == [(A, "attacks", 3, "2026-11")]
    assert edited == [] and sent[0]["ephemeral"] is True
