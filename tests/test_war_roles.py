"""The role for a clan's war lineup: who gets it, who keeps it, and what /autorole wars says."""

from datetime import UTC, datetime, timedelta

import pytest
from test_autoroles import CLAN, ELDER, MEMBER, RoleCommands, Server, role_ids

from clashhero.events import WarStateChanged
from clashhero.repos import autoroles as repo
from clashhero.utils.resolve import ResolveError

OTHER = "#C8P"
ALICE, BOB, CAROL = 10, 11, 12


@pytest.fixture
async def run(db):
    """Two clans on the server. Alice's account is in the first, Bob's in the other, Carol has none."""
    server = Server()
    for user_id in (ALICE, BOB, CAROL):
        server.add(user_id)
    await db.link_player("#A", ALICE)
    await db.link_player("#B", BOB)
    await db.add_guild_clan(1, OTHER)
    return RoleCommands(db, server)


async def war(db, clan, state, *lineup, ends_in=12, war_type="random"):
    """A war of the clan with these players in the lineup, that ends in so many hours."""
    end = datetime.now(UTC) + timedelta(hours=ends_in)
    war_id = await db.execute(
        "INSERT INTO wars (clan_tag, preparation_start, end_time, war_type, state) VALUES (?, ?, ?, ?, ?)",
        (clan, (end - timedelta(hours=47)).isoformat(), end.isoformat(), war_type, state),
    )
    for tag in lineup:
        await db.execute(
            "INSERT INTO war_members (war_id, player_tag, name, is_opponent) VALUES (?, ?, 'x', 0)",
            (war_id, tag),
        )
    return war_id


async def turns(run, war_id, state):
    """The war is in this state from now on: stored first, then announced, as the war check does it."""
    before = await run.db.fetchone("SELECT * FROM wars WHERE id = ?", (war_id,))
    await run.db.execute("UPDATE wars SET state = ? WHERE id = ?", (state, war_id))
    after = dict(await run.db.fetchone("SELECT * FROM wars WHERE id = ?", (war_id,)))
    await run.cog.on_clash_war_state(WarStateChanged(before["clan_tag"], after, before["state"], state))


def with_role(run, role_id=MEMBER):
    return [m.id for m in run.server.members if role_id in role_ids(m)]


async def share_a_role(run):
    for clan in (CLAN, OTHER):
        await run("wars", clan=clan, role=run.server.roles[MEMBER])


# ------------------------------------------------------------------ one role for the wars of two clans


async def test_two_clans_can_share_a_war_role(run, db):
    await share_a_role(run)
    ours, theirs = await war(db, CLAN, "preparation", "#A"), await war(db, OTHER, "preparation", "#B")
    await turns(run, ours, "inWar")
    assert with_role(run) == [ALICE]
    await turns(run, theirs, "inWar")  # Alice is in the middle of her war
    assert with_role(run) == [ALICE, BOB]
    await turns(run, ours, "warEnded")
    assert with_role(run) == [BOB]
    await turns(run, theirs, "warEnded")
    assert with_role(run) == []


async def test_a_lineup_being_prepared_keeps_the_shared_role_too(run, db):
    await share_a_role(run)
    ours, theirs = await war(db, CLAN, "x", "#A"), await war(db, OTHER, "inWar", "#B")
    await turns(run, ours, "preparation")
    await turns(run, theirs, "warEnded")
    assert with_role(run) == [ALICE]


async def test_a_war_whose_end_was_missed_keeps_nobodys_role(run, db):
    """It's still stored as running, but its time is long over."""
    await share_a_role(run)
    run.server.get_member(ALICE).roles = [run.server.roles[MEMBER]]
    await war(db, CLAN, "inWar", "#A", ends_in=-30)
    await turns(run, await war(db, OTHER, "preparation", "#B"), "inWar")
    assert with_role(run) == [BOB]


async def test_only_the_last_war_of_the_other_clan_counts(run, db):
    await share_a_role(run)
    run.server.get_member(ALICE).roles = [run.server.roles[MEMBER]]
    await war(db, CLAN, "inWar", "#A", ends_in=10)
    await war(db, CLAN, "inWar", "#X", ends_in=20)  # Alice sits this one out
    await turns(run, await war(db, OTHER, "preparation", "#B"), "inWar")
    assert with_role(run) == [BOB]


async def test_the_war_of_a_clan_taken_off_the_server_keeps_nobodys_role(run, db):
    await share_a_role(run)
    await turns(run, await war(db, CLAN, "preparation", "#A"), "inWar")
    await db.remove_guild_clan(1, CLAN)
    await turns(run, await war(db, OTHER, "preparation", "#B"), "inWar")
    assert with_role(run) == [BOB]


async def test_clans_with_their_own_war_roles_stay_apart(run, db):
    await run("wars", clan=CLAN, role=run.server.roles[MEMBER])
    await run("wars", clan=OTHER, role=run.server.roles[ELDER])
    ours, theirs = await war(db, CLAN, "preparation", "#A"), await war(db, OTHER, "preparation", "#B")
    await turns(run, ours, "inWar")
    await turns(run, theirs, "inWar")
    assert (with_role(run), with_role(run, ELDER)) == ([ALICE], [BOB])


# ------------------------------------------------------------------ what /autorole wars says


async def everybody_has(run, role_id=MEMBER):
    for m in run.server.members:
        m.roles = [run.server.roles[role_id]]
    run.server.add(13, role_id, bot=True)  # a bot is nobody


async def test_without_a_war_nobody_knows_the_next_lineup(run):
    await everybody_has(run)
    assert await run("wars", clan=CLAN, role=run.server.roles[MEMBER]) == (
        f"✅ War role for `{CLAN}` → <@&50>. The next war's lineup gets it.\n\n"
        "⚠️ **3** people have <@&50> now. They lose it when the next war starts, unless they're in a war "
        "lineup."
    )


@pytest.mark.parametrize(
    ("state", "next_state", "gets", "when", "loses"),
    [
        (
            "preparation",
            "inWar",
            "The lineup gets it when battle day starts.",
            "when battle day starts",
            [BOB, CAROL],
        ),
        (
            "inWar",
            "warEnded",
            "The next war's lineup gets it.",
            "when this war ends",
            [ALICE, BOB, CAROL],
        ),
    ],
)
async def test_during_a_war_the_number_is_the_people_who_lose_it(
    run, db, state, next_state, gets, when, loses
):
    await everybody_has(run)
    war_id = await war(db, CLAN, state, "#A")
    answer = await run("wars", clan=CLAN, role=run.server.roles[MEMBER])
    assert answer == (
        f"✅ War role for `{CLAN}` → <@&50>. {gets}\n\n"
        f"⚠️ People who lose a role {when}:\n<@&50> **{len(loses)}** of 3"
    )
    await turns(run, war_id, next_state)
    assert [m.id for m in run.server.members if not m.bot and not m.roles] == loses


async def test_whoever_plays_the_next_cwl_round_too_keeps_the_role(run, db):
    """The next round's battle day starts the moment this one ends, and the bot reads that one first."""
    await everybody_has(run)
    this_round = await war(db, CLAN, "inWar", "#A", war_type="cwl")
    answer = await run("wars", clan=CLAN, role=run.server.roles[MEMBER])
    assert answer == (
        f"✅ War role for `{CLAN}` → <@&50>. The next war's lineup gets it.\n\n"
        "⚠️ People who lose a role when this round ends, unless they play the next one:\n<@&50> **3** of 3"
    )
    await turns(run, await war(db, CLAN, "x", "#B", ends_in=36, war_type="cwl"), "inWar")
    await turns(run, this_round, "warEnded")
    assert [m.id for m in run.server.members if not m.bot and m.roles] == [BOB]


async def test_people_in_another_clans_war_arent_counted(run, db):
    await run("wars", clan=OTHER, role=run.server.roles[MEMBER])
    await war(db, OTHER, "inWar", "#B")
    await everybody_has(run)
    war_id = await war(db, CLAN, "inWar", "#A")
    answer = await run("wars", clan=CLAN, role=run.server.roles[MEMBER])
    assert answer.split("\n")[-1] == "<@&50> **2** of 3"
    await turns(run, war_id, "warEnded")
    assert [m.id for m in run.server.members if not m.bot and m.roles] == [BOB]


async def test_a_war_whose_end_was_missed_isnt_on(run, db):
    await everybody_has(run)
    await war(db, CLAN, "inWar", "#A", ends_in=-30)
    answer = await run("wars", clan=CLAN, role=run.server.roles[MEMBER])
    assert answer.endswith("They lose it when the next war starts, unless they're in a war lineup.")


async def test_no_warning_when_nobody_has_the_war_role(run):
    answer = await run("wars", clan=CLAN, role=run.server.roles[MEMBER])
    assert answer == f"✅ War role for `{CLAN}` → <@&50>. The next war's lineup gets it."


@pytest.mark.parametrize("new", [ELDER, None])
async def test_the_war_role_before_is_kept(run, new):
    """The clan's wars took it from people; nothing does any more."""
    await run("wars", clan=CLAN, role=run.server.roles[MEMBER])
    await everybody_has(run)
    answer = await run("wars", clan=CLAN, role=run.server.roles.get(new))
    assert answer.split("\n")[-1] == "⚠️ **3** people keep <@&50> until you take it from them."


async def test_a_war_role_that_another_clan_uses_isnt_left_to_you(run):
    await share_a_role(run)
    await everybody_has(run)
    assert await run("wars", clan=CLAN) == f"✅ War role for `{CLAN}` → removed."


async def test_a_war_role_that_isnt_set_up_cant_be_removed(run):
    with pytest.raises(ResolveError) as e:
        await run("wars", clan=CLAN)
    assert str(e.value) == f"There was no war role for `{CLAN}`."


async def test_the_next_war_does_what_the_answer_said(run, db):
    await everybody_has(run)
    await run("wars", clan=CLAN, role=run.server.roles[MEMBER])
    await turns(run, await war(db, CLAN, "x", "#A"), "preparation")
    assert [m.id for m in run.server.members if not m.bot and m.roles] == [ALICE]
    assert await repo.get_mappings(db, 1)
