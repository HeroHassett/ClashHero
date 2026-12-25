"""Names in other alphabets, with hidden direction signs or with nothing to see: what comes after a
name in its line stays on its right, and a name that shows nothing is its tag."""

from types import SimpleNamespace as NS

import discord
import pytest
from discord.utils import escape_markdown as md

from clashhero.cogs import _legend_embeds, _live_embeds, _roster_views, reminders, summary
from clashhero.cogs import _log_embeds as E
from clashhero.cogs._war_embeds import remaining_embed
from clashhero.cogs.accounts import link_list_lines
from clashhero.cogs.autoboards import recent_war_line
from clashhero.utils import fmt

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
    assert went == f"-# Joined {shown} ({TAG}) · one of this server's clans"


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
def test_link_list(name, shown):
    who = TAG if shown == TAG else f"{shown} ({TAG})"
    link = {"discord_user_id": 7, "verified": 0}
    assert link_list_lines([{"player_tag": TAG, "name": name}], {TAG: link})[1] == f"{who} →\u00a0<@7>"


@odd_names
def test_war_remaining(name, shown):
    ours = NS(tag="#C", name="Alpha", members=[], attacks_used=0)
    war = NS(
        clan=ours,
        opponent=NS(tag="#D", name="ملوك", members=[]),
        state="inWar",
        end_time=None,
        attacks=[],
        team_size=15,
    )
    left = [({"tag": TAG, "name": name, "map_position": 3}, 2)]
    lines = remaining_embed(discord.Embed(), war, "#C", left, {TAG: 7}).description.split("\n")
    assert lines[0].startswith(f"War vs **ملوك{MARK}** · ends")
    assert lines[-1] == f"**3.** {md(shown)} <@7>"


@odd_names
def test_summary_pages(name, shown):
    clan = fmt.MISSING if shown == TAG else shown  # a clan without a tag at hand
    war = {"opponent_name": name, "opponent_tag": TAG, "team_size": 15, "state": "preparation"}
    assert summary.war_block(name, war)[0] == f"**{clan}** vs **[{md(shown)}]({fmt.clan_link(TAG)})**"
    assert summary.war_block(name, None) == [f"**{clan}** · not in war"]
    body = summary.cwl_status_body([(name, "Unranked", True, "Round 2 battle day")])
    assert body.endswith(f"**{clan}** · Round 2 battle day")
    assert summary.best_field("Donations", [{"name": name, "value": 30}])[1].endswith(f"` {clan}")


@odd_names
def test_other_lines_with_a_number_after_a_name(name, shown):
    shown = fmt.MISSING if shown == TAG else shown
    assert _live_embeds.short_name(name) == _legend_embeds._esc(name) == _roster_views.md_name(name) == shown
    assert reminders._plain(name) == shown
    war = {"result": "win", "war_type": "random", "opponent_name": name, "clan_stars": 5, "opponent_stars": 3}
    line = recent_war_line({**war, "clan_destruction": 90, "opponent_destruction": 60}, name)
    assert f"**{shown}** vs {shown} · " in line


def test_a_long_arabic_name_that_is_cut_keeps_its_mark():
    long = "محمد العلي القديم الأول"
    assert _live_embeds.short_name(long, 8) == fmt.clip(long, 8) + MARK
