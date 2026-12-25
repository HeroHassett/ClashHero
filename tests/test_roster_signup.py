"""What the answer and the leaders' log say after somebody signs up, says no or is taken off a roster, and
where the players go whom a leader adds."""

import discord
import pytest
from test_roster_flows import (
    FUTURE,
    FakeBot,
    FakeGuild,
    FakeInteraction,
    FakeMember,
    add_player,
    group_ids,
    make,
    text_of,
)

from clashhero.cogs import _roster_views as views
from clashhero.cogs import rosters as cog_mod
from clashhero.repos import rosters as repo
from clashhero.utils.style import SUCCESS

ME, OTHER, LEADER = 7, 8, 1
SEVEN, SUB, OUT = "Available all 7 days", "Available to sub", "Not participating"


async def put(db, rid, tag, group=None, *, user_id=None, by_manager=False):
    """A signup that is there already."""
    row = await db.get_player_row(tag)
    link = await db.get_link(tag)
    await repo.add_member(
        db,
        rid,
        tag,
        user_id=user_id or (link["discord_user_id"] if link else None),
        group_id=(await group_ids(db, rid))[group] if group else None,
        name=row["name"],
        town_hall=row["town_hall"],
        heroes_total=row["heroes_total"],
        placed_by_manager=by_manager,
    )


async def where(db, rid):
    """{tag: group} on the roster."""
    return {m["player_tag"]: m["group_name"] for m in await repo.list_members(db, rid)}


@pytest.fixture
async def january(db):
    await add_player(db, "#PQL", name="Alice", link=ME)
    return await make(db, "January CWL", end_time=FUTURE)


@pytest.fixture
async def two_accounts(db, january):
    await add_player(db, "#2PP", name="Ber_ta", link=ME)
    return january


# ------------------------------------------------------------------ what the answers and the log say


def answer(**results):
    return text_of(views.SignupResult(**results).embed("January *CWL*"))


def test_an_answer_names_the_roster_and_the_group():
    name = "**January \\*CWL\\***"
    assert answer(added=[("A", SUB)]) == f"✅ Signed up **A** for {name} in **{SUB}**."
    assert answer(added=[("A", None), ("B", None)]) == f"✅ Signed up **A**, **B** for {name}."
    assert answer(added=[("A", OUT)]) == f"✅ **A** is down as **{OUT}** for {name}."
    assert answer(moved=[("A", OUT), ("B", OUT), ("C", OUT)]) == (
        f"✅ **A**, **B** and **C** are down as **{OUT}** for {name}."
    )
    assert answer(moved=[("A", SUB)]) == f"✅ Moved **A** to **{SUB}**."
    assert answer(unchanged=[("A", OUT)]) == f"✅ **A** is already down as **{OUT}** for {name}."
    assert answer(unchanged=[("A", SUB), ("B", None)]) == f"✅ Already signed up: **A** ({SUB}), **B**."


async def command(db, rid, name, *options, user_id=ME):
    """What /roster <name> says."""
    cog = cog_mod.Rosters(FakeBot(db))
    it = FakeInteraction(cog.bot, user_id)
    await getattr(cog, name).callback(cog, it, str(rid), *options)
    return it.followup.sent[-1][1]["embed"] if it.followup.sent else it.original_edits[-1]["embed"]


async def test_the_signup_command_says_what_was_chosen(db, january):
    for group, said in (
        (OUT, "**Alice** is down as **Not participating** for **January CWL**."),
        (SUB, "Moved **Alice** to **Available to sub**."),
    ):
        assert (await command(db, january, "signup_cmd", "#PQL", group)).description == f"✅ {said}"


@pytest.fixture
def logged(monkeypatch):
    posts = []

    async def server_log(bot, guild_id, kind, embed):
        posts.append(embed)

    monkeypatch.setattr(views, "send_server_log", server_log)
    return posts


async def test_the_log_says_what_a_member_chose(db, january, logged):
    for group, line, color in (
        (SUB, "▲ **Alice** signed up: **Available to sub**", discord.Color.green()),
        (SEVEN, "**Alice** moved to Available all 7 days", discord.Color.blue()),
        (
            OUT,
            "**Alice** answered **Not participating**, was in **Available all 7 days**",
            discord.Color.blue(),
        ),
        (SUB, "**Alice** moved to Available to sub", discord.Color.blue()),
    ):
        await command(db, january, "signup_cmd", "#PQL", group)
        assert logged[-1].description == f"{line}\nby <@{ME}>" and logged[-1].color == color
    await command(db, january, "optout_cmd", "#PQL")
    assert logged[-1].description == f"▼ **Alice** left, was in **Available to sub**\nby <@{ME}>"
    assert logged[-1].color == discord.Color.red()
    await command(db, january, "signup_cmd", "#PQL", OUT)
    assert logged[-1].description == f"**Alice** answered **Not participating**\nby <@{ME}>"
    assert logged[-1].color == discord.Color.blue() and len(logged) == 6  # one post for each answer


async def test_the_log_says_who_was_removed_and_from_where(db, two_accounts, logged):
    await add_player(db, "#2QQ", name="Zoe", link=OTHER)
    await add_player(db, "#2YY", name="Lu", link=OTHER)
    for tag, group in (("#PQL", "Confirmed"), ("#2PP", "Confirmed"), ("#2QQ", SUB), ("#2YY", OUT)):
        await put(db, two_accounts, tag, group)
    bot, roster = FakeBot(db), await repo.get_roster(db, two_accounts)
    tags = ["#PQL", "#2QQ", "#2PP", "#2YY"]
    await views.opt_out(bot, FakeGuild(), roster, tags, actor=FakeMember(LEADER))
    [post] = logged  # one post for one action
    assert post.description.splitlines() == [
        "▼ **Alice**, **Ber\\_ta** were removed, were in **Confirmed**",
        "▼ **Zoe** was removed, was in **Available to sub**",
        "**Lu** was removed, was in **Not participating**",  # nobody is missing in the lineup
        f"by <@{LEADER}>",
    ]
    assert post.color == discord.Color.red()


async def test_the_log_after_a_leader_added_players(db, january, logged):
    bot, roster = FakeBot(db), await repo.get_roster(db, january)
    g = await group_ids(db, january)
    for group, line in (
        ("Confirmed", "▲ **Alice** signed up: **Confirmed**"),
        (OUT, "**Alice** was put in **Not participating**"),  # it wasn't the player's answer
    ):
        await repo.remove_member(db, january, "#PQL")
        await views.signup(
            bot, FakeGuild(), roster, ["#PQL"], actor=FakeMember(LEADER), group_id=g[group], as_manager=True
        )
        assert logged[-1].description == f"{line}\nby <@{LEADER}>"


def test_a_long_log_post_still_fits():
    names = [f"Player{i:02}_{'x' * 5}" for i in range(65)]
    groups = [f"Group {i % 20} {'*' * 40}" for i in range(65)]
    roster = {"id": 4, "name": "CWL", "clan_tag": "#C", "max_members": 65}
    e = views.change_embed(roster, "removed", names, "<@1>", groups=groups)
    assert len(e.description) <= 4096 and e.description.endswith("\nby <@1>")


# ------------------------------------------------------------------ players added by a leader


async def manage_add(db, rid, tags, group=None):
    return await command(db, rid, "manage_add", tags, None, group, user_id=LEADER)


async def test_manage_add_without_a_group_leaves_players_free_to_change_it(db, two_accounts):
    said = await manage_add(db, two_accounts, "#PQL #2PP")
    assert said.description == f"✅ Signed up **Alice**, **Ber\\_ta** for **January CWL** in **{SEVEN}**."
    await command(db, two_accounts, "signup_cmd", "#PQL", OUT)
    assert await where(db, two_accounts) == {"#PQL": OUT, "#2PP": SEVEN}


async def test_manage_add_into_a_group_is_the_leaders_word(db, january):
    said = await manage_add(db, january, "#PQL", "Confirmed")
    assert said.description == "✅ Signed up **Alice** for **January CWL** in **Confirmed**."
    assert (await repo.get_member(db, january, "#PQL"))["placed_by_manager"] == 1


async def test_manage_add_where_every_group_is_for_managers(db, january):
    for gid in (await group_ids(db, january)).values():
        await repo.set_group_managers_only(db, gid, True)
    said = await manage_add(db, january, "#PQL")
    assert said.description == "✅ Signed up **Alice** for **January CWL** in **Confirmed**."


async def test_manage_add_leaves_who_is_on_the_roster_where_they_are(db, january):
    await put(db, january, "#PQL", OUT)
    assert (await manage_add(db, january, "#PQL")).description == (
        "✅ **Alice** is already down as **Not participating** for **January CWL**."
    )


def test_the_group_option_says_where_players_go_without_it():
    about = str(cog_mod.Rosters.manage_add._params["group"].description)
    assert "default" in about and len(about) <= 100


def test_a_green_answer_is_green():
    assert views.SignupResult(added=[("A", OUT)]).embed("X").color == SUCCESS
