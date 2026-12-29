"""Passing players who weren't picked on to the next clan's CWL roster."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import discord
import pytest
from test_roster_flows import (
    FakeBot,
    FakeInteraction,
    add_player,
    buttons,
    click,
    group_ids,
    manager_permission,
    still_manager,  # noqa: F401
)

from clashhero.cogs import _roster_pass_on as pass_on
from clashhero.cogs import _roster_views as views
from clashhero.cogs import rosters as cog_mod
from clashhero.repos import roster_pass_on as repo
from clashhero.repos import rosters

ALL, SUB, OUT = "Available all 7 days", "Available to sub", "Not participating"


async def clan(db, tag, league, name=None):
    await db.execute(
        "INSERT INTO clans (clan_tag, name, war_league, updated_at) VALUES (?, ?, ?, 'x')",
        (tag, name or tag[1:], league),
    )


async def sign_up(db, rid, tag, group_id=None):
    details = {"name": tag[1:], "town_hall": 16, "heroes_total": 300}
    await rosters.add_member(db, rid, tag, user_id=None, group_id=group_id, **details)


async def cwl_roster(db, tag, name, groups=None, **options):
    """A clan's CWL roster with players, by group: {"Confirmed": "A B"}; a star locks one ("C*")."""
    rid = await rosters.create_roster(db, 1, tag, name, allow_unlinked=1, **options)
    gids = await group_ids(db, rid)
    for group, players in (groups or {}).items():
        for p in players.split():
            tag = "#" + p.strip("*")
            await add_player(db, tag)
            await sign_up(db, rid, tag, gids[group])
            await rosters.set_locked(db, rid, tag, "*" in p)
    return rid


async def who(db, rid):
    """The roster's players by group: {"Confirmed": {"A", "B"}}."""
    out = {}
    for m in await rosters.list_members(db, rid):
        out.setdefault(m["group_name"], set()).add(m["player_tag"][1:])
    return out


@pytest.fixture
async def family(db, monkeypatch, still_manager):  # noqa: F811
    """First's lineup is made. Second is the next clan by league, then Third."""
    monkeypatch.setattr(cog_mod, "has_permission", manager_permission)
    monkeypatch.setattr(pass_on, "require", cog_mod.require)  # a roster manager, as still_manager says
    for tag, league in (
        ("#FIRST", "Legend League"),
        ("#SECOND", "Titan League III"),
        ("#THIRD", "Champion League III"),
    ):
        await clan(db, tag, league)
    first = await cwl_roster(
        db, "#FIRST", "First", {"Confirmed": "A", "Substitutes": "B", ALL: "C D L*", SUB: "E", OUT: "N"}
    )
    third = await cwl_roster(db, "#THIRD", "Third", {ALL: "H"})
    second = await cwl_roster(db, "#SECOND", "Second", {ALL: "K1 K2", SUB: "K3"})
    return first, second, third


def nxt(id, league, available=0, **flags):
    return repo.NextRoster(id=id, name=f"R{id}", clan_name="C", league=league, available=available, **flags)


def test_the_highest_league_that_isnt_done_comes_next():
    titan, champion, crystal = (
        nxt(1, "Titan League III"),
        nxt(2, "Champion League III"),
        nxt(3, "Crystal League I"),
    )
    assert repo.next_in_line([crystal, champion, titan]) is titan
    done = nxt(1, "Titan League III", done=True)
    assert repo.next_in_line([crystal, champion, done]) is champion
    assert repo.next_in_line([nxt(4, "Legend League", above=True), crystal]) is crystal  # never up
    assert repo.next_in_line([nxt(5, "Titan League I", skip=True), crystal]) is crystal  # its CWL has begun
    assert repo.next_in_line([nxt(6, None), crystal]) is crystal  # a league the bot doesn't know comes last
    assert repo.next_in_line([done]) is None


def test_in_the_same_league_the_clan_that_needs_players_more_comes_first():
    few, many = nxt(2, "Champion League III", 12), nxt(1, "Champion League III", 30)
    assert repo.next_in_line([many, few]) is few
    older = nxt(1, "Champion League III", 12)
    assert repo.next_in_line([few, older]) is older


async def test_who_goes_and_who_stays(db, family):
    first, _, _ = family
    going, locked = await repo.unpicked(db, first)
    assert {m["player_tag"] for m in going} == {"#C", "#D", "#E"}
    assert {m["player_tag"] for m in locked} == {"#L"}


@pytest.mark.parametrize(
    ("confirmed", "done"),
    [
        ("", False),
        ("A B C", False),
        ("A* B* C* D* E*", False),
        ("A* B* C* D* E", True),
        (" ".join(f"X{i}*" for i in range(15)), True),
    ],
)
async def test_when_a_lineup_counts_as_made(db, confirmed, done):
    await clan(db, "#C1", "Titan League I")
    await clan(db, "#C2", "Titan League II")
    first = await cwl_roster(db, "#C1", "First")
    await cwl_roster(db, "#C2", "Second", {"Confirmed": confirmed})
    (other,) = await repo.others(db, await rosters.get_roster(db, first))
    assert (other.done, other.above, other.league) == (done, False, "Titan League II")


async def run(cog, command, *args, **options):
    it = FakeInteraction(cog.bot)
    await command.callback(cog, it, *args, **options)
    return it


def said(it):
    """The last thing an interaction showed: (text, view)."""
    for sent in (it.original_edits, [k for _, k in it.followup.sent]):
        if sent:
            shown = sent[-1]
            break
    else:
        shown = it.response.last("send") or it.response.last("edit")
    embeds = shown.get("embeds") or [shown["embed"]]
    return embeds[-1].description, shown.get("view")


async def test_the_command_moves_them_and_undo_takes_it_back(db, family):
    first, second, third = family
    cog = cog_mod.Rosters(FakeBot(db))
    text, view = said(await run(cog, cog.passon, str(first)))
    assert "**3** players weren't picked" in text and "**Second**" in text and "Titan League III" in text
    assert "locked in Available all 7 days" in text
    assert "Move 3 players" in buttons(view)
    before = await who(db, first)
    text, view = said(await click(view, "Move 3 players", cog.bot))
    assert "Moved **3** players" in text and "**Second**" in text
    assert await who(db, second) == {ALL: {"K1", "K2", "C", "D"}, SUB: {"K3", "E"}}
    assert await who(db, first) == {"Confirmed": {"A"}, "Substitutes": {"B"}, ALL: {"L"}, OUT: {"N"}}
    text, view = said(await click(view, "Undo", cog.bot))
    assert "Moved **3** players back" in text
    assert await who(db, first) == before
    assert await who(db, third) == {ALL: {"H"}}


async def test_another_roster_can_be_picked(db, family):
    first, _, third = family
    cog = cog_mod.Rosters(FakeBot(db))
    _, view = said(await run(cog, cog.passon, str(first)))
    menu = next(c for c in view.children if getattr(c, "options", None))
    assert [o.label for o in menu.options] == ["Second", "Third"]
    it = FakeInteraction(cog.bot)
    menu._values = [str(third)]
    await menu.callback(it)
    text, view = said(it)
    assert "**Third**" in text
    await click(view, "Move 3 players", cog.bot)
    assert (await who(db, third))[ALL] == {"H", "C", "D"}
    text, _ = said(await run(cog, cog.passon, str(first), to_roster=str(third)))
    assert "Everybody" in text  # nobody is left


async def test_undo_leaves_who_was_picked_by_then(db, family):
    first, second, _ = family
    cog = cog_mod.Rosters(FakeBot(db))
    _, view = said(await run(cog, cog.passon, str(first)))
    _, view = said(await click(view, "Move 3 players", cog.bot))
    await rosters.set_member_group(
        db, second, "#C", (await group_ids(db, second))["Confirmed"], by_manager=True
    )
    text, _ = said(await click(view, "Undo", cog.bot))
    assert "Moved **2** players back" in text and "C" in text
    assert (await who(db, second))["Confirmed"] == {"C"}
    assert (await who(db, first))[ALL] == {"L", "D"}


async def test_only_who_is_still_left_over_is_moved(db, family):
    first, second, _ = family
    cog = cog_mod.Rosters(FakeBot(db))
    _, view = said(await run(cog, cog.passon, str(first)))
    await rosters.set_member_group(
        db, first, "#C", (await group_ids(db, first))["Confirmed"], by_manager=True
    )
    await click(view, "Move 3 players", cog.bot)
    assert (await who(db, first))["Confirmed"] == {"A", "C"}
    assert (await who(db, second))[ALL] == {"K1", "K2", "D"}


async def test_the_next_rosters_rules_count(db, family):
    first, second, _ = family
    await db.execute("UPDATE rosters SET min_th = 17 WHERE id = ?", (second,))
    await db.execute("UPDATE players SET town_hall = 18 WHERE player_tag = '#C'")
    cog = cog_mod.Rosters(FakeBot(db))
    text, view = said(await run(cog, cog.passon, str(first)))
    assert "Town Hall below 17 (2)" in text and "D, E" in text
    await click(view, "Move 1 player", cog.bot)
    assert (await who(db, second))[ALL] == {"K1", "K2", "C"}


async def test_a_group_the_next_roster_doesnt_have(db, family):
    first, second, _ = family
    await db.execute(
        "UPDATE roster_groups SET name = 'Bench' WHERE roster_id = ? AND name = ?", (second, SUB)
    )
    going, _ = await repo.unpicked(db, first)
    places = await repo.places(db, going, second)
    assert {tag: g["name"] for tag, g in places.items()} == {"#C": ALL, "#D": ALL, "#E": ALL}


async def test_a_linked_player_can_still_change_their_answer(db, family):
    first, second, _ = family
    cog = cog_mod.Rosters(FakeBot(db))
    _, view = said(await run(cog, cog.passon, str(first)))
    await click(view, "Move 3 players", cog.bot)
    assert not (await rosters.get_member(db, second, "#C"))["placed_by_manager"]


@pytest.mark.parametrize(("change", "why"), [
    ("DELETE FROM roster_members WHERE player_tag IN ('#A', '#B')", "Nobody is in the lineup"),
    ("DELETE FROM rosters WHERE name != 'First'", "no other CWL roster"),
    ("UPDATE rosters SET category = 'war' WHERE name = 'First'", "Only CWL rosters"),
])  # fmt: skip
async def test_when_nobody_can_be_passed_on(db, family, change, why):
    await db.execute(change)
    cog = cog_mod.Rosters(FakeBot(db))
    with pytest.raises(Exception, match=why):
        await run(cog, cog.passon, str(family[0]))


async def apply(cog, rid):
    _, view = said(await run(cog, cog.suggest, str(rid), size=1, rotators=0, substitutes=0))
    await click(view, "Apply lineup", cog.bot)
    return said(await click(view, "Apply lineup", cog.bot))


async def test_apply_offers_to_pass_the_others_on(db, family):
    _, second, third = family
    cog = cog_mod.Rosters(FakeBot(db))
    _, view = said(await run(cog, cog.suggest, str(second), size=1, rotators=0, substitutes=0))
    question, _ = said(await click(view, "Apply lineup", cog.bot))
    assert "goes on" not in question  # nothing happens by itself
    text, view = await apply(cog, second)
    assert "Applied to **Second**" in text and buttons(view) == ["Pass on 2 players"]
    text, view = said(await click(view, "Pass on 2 players", cog.bot))
    assert "**Third**" in text  # First's is done, and above
    await click(view, "Move 2 players", cog.bot)
    assert len((await who(db, third))[ALL]) + len((await who(db, third)).get(SUB, ())) == 3


async def test_nothing_is_offered_without_another_roster_or_anybody_left(db, family):
    _, second, third = family
    cog = cog_mod.Rosters(FakeBot(db))
    _, view = await apply(cog, third)
    assert view is None  # its only player was picked
    await db.execute("DELETE FROM rosters WHERE id != ?", (second,))
    _, view = await apply(cog, second)
    assert view is None


async def test_passing_on_by_itself(db, family):
    first, second, third = family
    cog = cog_mod.Rosters(FakeBot(db))
    _, view = said(await run(cog, cog.passon, str(first)))
    _, view = said(await click(view, "Always after Apply: off", cog.bot))
    assert "Always after Apply: on" in buttons(view)
    assert (await db.get_guild_settings(1))["roster_pass_on"] == 1
    _, view = said(await run(cog, cog.suggest, str(second), size=1, rotators=0, substitutes=0))
    question, _ = said(await click(view, "Apply lineup", cog.bot))
    assert "Whoever isn't picked then goes on to **Third**" in question
    text, view = await apply(cog, second)
    assert "Applied to **Second**" in text and "Moved **2** players" in text and "**Third**" in text
    assert sum(map(len, (await who(db, third)).values())) == 3
    assert "Undo" in buttons(view)
    text, view = await apply(cog, third)  # the last clan
    assert "Applied to **Third**" in text and "no CWL roster below" in text
    await db.set_guild_setting(1, "roster_pass_on", 0)


async def test_every_press_needs_a_roster_manager(db, family, monkeypatch):
    first, second, _ = family
    cog = cog_mod.Rosters(FakeBot(db))
    _, view = said(await run(cog, cog.passon, str(first)))

    async def refuse(interaction, scope):
        raise views.ResolveError("not allowed")

    monkeypatch.setattr(pass_on, "require", refuse)
    for label in ("Move 3 players", "Always after Apply: off"):
        with pytest.raises(views.ResolveError):
            await click(view, label, cog.bot)
    assert (await who(db, second))[ALL] == {"K1", "K2"}


async def test_which_rosters_are_skipped(db, family):
    first, second, third = family
    await clan(db, "#FOURTH", "Champion League III")
    fourth = await cwl_roster(db, "#FOURTH", "Fourth")
    newer = await cwl_roster(db, "#SECOND", "Second again")
    twin = await cwl_roster(db, "#FIRST", "First again")
    war = await cwl_roster(db, "#SECOND", "A war", category="war")
    await db.execute("UPDATE rosters SET start_time = '2026-01-01T00:00:00+00:00' WHERE id = ?", (third,))
    found = {r.id: r for r in await repo.others(db, await rosters.get_roster(db, first))}
    assert war not in found and first not in found
    assert [r.id for r in found.values() if r.waiting] == [newer, fourth]  # the best league first
    assert found[second].skip and found[twin].skip and found[third].skip
    # In the same league it isn't a step up; from a clan further down the others all are.
    beside = await repo.others(db, await rosters.get_roster(db, third))
    assert repo.next_in_line(beside).id == fourth
    await db.execute("UPDATE clans SET war_league = NULL WHERE clan_tag = '#FIRST'")
    assert repo.next_in_line(await repo.others(db, await rosters.get_roster(db, first))) is None


async def test_a_roster_left_over_from_last_month_is_skipped(db, family):
    first, second, third = family
    roster, month = await rosters.get_roster(db, first), timedelta(days=30)
    later = datetime.now(UTC) + month
    assert repo.next_in_line(await repo.others(db, roster, later)) is None
    # One that's used again every month has new signups.
    await db.execute(
        "UPDATE roster_members SET signed_up_at = ? WHERE player_tag = '#H'",
        ((later - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S"),),
    )
    assert repo.next_in_line(await repo.others(db, roster, later)).id == third


async def test_a_roster_without_groups_has_no_lineup(db, family):
    first, _, _ = family
    await db.execute("UPDATE roster_members SET group_id = NULL WHERE roster_id = ?", (first,))
    await db.execute("DELETE FROM roster_groups WHERE roster_id = ?", (first,))
    with pytest.raises(views.ResolveError, match="Nobody is in the lineup"):
        cog = cog_mod.Rosters(FakeBot(db))
        await run(cog, cog.passon, str(first))


async def test_a_full_roster_with_many_groups_fits_into_the_message(db, family):
    first, second, _ = family
    for i in range(20):
        name = f"Group number {i} with a rather long name"
        gid = await rosters.create_group(db, first, name)
        await rosters.create_group(db, second, name)
        for j in range(3):
            tag = f"#P{i}X{j}"
            await add_player(db, tag, name="_*WWWWWWWWWWW*_")
            await sign_up(db, first, tag, gid)
    await db.execute("UPDATE rosters SET max_members = 200")
    cog = cog_mod.Rosters(FakeBot(db))
    text, view = said(await run(cog, cog.passon, str(first)))
    assert "**63** players" in text and len(text) <= 4096
    text, _ = said(await click(view, "Move 63 players", cog.bot))
    assert len(text) <= 4096


async def test_with_no_clan_below_somebody_picks(db, family):
    first, second, third = family
    cog = cog_mod.Rosters(FakeBot(db))
    await rosters.set_member_group(
        db, third, "#H", (await group_ids(db, third))["Confirmed"], by_manager=True
    )
    text, view = said(await run(cog, cog.passon, str(third), to_roster=str(second)))
    assert "Everybody on **Third**" in text and buttons(view) == ["Always after Apply: off"]
    await sign_up(db, third, "#LATE")
    text, view = said(await run(cog, cog.passon, str(third)))
    assert "No clan below still needs a lineup" in text and buttons(view) == ["Always after Apply: off"]
    menu = next(c for c in view.children if getattr(c, "options", None))
    menu._values = [str(second)]
    it = FakeInteraction(cog.bot)
    await menu.callback(it)
    _, view = said(it)
    await click(view, "Move 1 player", cog.bot)
    assert "LATE" in (await who(db, second))[ALL]  # signed up without a group


async def test_undo_restores_the_signup_and_respects_a_new_answer(db, family):
    first, second, _ = family
    await db.execute(
        "UPDATE roster_members SET signed_up_at = '2026-12-01 10:00:00', placed_by_manager = "
        "player_tag = '#D' WHERE roster_id = ?", (first,)
    )  # fmt: skip
    rows = "SELECT * FROM roster_members WHERE player_tag IN ('#C', '#D') ORDER BY player_tag"
    before = [tuple(r) for r in await db.fetchall(rows)]
    cog = cog_mod.Rosters(FakeBot(db))
    _, view = said(await run(cog, cog.passon, str(first)))
    _, view = said(await click(view, "Move 3 players", cog.bot))
    there = await db.fetchall(rows)
    assert [(r["roster_id"], r["signed_up_at"], r["placed_by_manager"]) for r in there] == [
        (second, "2026-12-01 10:00:00", 0), (second, "2026-12-01 10:00:00", 1)
    ]  # fmt: skip
    await rosters.set_member_group(db, second, "#E", (await group_ids(db, second))[OUT], by_manager=False)
    text, view = said(await click(view, "Undo", cog.bot))
    assert "in Not participating on Second now" in text
    assert [tuple(r) for r in await db.fetchall(rows)] == before
    assert buttons(view) == ["Pass on 2 players", "Always after Apply: off"]


async def test_no_room_for_everybody(db, family):
    first, second, _ = family
    await db.execute("UPDATE rosters SET max_members = 4 WHERE id = ?", (second,))
    await db.execute("UPDATE players SET heroes_total = 500 WHERE player_tag = '#E'")
    cog = cog_mod.Rosters(FakeBot(db))
    text, view = said(await run(cog, cog.passon, str(first)))
    assert "Second is full" in text
    await click(view, "Move 1 player", cog.bot)
    assert (await who(db, second))[SUB] == {"K3", "E"}  # the strongest


async def test_a_roster_without_a_group_to_choose(db, family):
    first, second, _ = family
    await db.execute("UPDATE roster_groups SET managers_only = 1 WHERE roster_id = ?", (second,))
    cog = cog_mod.Rosters(FakeBot(db))
    with pytest.raises(views.ResolveError, match="no group that players can choose"):
        await run(cog, cog.passon, str(first))


async def test_by_itself_it_says_who_the_rules_keep_out(db, family):
    _, second, third = family
    await db.execute("UPDATE rosters SET min_th = 18 WHERE id = ?", (third,))
    await db.set_guild_setting(1, "roster_pass_on", 1)
    text, view = await apply(cog_mod.Rosters(FakeBot(db)), second)
    assert "Applied to **Second**" in text and "Nobody was moved to **Third**" in text
    assert "TH18+" in text or "Town Hall below 18" in text
    assert buttons(view) == ["Pass on 2 players", "Always after Apply: on"]


async def test_by_itself_it_names_everybody_who_stays(db, family):
    first, second, _ = family
    await rosters.set_locked(db, second, "#K3", True)
    await add_player(db, "#K4", th=12)
    await sign_up(db, second, "#K4", (await group_ids(db, second))[ALL])
    await db.execute("UPDATE rosters SET min_th = 13 WHERE name = 'Third'")
    await db.set_guild_setting(1, "roster_pass_on", 1)
    text, _ = await apply(cog_mod.Rosters(FakeBot(db)), second)
    assert "Moved **1** player to" in text
    assert "K3" in text and "locked in Available to sub" in text
    assert "K4" in text and "needs TH13+" in text


async def test_a_failure_afterwards_doesnt_hide_the_lineup(db, family, monkeypatch):
    _, second, _ = family
    await db.set_guild_setting(1, "roster_pass_on", 1)

    async def broken(*args, **kwargs):
        raise RuntimeError("no database")

    monkeypatch.setattr(pass_on.views, "move_members", broken)
    text, view = await apply(cog_mod.Rosters(FakeBot(db)), second)
    assert "Applied to **Second**" in text and "weren't passed on" in text and view is None
    assert "no database" not in text


async def test_the_edit_form_offers_it_once_the_lineup_is_made(db, family, monkeypatch):
    from clashhero.cogs import _roster_edit as edit

    first, _, _ = family
    monkeypatch.setattr(edit, "require", cog_mod.require)
    bot, gids = FakeBot(db), await group_ids(db, first)
    for made, more in ((False, ""), (True, "F G I J")):
        for name in more.split():
            await add_player(db, f"#{name}")
            await rosters.add_member(
                db,
                first,
                f"#{name}",
                user_id=None,
                group_id=gids["Confirmed"],
                name=name,
                town_hall=16,
                heroes_total=1,
            )
        start = {m["player_tag"]: m["group_id"] for m in await rosters.list_members(db, first)}
        edits = rosters.Edits((), {"#C": gids[ALL if made else SUB]}, ())
        page = edit.ChangesPage(NS(roster_id=first, start=start), edits, discord.Embed())
        text, view = said(await click(page, "Save", bot))
        assert "Saved **First**" in text
        assert (buttons(view) if view else []) == (["Pass on 3 players"] if made else [])
