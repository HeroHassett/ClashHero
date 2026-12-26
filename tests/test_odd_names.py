"""Names in other alphabets, with hidden direction signs or with nothing to see: what comes after a
name in its line stays on its right, and a name that shows nothing is its tag."""

from datetime import UTC, datetime
from types import SimpleNamespace as NS

import discord
import pytest
from discord.utils import escape_markdown as md
from test_autoroles import ELDER, RoleCommands, Server
from test_log_panel import open_panel, server_bot
from test_roster_post import roster
from test_setup import NOTHING, remove_clan
from test_war import interaction_for

from clashhero import events as ev
from clashhero.cogs import _legend_embeds, _live_embeds, _roster_views, live, setup, summary
from clashhero.cogs import _log_embeds as E
from clashhero.cogs._info_embeds import membership_lines
from clashhero.cogs._war_embeds import remaining_embed, set_clan, war_choice_name, with_notice
from clashhero.cogs.accounts import link_list_lines
from clashhero.cogs.autoboards import recent_war_line
from clashhero.cogs.info import Info, clan_heading
from clashhero.cogs.logs import LogClan, log_list_embeds
from clashhero.cogs.war import War
from clashhero.utils import fmt
from clashhero.utils.resolve import (
    ResolveError,
    clan_autocomplete,
    clans_autocomplete,
    player_choice_label,
)
from clashhero.utils.seasons import Window

TAG = "#2PP0"
MARK = "\u200e"  # invisible: what follows a name written from right to left stays on its right
ODD = {
    "محمد": f"محمد{MARK}",
    "משה": f"משה{MARK}",
    "Bob\u202e": "Bob",  # the sign would turn the rest of the line around
    "\u3164": TAG,  # draws nothing
}
odd_names = pytest.mark.parametrize(("name", "shown"), ODD.items(), ids=["Arabic", "Hebrew", "sign", "blank"])


@pytest.mark.parametrize("name", ["Alice", "Zoë ✨ 小明", "Ｈ Ｉ", "𝕯𝖗𝖆𝖌𝖔𝖓", " Bob ", "👨‍👩‍👧‍👦", "٣"])
def test_a_name_stays_as_it_is(name):
    assert fmt.shown_name(name, TAG) == name


@pytest.mark.parametrize(
    ("name", "shown"),
    [
        *ODD.items(),
        ("\u2067\u202aBob\u202c\u2069", "Bob"),
        ("\u202eمحمد 7", f"محمد 7{MARK}"),
        ("\u2800\u2800", TAG),
        (" \u200b\u2060 ", TAG),
        ("\u202e", TAG),
        ("", TAG),
        (None, TAG),
    ],
)
def test_a_name_that_would_break_its_line(name, shown):
    assert fmt.shown_name(name, TAG) == shown


@odd_names
def test_a_name_with_its_tag(name, shown):
    who = TAG if shown == TAG else f"{shown} ({TAG})"
    assert fmt.name_and_tag(name, TAG) == fmt.name_and_tag(name, TAG, escape=False) == who
    assert fmt.bold_name_and_tag(name, TAG) == (f"`{TAG}`" if shown == TAG else f"**{shown}** `{TAG}`")


def test_a_name_with_signs_of_markdown():
    """An author line and a footer show them as they are."""
    assert fmt.name_and_tag("*Bob*", TAG) == f"\\*Bob\\* ({TAG})"
    assert fmt.name_and_tag("*Bob*", TAG, escape=False) == f"*Bob* ({TAG})"
    assert fmt.bold_name_and_tag("*Bob*", TAG) == f"**\\*Bob\\*** `{TAG}`"


def test_a_name_that_shows_nothing_in_a_table():
    assert fmt.shown_name("\u3164") == fmt.cell_text("\u3164") == fmt.cell_text("\u2800 ", 5) == fmt.MISSING


@odd_names
def test_member_posts(name, shown):
    title = TAG if shown == TAG else f"{shown} ({TAG})"
    assert E.player_embed(name, TAG, [], E.BLUE).title == title
    assert E.role_change_embed("Alpha", name, TAG, "member", "admin").title == title


@odd_names
def test_a_post_about_many_members(name, shown):
    e = E.name_change_embed(TAG, name, name, E.PlayerContext(16, None, 5000, brief=True))
    post = E.MemberPost(TAG, e, e, leave="somebody who left")
    [page] = E.crowd_embeds("name_change", [post], ("Alpha", "#C", None))
    E.write_new_clan(page, post.who, name, TAG, own_clan=True)
    who, was, went = page.description.split("\n")
    assert who == f"**[{TAG if shown == TAG else f'{shown} ({TAG})'}]({fmt.player_link(TAG)})**"
    assert was.startswith(f"was **{fmt.MISSING if shown == TAG else shown}** · ")
    clan = TAG if shown == TAG else f"{shown} ({TAG})"
    assert went == f"-# Joined {clan} · one of this server's clans"


@odd_names
def test_the_clan_a_member_joined_or_left(name, shown):
    clan, member = fmt.MISSING if shown == TAG else shown, NS(town_hall=16, trophies=5000, league=None)
    member.name, member.tag = "Alice", TAG
    assert E.member_join_embed(name, member, 48).footer.text == f"Joined {clan} [48/50]"
    assert E.member_leave_embed(name, member, 47).footer.text == f"Left {clan} [47/50]"


@odd_names
def test_the_clan_a_leaver_went_to(name, shown):
    """Without a name to show it's the tag, once."""
    left = E.with_new_clan(discord.Embed(), name, TAG)
    assert left.footer.text == "Joined " + (TAG if shown == TAG else f"{shown} ({TAG})")
    moved = E.clan_move_embed("Alice", "#A", "Alpha", name, TAG).description
    link = f"**[{md(shown)}]({fmt.clan_link(TAG)})**"
    assert moved == f"Left **Alpha** · now in {link}" + ("" if shown == TAG else f" `{TAG}`")


@odd_names
async def test_the_clan_over_its_pages(db, name, shown):
    row = {"clan_tag": TAG, "name": name, "badge_url": None, "alias": None, "category": None}
    message = {"guild_id": 1, "kind": "war_embed", "scope": TAG, "channel_id": 5, "message_id": 6}
    await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES (?, ?, 'x')", (TAG, name))
    await db.add_guild_clan(1, TAG)
    _, panel = await open_panel(server_bot(db))
    for page in (
        panel.response.last("send")["embed"],
        log_list_embeds([LogClan(TAG, name)], [], [])[0],
        setup.setup_list_embeds([row], NOTHING, [], None)[0],
        live.live_list_embeds([message], {TAG: row}, {}, None)[0],
        clan_heading(discord.Embed(), name, TAG, None),
        _roster_views.render_roster_embed(roster(clan_tag=TAG), [], [], name, discord.Color.blue()),
    ):
        assert page.author.name == (TAG if shown == TAG else f"{shown} ({TAG})")


@odd_names
async def test_the_clan_in_answers_and_lists(db, name, shown):
    clan = f"`{TAG}`" if shown == TAG else f"**{shown}** `{TAG}`"
    await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES (?, ?, 'x')", (TAG, name))
    await db.add_guild_clan(1, TAG)
    with pytest.raises(ResolveError) as refused:
        await RoleCommands(db, Server())("wars", clan=TAG)
    assert str(refused.value) == f"There was no war role for {clan}."
    assert await War(NS(db=db))._clan(TAG) == (f"`{TAG}`" if shown == TAG else f"**{md(shown)}**")
    row = {"clan_tag": TAG, "name": name, "alias": "main", "category": None}
    assert setup.alias_lines([row]) == [f"`main` → {clan}"]
    assert setup.category_lines([row])[-1] == f"• {clan}"
    assert await remove_clan(db, TAG) == f"✅ Unlinked {clan}."
    assert setup.clan_linked_text(name, TAG, has_logs=True) == f"Linked {clan} to this server."
    again = setup.clan_linked_text(name, TAG, before=True, has_logs=True)
    assert again == f"**{md(shown)}** is already linked to this server."


@odd_names
async def test_a_removed_clan_in_the_list_of_autoroles(db, name, shown):
    server = Server()
    run = RoleCommands(db, server)
    await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES (?, ?, 'x')", (TAG, name))
    await db.add_guild_clan(1, TAG)
    await run("clan-roles", clan=TAG, elder=server.roles[ELDER])
    await db.remove_guild_clan(1, TAG)
    await run("list")
    lines = [line for e in run.embeds for f in e.fields for line in (f.name, *f.value.split("\n"))]
    assert f"**{shown if shown == TAG else md(shown)}** (removed)" in lines
    choices = await run.cog._disable_clan_autocomplete(NS(client=NS(db=db), guild_id=1), "")
    who = TAG if shown == TAG else f"{shown} ({TAG})"
    assert [c.name for c in choices if c.value == TAG] == [f"{who} (removed)"]


@odd_names
def test_the_clan_in_the_footer_during_a_maintenance_break(name, shown):
    """Its line at the top has the notice then."""
    rest = "3 of 25 bases claimed"
    e = discord.Embed().set_author(name="Maintenance").set_footer(text=rest)
    assert set_clan(e, name, TAG, None).footer.text == f"{shown} · {rest}"
    e = with_notice(E.clan_author(discord.Embed().set_footer(text=rest), name, TAG, None), "Maintenance")
    assert e.footer.text == f"{fmt.MISSING if shown == TAG else shown} · {rest}"


@odd_names
def test_a_clan_somebody_was_in(name, shown):
    [line] = membership_lines(
        [{"kind": "join", "clan_name": name, "clan_tag": TAG, "occurred_at": "2026-12-25T10:00:00+00:00"}]
    )
    assert f" Joined **[{shown}]({fmt.clan_link(TAG)})** <t:" in line


@odd_names
def test_clan_games_post(name, shown):
    e = E.clan_games_progress_embed("Alpha", [E.GamesProgress(name, TAG, 400, 1200)])
    assert e.description == f"**+400** [{md(shown)}]({fmt.player_link(TAG)}) · 1,200/4,000"


@odd_names
def test_donation_post(name, shown):
    e = E.donations_embed(name, TAG, [E.Donation(name, 30, 0, tag=TAG)])
    assert e.description.endswith(f"**30** {md(shown)}")
    assert e.title == (TAG if shown == TAG else f"{shown} ({TAG})")


def test_an_attack_from_one_arabic_name_on_another():
    attack = {"is_opponent": 0, "stars": 3, "destruction": 100, "attacker_tag": TAG, "defender_tag": "#8QQ2"}
    e = E.war_attack_embed({}, {**attack, "attacker_pos": 5, "defender_pos": 7}, "محمد", "علي")
    line = e.description.split("\n")[0]
    assert f"**5.** [محمد{MARK}](" in line and f"**7.** [علي{MARK}](" in line


@odd_names
def test_the_opponent_in_the_war_posts(name, shown):
    war = {"clan_tag": "#C", "clan_name": "Alpha", "opponent_tag": TAG, "opponent_name": name}
    attack = {"is_opponent": 1, "stars": 3, "destruction": 100}
    for state in ("preparation", "inWar", "warEnded"):
        assert E.war_state_embed({**war, "clan_attacks": 1}, state).title == f"War vs {md(shown)}"
    result, hit = E.war_state_embed(war, "warEnded"), E.war_attack_embed(war, attack, "Ann", "Bob")
    assert [f.name for f in result.fields] == [f.name for f in hit.fields] == ["Alpha", md(shown)]
    for post in (hit, E.missed_attacks_embed(war, [], 2)):
        assert post.footer.text == f"vs {shown} · War"
    prepared = ev.CWLRoundPrepared(
        "#C", "2027-01", 2, "#W", datetime(2027, 1, 2, tzinfo=UTC), (), opponent_tag=TAG, opponent_name=name
    )
    post = E.cwl_prep_embed(prepared, clan_name="Alpha", clan_badge_url=None, added=[], removed=[])
    assert post.title == f"CWL round 2 vs {md(shown)}"


@odd_names
def test_our_clan_beside_its_stars(name, shown):
    war = {"clan_tag": TAG, "clan_name": name, "opponent_tag": "#D", "opponent_name": "Beta"}
    assert E.war_state_embed(war, "warEnded").fields[0].name == md(shown)


@odd_names
def test_link_list(name, shown):
    who = TAG if shown == TAG else f"{shown} ({TAG})"
    link = {"discord_user_id": 7, "verified": 0}
    lines = link_list_lines([{"player_tag": TAG, "name": name}], {TAG: link}, {7})
    assert lines[1] == f"{who} →\u00a0<@7>"


@odd_names
def test_war_remaining(name, shown):
    ours = NS(tag="#C", name="Alpha", members=[], attacks_used=0)
    war = NS(
        clan=ours,
        opponent=NS(tag="#D", name="ملوك", members=[]),
        state="inWar",
        start_time=None,
        end_time=None,
        attacks=[],
        team_size=15,
    )
    left = [({"tag": TAG, "name": name, "map_position": 3}, 2)]
    lines = remaining_embed(discord.Embed(), war, "#C", left, {TAG: 7}).description.split("\n")
    assert lines[0].startswith(f"War vs **ملوك{MARK}** · ends")
    assert lines[-1] == f"**3.** {md(shown)} <@7>"


@odd_names
def test_the_wars_to_pick_from(name, shown):
    war = {"opponent_name": name, "opponent_tag": TAG, "clan_name": name, "clan_tag": TAG}
    war |= {"war_type": "random", "state": "warEnded", "end_time": "2026-12-06T08:00:00+00:00"}
    assert war_choice_name(war, with_clan=True) == f"War vs {shown} · ended Dec 6 · {shown}"


@odd_names
async def test_the_war_history_of_somebody_with_two_accounts(db, name, shown):
    for tag in (TAG, "#8QQ2"):
        await db.link_player(tag, 5)
    cog, interaction, sent = interaction_for(db)
    interaction.user.display_name = name
    await War.history.callback(cog, interaction)
    shown = fmt.MISSING if shown == TAG else shown  # a Discord user has no tag
    assert sent[0]["embed"].title == f"{shown} (2 accounts)"


@odd_names
async def test_suggested_players_and_clans(db, name, shown):
    who = TAG if shown == TAG else f"{shown} ({TAG})"
    assert player_choice_label(name, None, TAG) == who
    await db.add_guild_clan(1, TAG)
    await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES (?, ?, 'x')", (TAG, name))
    typing = NS(client=NS(db=db), guild_id=1)
    assert [c.name for c in await clan_autocomplete(typing, "")] == [who]
    assert [c.name for c in await clans_autocomplete(typing, "")] == [who]


@odd_names
def test_summary_pages(name, shown):
    clan = fmt.MISSING if shown == TAG else shown  # a clan without a tag at hand
    war = {"opponent_name": name, "opponent_tag": TAG, "team_size": 15, "state": "preparation"}
    assert summary.war_block(name, war)[0] == f"**{clan}** vs **[{md(shown)}]({fmt.clan_link(TAG)})**"
    assert summary.wars_body([(name, None, False)]) == f"Not in war: **{clan}**"
    body = summary.cwl_status_body([(name, "Unranked", summary.CwlStatus(True, "3 won"))])
    assert body.endswith(f"**{clan}** · 3 won")
    best = summary.best_field("Donations", [{"player_tag": TAG, "name": name, "value": 30}])
    assert best[1] == f"`30` {md(shown)}"


@odd_names
def test_since_when_one_of_several_clans_is_counted(name, shown):
    week = Window("", datetime(2026, 12, 18, tzinfo=UTC), datetime(2026, 12, 26, tzinfo=UTC))
    since = {TAG: datetime(2026, 12, 23, tzinfo=UTC), "#8QQ2": datetime(2026, 11, 1, tzinfo=UTC)}
    [line] = _live_embeds.since_lines(week, since, {TAG: name})
    assert line == f"-# {md(shown)}: counted since {fmt.ts(since[TAG], 'D')}"


@odd_names
async def test_the_title_of_a_clans_activity(db, name, shown):
    """It's only there without the picture."""
    await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES (?, ?, 'x')", (TAG, name))
    assert await Info(NS(db=db, coc=None))._activity_title([TAG]) == f"Activity · {shown}"


@odd_names
def test_other_lines_with_a_number_after_a_name(name, shown):
    shown = fmt.MISSING if shown == TAG else shown
    assert _live_embeds.short_name(name) == _legend_embeds._esc(name) == _roster_views.md_name(name) == shown
    assert fmt.plain_name(name) == shown
    war = {"result": "win", "war_type": "random", "opponent_name": name, "clan_stars": 5, "opponent_stars": 3}
    line = recent_war_line({**war, "clan_destruction": 90, "opponent_destruction": 60}, name)
    assert line.endswith(f" · **{shown}** vs {shown}")


def test_a_long_arabic_name_that_is_cut_keeps_its_mark():
    long = "محمد العلي القديم الأول"
    assert _live_embeds.short_name(long, 8) == fmt.clip(long, 8) + MARK
