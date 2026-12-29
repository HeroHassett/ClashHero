"""CWL lineups in three parts: the team that starts, its rotators, and substitutes, who are backups."""

import sqlite3

import pytest
from test_roster_edit import boxes, open_form
from test_roster_flows import (
    FakeBot,
    FakeGuild,
    actor,
    apply_lineup,
    best_first,
    group_ids,
    lineup,
    make,
    moves,  # noqa: F401
    place,
    roster_managers,  # noqa: F401
    still_manager,  # noqa: F401
    suggested,
    text_of,
)

from clashhero.cogs import _roster_views as views
from clashhero.cogs._log_embeds import arrow
from clashhero.db import Database
from clashhero.repos import roster_pass_on as pass_on
from clashhero.repos import roster_scoring as scoring
from clashhero.repos import rosters as repo
from clashhero.utils.resolve import ResolveError

ALL, SUB, OUT = "Available all 7 days", "Available to sub", "Not participating"
STAY = "-# Nobody is removed, and locked players stay where they are."


# ------------------------------------------------------------------ who is a backup


@pytest.mark.parametrize(
    "name",
    [
        "Available to sub",
        "Substitutes",
        "Subs only",
        "Backup",
        "Back-up accounts",
        "Reserve",
        "Bench",
        "Standby",
        "Less than 7 days",
        "Fewer than 7 days",
        "Not all 7 days",
        "Under 7 days",
        "<7 days",
        "Available 5 days",
        "1-3 days",
        "4 to 6 days",
        "5+ days",
        "3/7 days",
        "3 of 7 days",
        "3 out of 7",
        "1 day",
        "Some days",
        "A few days",
        "Part-time",
    ],
)
def test_an_answer_for_a_backup(name):
    assert repo.is_backup(name) and repo.is_backup(f" {name.upper()} ")


@pytest.mark.parametrize(
    "name",
    [
        "Available all 7 days",
        "7 days",
        "7/7 days",
        "All days",
        "Every day",
        "Confirmed",
        "Rotators",
        "Main roster",
        "Not participating",
        "Day 1",
        "Week 2",
        "TH 16",
        "15 days",
        "Subway",
        None,
        "",
    ],
)
def test_an_answer_for_all_days(name):
    assert not repo.is_backup(name)


# ------------------------------------------------------------------ who is picked for what


def ranked(players: str) -> list[scoring.Scored]:
    """Scored players, the best first: "A" can play all days, "b" is a backup; "A@1" is locked in group 1."""
    out = []
    for p in players.split():
        name, _, gid = p.partition("@")
        c = scoring.Candidate(f"#{name}", name, backup=name.islower())
        c.locked, c.group_id = bool(gid), int(gid or 0) or None
        out.append(scoring.Scored(c, scoring.History()))
    return out


def picks(players: str, size: int, rotators: int | None, substitutes: int) -> list[str]:
    """The three parts of the lineup, each as "A B"."""
    got = scoring.pick(ranked(players), size, substitutes, groups=repo.Lineup(1, 2, 3), rotators=rotators)
    return [" ".join(s.candidate.name for s in part) for part in got]


def test_rotators_are_the_next_best_and_substitutes_only_backups():
    assert picks("A b C D c E F d G", 3, 2, 3) == ["A C D", "E F", "b c d"]
    assert picks("A b C D c E F d G", 3, 2, 1) == ["A C D", "E F", "b"]  # c, d and G aren't picked


def test_nobody_is_a_substitute_when_nobody_offered():
    assert picks("A B C D E F G", 3, 2, 3) == ["A B C", "D E", ""]


def test_a_team_that_isnt_full_takes_the_best_backups():
    """A war needs its number of players. Whoever is left of them stays a backup, never a rotator."""
    assert picks("a A b B c", 3, 2, 3) == ["A B a", "", "b c"]


def test_locked_players_take_a_place_where_they_are():
    # Locked in Confirmed (1), Rotators (2), Substitutes (3) or elsewhere (9): out of the picking.
    assert picks("A B C Z@1", 2, 1, 1) == ["Z A", "B", ""]
    assert picks("A B C z@2", 2, 1, 1) == ["A B", "z", ""]
    assert picks("A B b Z@3", 2, 1, 2) == ["A B", "", "Z b"]
    assert picks("A@9 b@9 C", 1, 1, 1) == ["C", "", ""]
    assert picks("X@2 Y@2 Z@2 A B", 1, 2, 0) == ["A", "X Y Z", ""]  # all of them, even past the number


def test_other_rosters_have_no_rotators_and_pick_by_points():
    assert picks("A b C D c", 2, None, 2) == ["A b", "", "C D"]


@pytest.mark.parametrize("size, rotators", [(15, 2), (30, 4), (20, 3), (10, 1), (5, 1), (1, 1)])
def test_two_rotators_for_every_fifteen(size, rotators):
    assert scoring.default_rotators(size) == rotators


# ------------------------------------------------------------------ the groups


async def test_a_new_cwl_roster_has_a_group_for_rotators(db):
    rid = await make(db, category="cwl")
    groups = await repo.list_groups(db, rid)
    assert [(g["name"], g["managers_only"]) for g in groups] == [
        ("Confirmed", 1),
        ("Rotators", 1),
        ("Substitutes", 1),
        (ALL, 0),
        (SUB, 0),
        (OUT, 0),
    ]
    war = await make(db, "War", category="war")
    assert [g["name"] for g in await repo.list_groups(db, war)] == ["Confirmed", "Substitute"]


async def test_rotators_never_stand_in_for_another_group(db):
    """A roster whose groups have names of their own: the first two not for rotators are used."""
    rid = await make(db, category="cwl")
    ids = await group_ids(db, rid)
    await repo.rename_group(db, ids["Confirmed"], "Team")
    await repo.rename_group(db, ids["Substitutes"], "Spare")
    roster = await repo.get_roster(db, rid)
    want = repo.Lineup(ids["Confirmed"], ids["Rotators"], ids["Substitutes"])
    assert await repo.find_lineup(db, roster) == want
    await repo.delete_group(db, ids["Confirmed"])
    assert (await repo.find_lineup(db, roster)).confirmed == ids["Substitutes"]


async def test_a_missing_group_for_rotators_is_made_after_confirmed(db):
    rid = await make(db, category="cwl")
    await repo.delete_group(db, (await group_ids(db, rid))["Rotators"])
    roster = await repo.get_roster(db, rid)
    assert (await repo.find_lineup(db, roster)).rotators is None
    assert await repo.lineup_names(db, roster) == ("Confirmed", "Rotators", "Substitutes")
    got = await repo.lineup_groups(db, roster, rotators=True)
    names = [g["name"] for g in await repo.list_groups(db, rid)]
    assert names == ["Confirmed", "Rotators", "Substitutes", ALL, SUB, OUT]
    ids = await group_ids(db, rid)
    assert got == (ids["Confirmed"], ids["Rotators"], ids["Substitutes"])
    assert await repo.lineup_groups(db, roster, rotators=True) == got  # only once


async def test_rosters_from_before_get_the_group_once(tmp_path):
    """Only CWL rosters whose lineup managers make. Who is in one was picked by points, so they count as
    able to play all days."""
    path = tmp_path / "old.db"
    db = Database(path)
    await db.connect()
    cwl, own, war = (
        await make(db, "CWL", category="cwl"),
        await make(db, "Own", category="cwl"),
        await make(db, "War", category="war"),
    )
    ids = await group_ids(db, cwl)
    await place(db, cwl, Ace="Confirmed", Bo="Substitutes", Cy=SUB)
    for rid in (cwl, own):
        await repo.delete_group(db, (await group_ids(db, rid))["Rotators"])
    await repo.set_group_managers_only(db, (await group_ids(db, own))["Confirmed"], False)
    await db.close()
    raw = sqlite3.connect(path)
    raw.execute("UPDATE roster_members SET answer_group_id = NULL")
    raw.execute("PRAGMA user_version = 75")
    raw.commit()
    raw.close()

    for _ in range(2):
        db = Database(path)
        await db.connect()
        groups = await repo.list_groups(db, cwl)
        assert [g["name"] for g in groups] == ["Confirmed", "Rotators", "Substitutes", ALL, SUB, OUT]
        assert [g["managers_only"] for g in groups] == [1, 1, 1, 0, 0, 0]
        assert [g["name"] for g in await repo.list_groups(db, own)] == [
            "Confirmed",
            "Substitutes",
            ALL,
            SUB,
            OUT,
        ]
        assert [g["name"] for g in await repo.list_groups(db, war)] == ["Confirmed", "Substitute"]
        answers = await db.fetchall("SELECT player_tag, answer_group_id FROM roster_members ORDER BY 1")
        assert [tuple(r) for r in answers] == [("#ACE", ids[ALL]), ("#BO", ids[ALL]), ("#CY", None)]
        await db.close()


# ------------------------------------------------------------------ what a player said is remembered


async def candidates(db, rid) -> dict[str, tuple[str | None, bool]]:
    """What the suggestion goes by: {name: (answer, backup)}."""
    roster = await repo.get_roster(db, rid)
    rows = [scoring.Candidate.from_row(r) for r in await repo.suggestion_candidate_rows(db, roster)]
    return {c.name: (c.answer, repo.is_backup(c.answer)) for c in rows}


async def test_the_answer_stays_known_in_the_lineup(db):
    rid = await make(db, category="cwl")
    await place(db, rid, Ace=ALL, Bo=SUB)
    await place(db, rid, Ace="Substitutes", Bo="Confirmed")
    assert await candidates(db, rid) == {"Ace": (ALL, False), "Bo": (SUB, True)}
    await place(db, rid, Ace="Rotators", Bo="Substitutes")  # from one part of the lineup to another
    assert await candidates(db, rid) == {"Ace": (ALL, False), "Bo": (SUB, True)}
    await place(db, rid, Ace=SUB, Bo=ALL)  # a new answer
    await place(db, rid, Ace="Confirmed", Bo="Confirmed")
    assert await candidates(db, rid) == {"Ace": (SUB, True), "Bo": (ALL, False)}


async def test_who_was_added_to_the_lineup_goes_by_its_group(db):
    """Without an answer, a leader who adds somebody to Substitutes means a backup."""
    rid = await make(db, category="cwl")
    await place(db, rid, Ace="Substitutes", Bo="Confirmed", Cy="Rotators")
    got = await candidates(db, rid)
    assert {name: backup for name, (_, backup) in got.items()} == {"Ace": True, "Bo": False, "Cy": False}


async def test_the_answer_goes_along_to_another_roster(db):
    first, second = await make(db, "First", category="cwl"), await make(db, "Second", category="cwl")
    await place(db, first, Ace=SUB, Bo=ALL, Cy=SUB)
    await place(db, first, Cy="Substitutes")
    there = await group_ids(db, second)
    for tag in ("#ACE", "#BO", "#CY"):
        await repo.move_member(db, first, tag, to_roster_id=second, group_id=there["Confirmed"])
    assert await candidates(db, second) == {"Ace": (SUB, True), "Bo": (ALL, False), "Cy": (SUB, True)}


async def test_a_deleted_answer_is_forgotten(db):
    rid = await make(db, category="cwl")
    await place(db, rid, Ace=SUB)
    await place(db, rid, Ace="Confirmed")
    await repo.delete_group(db, (await group_ids(db, rid))[SUB])
    assert await candidates(db, rid) == {"Ace": ("Confirmed", False)}


# ------------------------------------------------------------------ suggesting


def page(reply) -> str:
    return "\n".join(text_of(e) for e in reply["embeds"])


async def test_a_clan_without_rotators_can_delete_the_group(db, monkeypatch, still_manager):  # noqa: F811
    """Apply only makes the group again when there are rotators to put in it."""
    await best_first(db, "Ace", "Bo", "Cy")
    rid = await make(db, category="cwl")
    await repo.delete_group(db, (await group_ids(db, rid))["Rotators"])
    _, cog, first = await suggested(db, monkeypatch, size=2, rotators=0, substitutes=1)
    _, result = await apply_lineup(first["view"], cog.bot)
    assert result[0].startswith("✅ Applied to **CWL**: **2** Confirmed")
    assert "Rotators" not in await group_ids(db, rid)
    _, cog, first = await suggested(db, monkeypatch, size=2, rotators=1, substitutes=1)
    await apply_lineup(first["view"], cog.bot)
    assert list(await group_ids(db, rid))[:2] == ["Confirmed", "Rotators"]


async def test_a_part_that_nobody_is_left_for_is_named(db, monkeypatch):
    await best_first(db, "Ace", "Bo")
    rid = await make(db, category="cwl")
    await place(db, rid, Ace=ALL, Bo=ALL)
    _, _, reply = await suggested(db, monkeypatch, size=3)
    text = page(reply)
    heads = ["**Confirmed** · 2 of 3\n", "**Rotators** · 0 of 1\n", "**Substitutes** · 0 of 3"]
    assert [h in text for h in heads] == [True] * 3 and "Not picked" not in text


async def test_a_suggestion_shows_the_three_parts(db, monkeypatch):
    await best_first(db, "Ace", "Bo", "Cy", "Dee", "Eve", "Finn")
    rid = await make(db, category="cwl")
    await place(db, rid, Ace=SUB, Bo=ALL, Cy=ALL, Dee=ALL, Eve=ALL, Finn=OUT)
    _, _, reply = await suggested(db, monkeypatch, size=2, rotators=1, substitutes=3)
    text = page(reply)
    heads = [
        text.index(h) for h in ("**Confirmed** · 2\n", "**Rotators** · 1\n", "**Substitutes** · 1 of 3\n")
    ]
    names = [text.index(n) for n in ("Bo", "Cy", "Dee", "Ace", "Eve")]
    assert heads[0] < names[0] < names[1] < heads[1] < names[2] < heads[2] < names[3]
    assert names[3] < text.index("**Not picked** · 1\n") < names[4]
    assert "Finn" not in text.split("Not eligible")[0]  # who said no isn't "not picked" either
    assert "Rotators are in the team but don't start on day 1." in text


async def test_there_can_be_no_substitutes(db, monkeypatch):
    await best_first(db, "Ace", "Bo", "Cy", "Dee")
    rid = await make(db, category="cwl")
    await place(db, rid, Ace=ALL, Bo=ALL, Cy=ALL, Dee=ALL)
    _, _, reply = await suggested(db, monkeypatch, size=2)
    text = page(reply)
    assert "**Rotators** · 1\n" in text  # the default for a team of 2
    assert "**Substitutes** · 0 of 3\n" in text and "**Not picked** · 1\n" in text


async def test_the_usual_numbers(db, monkeypatch):
    names = [f"P{i:02}" for i in range(25)]
    await best_first(db, *names)
    rid = await make(db, category="cwl")
    await place(db, rid, **{n: SUB if i < 5 else ALL for i, n in enumerate(names)})
    _, _, reply = await suggested(db, monkeypatch)
    text = page(reply)
    for part in (
        "**Confirmed** · 15\n",
        "**Rotators** · 2\n",
        "**Substitutes** · 3\n",
        "**Not picked** · 5\n",
    ):
        assert part in text


async def test_a_war_roster_has_no_rotators(db, monkeypatch):
    await best_first(db, "Ace", "Bo", "Cy")
    rid = await make(db, category="war")
    await place(db, rid, Ace="Confirmed", Bo="Substitute", Cy="Confirmed")
    _, _, reply = await suggested(db, monkeypatch, size=1)
    text = page(reply)
    assert "Rotators" not in text and "**Substitutes** · 2\n" in text  # by points, up to 5
    with pytest.raises(ResolveError, match="only for CWL"):
        await suggested(db, monkeypatch, size=1, rotators=1)


async def test_why_says_what_somebody_signed_up_for(db, monkeypatch):
    await best_first(db, "Ace")
    rid = await make(db, category="cwl")
    await place(db, rid, Ace=SUB)
    await repo.set_member_group(db, rid, "#ACE", (await group_ids(db, rid))["Confirmed"], by_manager=True)
    _, _, reply = await suggested(db, monkeypatch, size=1)
    why = text_of(reply["view"].breakdown("#ACE"))
    assert "Put in **Confirmed** by a roster manager · signed up: 🔁 **Available to sub**" in why


# ------------------------------------------------------------------ applying


async def test_apply_fills_the_three_groups(db, monkeypatch, still_manager):  # noqa: F811
    await best_first(db, "Ace", "Bo", "Cy", "Dee", "Eve")
    rid = await make(db, category="cwl")
    await place(db, rid, Ace=SUB, Bo=ALL, Cy=ALL, Dee=ALL, Eve=ALL)
    _, cog, first = await suggested(db, monkeypatch, size=2)
    question, result = await apply_lineup(first["view"], cog.bot)
    assert question == [
        "Apply this lineup to **CWL**?",
        "**2** → Confirmed · **1** → Rotators · **1** → Substitutes",
        "",
        STAY,
    ]
    assert result[0] == "✅ Applied to **CWL**: **2** Confirmed, **1** Rotators, **1** Substitutes."
    want = {
        "#ACE": "Substitutes",
        "#BO": "Confirmed",
        "#CY": "Confirmed",
        "#DEE": "Rotators",
        "#EVE": ALL,
    }
    assert await lineup(db, rid) == want
    _, cog, again = await suggested(db, monkeypatch, size=2)
    assert (await apply_lineup(again["view"], cog.bot))[1] == ["✅ **CWL** already has this lineup."]
    assert await lineup(db, rid) == want


async def test_who_isnt_picked_any_more_goes_back_to_their_answer(db, monkeypatch, still_manager, moves):  # noqa: F811
    """Not to Substitutes: those are backups. It's their own answer again, so they can change it."""
    await best_first(db, "Ace", "Bo", "Cy", "Dee", "Eve", "Finn")
    rid = await make(db, category="cwl")
    await place(db, rid, Ace=ALL, Bo=ALL, Cy=ALL, Dee=ALL, Eve=SUB, Finn=SUB)
    await place(db, rid, Cy="Confirmed", Dee="Rotators", Finn="Substitutes")
    _, cog, first = await suggested(db, monkeypatch, size=2, rotators=1, substitutes=1)
    question, result = await apply_lineup(first["view"], cog.bot)
    assert await lineup(db, rid) == {
        "#ACE": "Confirmed",
        "#BO": "Confirmed",
        "#CY": "Rotators",
        "#DEE": ALL,
        "#EVE": "Substitutes",
        "#FINN": SUB,
    }
    down = arrow("down")
    assert question[3:] == [
        f"{down} **1** moves from Confirmed to Rotators: **Cy**",
        f"{down} **1** goes back to Available all 7 days: **Dee**",
        f"{down} **1** goes back to Available to sub: **Finn**",
        STAY,
    ]
    assert result[1:] == [
        f"{down} From Confirmed to Rotators: **Cy**",
        f"{down} Back to Available all 7 days: **Dee**",
        f"{down} Back to Available to sub: **Finn**",
    ]
    placed = {m["player_tag"]: m["placed_by_manager"] for m in await repo.list_members(db, rid)}
    assert placed["#DEE"] == placed["#FINN"] == 0 and placed["#CY"] == 1
    assert [("Dee", "Rotators", ALL), ("Finn", "Substitutes", SUB)] in moves


async def test_two_who_go_back_are_counted_together(db, monkeypatch, still_manager):  # noqa: F811
    await best_first(db, "Ace", "Bo", "Cy")
    rid = await make(db, category="cwl")
    await place(db, rid, Ace=ALL, Bo="Confirmed", Cy="Rotators")  # nobody knows what those two said
    _, cog, first = await suggested(db, monkeypatch, size=1, rotators=0)
    question, _ = await apply_lineup(first["view"], cog.bot)
    assert f"{arrow('down')} **2** go back to Available all 7 days: **Bo**, **Cy**" in question
    assert await lineup(db, rid) == {"#ACE": "Confirmed", "#BO": ALL, "#CY": ALL}


async def test_backups_that_fill_the_team_are_named(db, monkeypatch, still_manager):  # noqa: F811
    await best_first(db, "Ace", "Bo", "Cy")
    rid = await make(db, category="cwl")
    await place(db, rid, Ace=SUB, Bo=SUB, Cy=ALL)
    _, cog, first = await suggested(db, monkeypatch, size=2)
    assert "🔁 signed up as backup" in page(first)
    question, _ = await apply_lineup(first["view"], cog.bot)
    assert "🔁 **1** for Confirmed signed up as backup: **Ace**" in question
    assert await lineup(db, rid) == {"#ACE": "Confirmed", "#BO": "Substitutes", "#CY": "Confirmed"}


async def test_a_roster_without_groups_for_answers_keeps_them_in_substitutes(db):
    """There's nowhere to go back to."""
    await best_first(db, "Ace", "Bo")
    rid = await make(db, category="cwl")
    for name in (ALL, SUB, OUT):
        await repo.delete_group(db, (await group_ids(db, rid))[name])
    await place(db, rid, Ace="Confirmed", Bo="Confirmed")
    roster = await repo.get_roster(db, rid)
    await views.apply_suggestion(FakeBot(db), FakeGuild(), roster, ["#ACE"], [], actor=actor())
    assert await lineup(db, rid) == {"#ACE": "Confirmed", "#BO": "Substitutes"}


async def test_locked_players_stay_when_a_lineup_is_applied(db, monkeypatch, still_manager):  # noqa: F811
    await best_first(db, "Ace", "Bo", "Cy", "Dee")
    rid = await make(db, category="cwl")
    await place(db, rid, Ace=ALL, Bo=ALL, Cy="Rotators", Dee="Confirmed")
    for tag in ("#CY", "#DEE"):
        await repo.set_locked(db, rid, tag, True)
    _, cog, first = await suggested(db, monkeypatch, size=2, rotators=1)
    await apply_lineup(first["view"], cog.bot)
    want = {"#ACE": "Confirmed", "#BO": ALL, "#CY": "Rotators", "#DEE": "Confirmed"}
    assert await lineup(db, rid) == want


# ------------------------------------------------------------------ around it


async def test_rotators_arent_passed_on(db):
    rid = await make(db, category="cwl")
    await place(db, rid, Ace="Confirmed", Bo="Rotators", Cy="Substitutes", Dee=ALL)
    await repo.set_group_managers_only(db, (await group_ids(db, rid))["Rotators"], False)
    going, locked = await pass_on.unpicked(db, rid)
    assert [m["player_tag"] for m in going] == ["#DEE"] and not locked


async def test_the_form_opens_with_the_five_groups_of_the_lineup(db, roster_managers):  # noqa: F811
    """Six groups don't fit. "Not participating" is something players say themselves."""
    rid = await make(db, category="cwl")
    await place(db, rid, Ace="Rotators", Bo=OUT)
    form = await open_form(FakeBot(db), rid)
    assert list(boxes(form)) == ["Confirmed", "Rotators", "Substitutes", ALL, SUB]
    assert boxes(form)["Rotators"] == "#ACE Ace"
    notes = [label.description for label in form.children if label.description]
    assert len(notes) == 2 and "Not participating" in notes[1] and "/roster manage move" in notes[1]
