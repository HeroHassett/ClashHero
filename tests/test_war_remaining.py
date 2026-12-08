"""/war remaining: the attacks used and their stars, who's left (battle day only for pings), who
missed (the last war, or any stored war picked from a list), and the round menu during CWL."""

import re
from types import SimpleNamespace as NS

import coc as coc_lib
import discord
import pytest
from test_war_buttons import WarCoc, ids, regular_war

from clashhero.cogs import _war_views as V
from clashhero.cogs.war import War
from clashhero.repos import war as war_repo
from clashhero.utils.resolve import ResolveError


def cog_for(db, war):
    return War(NS(db=db, coc=WarCoc(war)))


async def store_war(
    db,
    *,
    clan="#2QQ",
    opp="Rivals",
    state="warEnded",
    war_type="random",
    rnd=None,
    prep="2026-12-01T08:00:00+00:00",
    members=(),
    attacks=(),
    seen=True,
    per=2,
):
    """A stored war: ``members`` (tag, name, th) in lineup order; ``attacks`` (attacker, stars).
    ``seen``: the bot saw every attack of ours (else the war log counts one more)."""
    ours = sum(1 for _ in attacks)
    await db.execute(
        "INSERT INTO wars (clan_tag, opponent_tag, opponent_name, war_type, cwl_round, state, team_size, "
        "attacks_per_member, preparation_start, start_time, end_time, clan_attacks, result, clan_name) "
        "VALUES (?, '#OPP', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Us')",
        (clan, opp, war_type, rnd, state, len(members), per, prep, prep, "2026-12-02T08:00:00+00:00",
         ours + (0 if seen else 1), "win" if state == "warEnded" else None),
    )  # fmt: skip
    war_id = (await db.fetchone("SELECT MAX(id) AS id FROM wars"))["id"]
    for i, (tag, name, th) in enumerate(members, 1):
        await db.execute(
            "INSERT INTO war_members (war_id, player_tag, name, town_hall, map_position, is_opponent) "
            "VALUES (?, ?, ?, ?, ?, 0)",
            (war_id, tag, name, th, i),
        )
    for order, (tag, stars) in enumerate(attacks, 1):
        await db.execute(
            "INSERT INTO war_attacks (war_id, attack_order, attacker_tag, defender_tag, stars, destruction, "
            "is_fresh, is_opponent, seen_at) VALUES (?, ?, ?, '#X', ?, 50, 1, 0, 's')",
            (war_id, order, tag, stars),
        )
    return war_id


LINEUP = (("#A", "Alice", 18), ("#B", "Bob", 17), ("#C", "Cy", 16))


async def test_remaining_counts_the_attacks_used_and_their_stars(db):
    _, e, _ = await cog_for(db, regular_war()).render_remaining(1, "#2QQ", mention=False)
    assert "**1**/4 attacks used" in e.description
    assert "**3** attacks left · **2** players" in e.description


async def test_remaining_in_preparation_lists_and_pings_nobody(db):
    await db.link_player("#B", 77)
    w = regular_war()
    w.state, w.attacks, w.opponent.attacks = "preparation", [], []
    pings, e, _ = await cog_for(db, w).render_remaining(1, "#2QQ", mention=True)
    assert pings == []
    assert "battle day starts" in e.description and "until battle day" in e.description
    assert "attack left" not in e.description and "Bob" not in e.description


async def test_remaining_after_the_war_ended_names_who_missed_and_pings_nobody(db):
    await db.link_player("#B", 77)
    w = regular_war()
    w.state = "warEnded"
    pings, e, _ = await cog_for(db, w).render_remaining(1, "#2QQ", mention=True)
    assert pings == []
    assert "ended" in e.description and "**2 attacks missed**" in e.description
    assert "left" not in e.description


async def test_missed_in_the_clans_last_ended_war(db):
    await db.add_guild_clan(1, "#2QQ")
    await store_war(db, prep="2026-11-20T08:00:00+00:00", members=LINEUP, attacks=[("#A", 3)], per=1)
    war_id = await store_war(
        db, opp="Latest", war_type="cwl", rnd=3, members=LINEUP, attacks=[("#A", 3), ("#B", 2)], per=1
    )
    await store_war(db, opp="Ongoing", state="inWar", prep="2026-12-03T08:00:00+00:00", members=LINEUP)
    assert (await war_repo.last_ended_war(db, "#2QQ"))["id"] == war_id
    e, view = await cog_for(db, None).render_stored(1, war_id)
    assert e.description.startswith("CWL round 3 vs **Latest** · ended")
    assert "**2**/3 attacks used" in e.description
    assert "**1 attack missed**" in e.description and "**3.**" in e.description and "Cy" in e.description
    assert "Alice" not in e.description and "Bob" not in e.description


async def test_a_stored_war_whose_attacks_werent_all_seen_names_nobody(db):
    await db.add_guild_clan(1, "#2QQ")
    war_id = await store_war(db, members=LINEUP, attacks=[("#A", 3)], seen=False)
    e, _ = await cog_for(db, None).render_stored(1, war_id)
    assert "didn't see every attack" in e.description and "Bob" not in e.description


async def test_no_ended_war_stored_yet(db):
    with pytest.raises(ResolveError, match="No ended war"):
        await cog_for(db, None).render_last_missed(1, "#2QQ")


async def test_recent_wars_for_the_war_option(db):
    old = await store_war(db, opp="Old", prep="2026-11-20T08:00:00+00:00", members=LINEUP)
    new = await store_war(db, opp="New", war_type="cwl", rnd=2, members=LINEUP)
    await store_war(db, clan="#OTHER", opp="Elsewhere", members=LINEUP)
    rows = await war_repo.recent_wars(db, ["#2QQ"])
    assert [r["id"] for r in rows] == [new, old]


# ------------------------------------------------------------------ the war option's list


def test_war_choice_names_say_which_war():
    from clashhero.cogs._war_embeds import war_choice_name

    row = {"war_type": "cwl", "cwl_round": 3, "opponent_name": "Rivals", "state": "warEnded",
           "end_time": "2026-12-06T08:00:00+00:00", "clan_name": "Pineapple"}  # fmt: skip
    assert war_choice_name(row) == "CWL round 3 vs Rivals · ended Dec 6"
    assert war_choice_name(row, with_clan=True) == "CWL round 3 vs Rivals · ended Dec 6 · Pineapple"
    live = {**row, "war_type": "random", "state": "inWar", "opponent_name": "R" * 120}
    name = war_choice_name(live)
    assert name.startswith("War vs RRR") and name.endswith("· on now") and len(name) <= 100


async def test_war_autocomplete_offers_the_picked_clans_wars(db):
    from clashhero.cogs.war import war_autocomplete

    await db.add_guild_clan(1, "#2QQ")
    await store_war(db, opp="Old", prep="2026-11-20T08:00:00+00:00", members=LINEUP)
    new = await store_war(db, opp="New", war_type="cwl", rnd=2, members=LINEUP)
    await store_war(db, clan="#OTHER", opp="Elsewhere", members=LINEUP)
    interaction = NS(client=NS(db=db), guild_id=1, namespace=NS(clan="#2QQ"))
    choices = await war_autocomplete(interaction, "")
    assert [c.name.split(" · ")[0] for c in choices] == ["CWL round 2 vs New", "War vs Old"]
    assert choices[0].value == str(new)
    assert [c.name for c in await war_autocomplete(interaction, "old")] == [choices[1].name]
    interaction.namespace = NS(clan=None)  # no clan picked: the server's clans
    assert len(await war_autocomplete(interaction, "")) == 2


# ------------------------------------------------------------------ player / user


def account(tag, name, th, clan=None):
    return NS(tag=tag, name=name, town_hall=th, clan=NS(tag=clan, name=f"Clan{clan}") if clan else None)


class AccountsCoc:
    def __init__(self, players, wars):
        self.players, self.wars = players, wars

    async def get_player(self, tag):
        import coc as coc_lib

        if tag not in self.players:
            raise coc_lib.NotFound(404, "notFound")
        return self.players[tag]

    async def get_current_war(self, tag):
        w = self.wars.get(tag)
        if isinstance(w, Exception):
            raise w
        return w


async def test_attacks_left_for_a_users_accounts_wherever_they_are(db):
    import coc as coc_lib
    from test_war_buttons import make_war

    regular = regular_war()  # clan #2QQ: Alice (#A) 1 of 2 left, Bob (#B) 2 left
    cwl = make_war(ours="#CWL", attacks=[("#A2", "#X", 3)])  # Alice2 attacked; #ZZ isn't in this round
    cwl.opponent.members[0].tag, cwl.opponent.members[0].name = "#A2", "Alice2"  # our side
    players = {
        "#A": account("#A", "Alice", 18, "#2QQ"),
        "#A2": account("#A2", "Alice2", 17, "#CWL"),
        "#ZZ": account("#ZZ", "Zed", 16, "#CWL"),
        "#P": account("#P", "Pat", 15, "#PRIV"),
        "#N": account("#N", "Nomad", 14),
    }
    wars = {"#2QQ": regular, "#CWL": cwl, "#PRIV": coc_lib.PrivateWarLog(403, "private")}
    cog = War(NS(db=db, coc=AccountsCoc(players, wars)))
    e, view = await cog.render_accounts(1, ["#A", "#A2", "#ZZ", "#P", "#N", "#GONE"], user_id=77)
    text = e.description
    assert "<@77>" in text.split("\n")[0]
    assert "**1** attack left across **1** account" in text
    left = text.split("**Attacks left**")[1].split("\n\n")[0]
    assert "Alice" in left and "War vs **Them**" in left and "Clan#2QQ" in left
    used = text.split("**All attacks used**")[1].split("\n\n")[0]
    assert "Alice2" in used
    out = text.split("**Not attacking**")[1]
    for bit in ("Zed", "not in this war's lineup", "Pat", "war log is private", "Nomad", "not in a clan",
                "#GONE", "couldn't be found"):  # fmt: skip
        assert bit in out
    assert ids(view) == ["wv:acct:u:77"]


async def test_attacks_left_for_one_account_and_its_refresh(db):
    w = regular_war()
    w.opponent.members[0].tag = w.attacks[0].attacker_tag = "#2Y"  # Alice, with a real tag
    players = {"#2Y": account("#2Y", "Alice", 18, "#2QQ")}
    cog = War(NS(db=db, coc=AccountsCoc(players, {"#2QQ": w})))
    e, view = await cog.render_accounts(1, ["#2Y"])
    assert "**1** attack left" in e.description
    assert ids(view) == ["wv:acct:p:2Y"]
    [button] = view.children
    assert re.fullmatch(button.__discord_ui_compiled_template__, "wv:acct:p:2Y")


# ------------------------------------------------------------------ buttons and the round menu


async def test_remaining_buttons_under_a_regular_war(db):
    cog = cog_for(db, regular_war())
    _, _, view = await cog.render_remaining(1, "#2QQ", mention=False)
    assert ids(view) == ["wv:left:2QQ", "wv:atk:2QQ"]  # not a server clan: no season to look back on
    await db.add_guild_clan(1, "#2QQ")
    _, _, view = await cog.render_remaining(1, "#2QQ", mention=False)
    assert ids(view) == ["wv:left:2QQ", "wv:atk:2QQ", "wv:miss:2QQ"]
    assert [c.item.label for c in view.children[1:]] == ["Attacks", "Missed this season"]


def cwl_war_cog(db):
    import asyncio

    from test_war_buttons import LeagueCoc

    from clashhero.cogs.cwl import CWL

    coc = LeagueCoc()
    coc.get_current_war = lambda tag: asyncio.sleep(0, coc.wars["#W3"])  # round 2, on battle day
    bot = NS(db=db, coc=coc)
    cogs = {"CWL": CWL(bot)}
    bot.get_cog = cogs.get
    cogs["War"] = War(bot)
    return cogs["War"]


async def test_remaining_during_cwl_names_the_round_and_offers_the_others(db):
    await db.add_guild_clan(1, "#2QQ")
    cog = cwl_war_cog(db)
    _, e, view = await cog.render_remaining(1, "#2QQ", mention=False)
    assert e.description.startswith("CWL round 2 vs **Them#W3** · ends")
    assert ids(view) == ["wv:left:2QQ", "cs:round:2QQ:2612:2", "wv:miss:2QQ:c", "wv:lr:2QQ:2612"]
    menu = view.children[-1].item
    assert [(o.value, o.default) for o in menu.options] == [("1", False), ("2", True), ("3", False)]
    _, e, view = await cog.render_remaining(1, "#2QQ", mention=True, round_no=1, season="2026-12")
    assert e.title == "Missed attacks" and "CWL round 1 vs **Them#W1** · ended" in e.description
    assert "**1 attack missed**" in e.description
    assert ids(view)[:2] == ["wv:left:2QQ:2612:1", "cs:round:2QQ:2612:1"]
    _, e, view = await cog.render_remaining(1, "#2QQ", mention=False, round_no=3, season="2026-12")
    assert "battle day starts" in e.description and ids(view)[1] == "wv:miss:2QQ:c"  # no attacks yet


def test_remaining_ids_round_trip():
    for custom_id, want in (
        ("wv:left:2QQ", ("#2QQ", False, None, None)),
        ("wv:left:2QQ:m", ("#2QQ", True, None, None)),
        ("wv:left:2QQ:2612:3", ("#2QQ", False, "2026-12", 3)),
    ):
        m = re.fullmatch(V.REMAINING_TEMPLATE, custom_id)
        season = V.season_from_id(m["season"]) if m["season"] else None
        round_no = int(m["round"]) if m["round"] else None
        b = V.RemainingRefreshButton(m["tag"], mention=bool(m["mention"]), season=season, round_no=round_no)
        assert (b.tag, b.mention, b.season, b.round_no) == want and b.item.custom_id == custom_id
    for custom_id in ("wv:atk:2QQ", "wv:miss:2QQ", "wv:miss:2QQ:c", "wv:lr:2QQ:2612"):
        assert any(
            re.fullmatch(t, custom_id)
            for t in (V.WAR_ATTACKS_TEMPLATE, V.MISSED_TEMPLATE, V.REMAINING_ROUND_TEMPLATE)
        )


async def test_the_round_menu_shows_the_picked_round(db):
    from test_war_buttons import click

    cog = cwl_war_cog(db)
    _, _, view = await cog.render_remaining(1, "#2QQ", mention=False)
    menu = view.children[-1]
    interaction, edited, _, _ = click(5, runner=5)
    interaction.client, interaction.guild_id, interaction.data = cog.bot, 1, {"values": ["1"]}
    await menu.callback(interaction)
    [edit] = edited
    assert "CWL round 1" in edit["embed"].description and edit["allowed_mentions"].users is False


async def test_missed_this_season_opens_the_season_privately(db):
    """Outside CWL: this season's missed war attacks for the clan; during CWL: its CWL season."""
    from test_war_buttons import click

    from clashhero.cogs.summary import Summary

    await db.add_guild_clan(1, "#2QQ")
    war_id = await store_war(db, members=LINEUP, attacks=[("#A", 3)], per=1)
    cog = cog_for(db, None)
    e, view = await cog.render_stored(1, war_id)
    assert ids(view) == ["wv:miss:2QQ"]
    summary = Summary(cog.bot)
    seen = []

    async def season_page(interaction, page, tag, season):
        seen.append((page, tag, season))
        return e, discord.ui.View()

    cogs = {"War": cog, "Summary": summary}
    cog.bot.get_cog = cogs.get
    interaction, edited, sent, deferred = click(9, runner=5)
    interaction.client, interaction.guild_id = cog.bot, 1
    await view.children[0].callback(interaction)
    [private] = sent
    assert private["ephemeral"] and "Missed attacks" in private["embed"].title
    cwl_button = V.SeasonMissedButton("#2QQ", cwl=True)
    import clashhero.cogs._war_views as views

    original = views._season_page
    views._season_page = season_page
    try:
        await cwl_button.callback(interaction)
    finally:
        views._season_page = original
    assert seen == [("attacks", "#2QQ", None)] and len(sent) == 2


async def test_during_cwl_the_live_round_shows_even_when_its_league_war_cant_be_read(db):
    """The round on battle day comes from the clan's current war: a failed read of that round's
    league war mustn't show the round before it (ended: "Missed attacks", and no pings)."""
    cog = cwl_war_cog(db)
    cog.bot.coc.war_errors["#W3"] = coc_lib.GatewayError(504, "gateway")
    _, e, _ = await cog.render_remaining(1, "#2QQ", mention=False)
    assert e.title == "Remaining attacks" and e.description.startswith("CWL round 2 vs **Them#W3**")


async def test_the_war_option_only_reads_this_servers_wars(db):
    war_id = await store_war(db, clan="#OTHER", members=LINEUP)
    with pytest.raises(ResolveError, match="isn't one of this server's"):
        await cog_for(db, None).render_stored(1, war_id)


async def test_remaining_under_maintenance_shows_the_notice_once(db):
    from datetime import UTC, datetime

    cog = cog_for(db, regular_war())
    cog.bot.collector = NS(in_maintenance=True, maintenance_since=datetime(2026, 12, 8, 12, tzinfo=UTC))
    _, e, _ = await cog.render_remaining(1, "#2QQ", mention=False)
    assert "maintenance" in e.author.name and "maintenance" not in (e.footer.text or "")
