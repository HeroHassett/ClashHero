"""/autorole list and /autorole disable: what is set up, short enough to read, and taking parts of it off."""

from types import SimpleNamespace as NS

import pytest
from discord import app_commands
from test_autorole_counts import OTHER, OUTSIDE, world
from test_autoroles import CLAN, ELDER, MEMBER, RoleCommands, Server, ServerRole

from clashhero.cogs import _base
from clashhero.cogs import autoroles as cog_mod
from clashhero.repos import autoroles as repo
from clashhero.repos.autoroles import Mapping
from clashhero.utils import ranked
from clashhero.utils.resolve import ResolveError

LEADER = 90


@pytest.fixture
def as_manager(monkeypatch):
    async def allowed(interaction, need):
        pass

    monkeypatch.setattr(cog_mod, "require", allowed)


def role(server, role_id):
    """The server's role with this id, made when it isn't there yet."""
    if role_id not in server.roles:
        data = {"id": role_id, "name": f"role {role_id}", "position": 1, "managed": False}
        server.roles[role_id] = ServerRole(guild=server, state=None, data=data)
    return server.roles[role_id]


async def parts(run):
    """{heading: its lines} of /autorole list."""
    await run("list")
    return {f.name: f.value.split("\n") for e in run.embeds for f in e.fields}


async def set_up(db, *rows):
    for kind, scope, key, role_id in rows:
        await repo.set_mapping(db, 1, kind, scope, key, role_id)


# ------------------------------------------------------------------ the list


async def test_what_most_servers_set_up_first_comes_first(db):
    _, run = await world(db)
    await set_up(
        db,
        ("builder_hall", "", "10", MEMBER),
        ("builder_league", "", "emerald league i", MEMBER),
        ("clan_role", CLAN, "admin", MEMBER),
        ("family", "", "guest", MEMBER),
        ("league", "", "titan league 25", MEMBER),
        ("town_hall", "", "18", MEMBER),
        ("trophy_band", "", "5000-5200", MEMBER),
        ("war", CLAN, "war", MEMBER),
    )
    assert list(await parts(run)) == [
        "Clan roles",
        "Family",
        "War lineup",
        "Town Hall",
        "Leagues",
        "Legend trophy bands",
        "Builder Hall",
        "Builder leagues",
        "Nicknames",
        "Settings",
    ]


async def test_clans_with_the_same_roles_share_one_block(db):
    server, run = await world(db)
    await db.add_guild_clan(1, OUTSIDE)
    for clan in (OUTSIDE, OTHER, CLAN):
        await run("clan-roles", clan=clan, leader=role(server, LEADER), co_leader=role(server, LEADER))
        await run("clan-roles", clan=clan, elder=server.roles[ELDER], everyone=server.roles[MEMBER])
    assert (await parts(run))["Clan roles"] == [
        f"**Alpha**, **Bravo**, **{OUTSIDE}**",  # in the server's own order
        "Leader, Co-Leader → <@&90>",
        "Elder → <@&51>",
        "Every rank → <@&50>",
    ]
    await run("clan-roles", clan=OTHER, elder=server.roles[MEMBER])
    assert (await parts(run))["Clan roles"] == [
        f"**Alpha**, **{OUTSIDE}**",
        "Leader, Co-Leader → <@&90>",
        "Elder → <@&51>",
        "Every rank → <@&50>",
        "",
        "**Bravo**",
        "Leader, Co-Leader → <@&90>",
        "Elder, Every rank → <@&50>",
    ]


async def test_everything_that_gives_the_same_role_is_on_one_line(db):
    server, run = await world(db)
    for level, role_id in ((17, ELDER), (18, MEMBER), (16, ELDER)):
        await run("town-hall", level=level, role=server.roles[role_id])
    for clan in (OTHER, CLAN):
        await run("wars", clan=clan, role=server.roles[MEMBER])
    roles = {"family_role": server.roles[MEMBER], "guest_role": server.roles[ELDER]}
    await run("family", **roles, account_linked_role=server.roles[MEMBER])
    page = await parts(run)
    assert page["Town Hall"] == ["TH **18** → <@&50>", "TH **17**, TH **16** → <@&51>"]
    assert page["War lineup"] == ["⚔️ **Alpha**, **Bravo** → <@&50>"]
    assert page["Family"] == ["**Family**, **Account linked** → <@&50>", "**Guest** → <@&51>"]


async def test_leagues_are_ordered_and_spelled_as_in_the_game(db):
    server, run = await world(db)
    for n, league in enumerate(
        ["Witch League 18", "Old League", "Legend League II", "P.E.K.K.A League 24", "legend i"]
    ):
        await run("leagues", league=league, role=role(server, 200 + n))
    assert (await parts(run))["Leagues"] == [
        "**Legend League I** → <@&204>",
        "**Legend League II** → <@&202>",
        "**P.E.K.K.A League 24** → <@&203>",
        "**Witch League 18** → <@&200>",
        "**Old League** → <@&201>",  # no such league any more
    ]


async def test_whether_the_roles_update_is_the_first_thing_said(db):
    server, run = await world(db)
    await run("town-hall", level=18, role=server.roles[MEMBER])
    assert await run("list") == "✅ Roles update by themselves every 10 minutes."
    assert (await parts(run))["Settings"] == [
        "Take away a role that no longer fits: **at once**",
        "People without a linked account keep their roles: **off**",
        "Town Hall and league roles also for accounts outside your clans: **off**",
        "Clan and family leader roles only for verified accounts: **off**",
    ]
    await run("config", auto_update=False)
    assert await run("list") == (
        "⚠️ Updates are off: roles only change when somebody links an account or you run "
        "`/autorole refresh everyone:True`. To switch them on: `/autorole config auto_update:True`"
    )


async def test_war_roles_go_on_while_updates_are_off(db):
    server, run = await world(db)
    await run("wars", clan=OTHER, role=server.roles[MEMBER])
    assert await run("list") == "✅ Roles update by themselves every 10 minutes."
    still = "⚔️ War roles still follow the wars."
    assert (await run("config", auto_update=False)).split("\n")[3] == still
    assert (await run("list")).split("\n")[1:] == [still]
    await db.remove_guild_clan(1, OTHER)  # its wars don't count here any more
    assert still not in await run("list")


async def test_with_nothing_set_up_the_list_says_how_to_start(db):
    run = RoleCommands(db, Server())
    assert await run("list") == (
        "No autoroles yet. Start with `/autorole clan-roles` or `/autorole town-hall`."
    )
    assert list(await parts(run)) == ["Nicknames", "Settings"]


def test_a_very_long_list_is_shown_whole():
    """50 clans with the same roles, and one role for every league: more than one line may hold."""
    clans = {f"#C{i}": f"**A long clan name {i}**" for i in range(50)}
    maps = [Mapping("clan_role", tag, "admin", ELDER) for tag in clans]
    maps += [Mapping("league", "", league.lower(), MEMBER) for league in ranked.LEAGUE_TIERS]
    settings = dict.fromkeys(repo._SETTING_COLUMNS)
    embeds = _base.section_embeds("Autoroles", cog_mod.list_sections(maps, clans, settings))
    text = "\n".join(f.value for e in embeds for f in e.fields)
    assert all(name in text for name in [*clans.values(), *(f"**{lg}**" for lg in ranked.LEAGUE_TIERS)])
    assert text.count("→") == 2  # the role is named once, after the last one


DELETED = "⚠️ **1** autorole gives a role that was deleted in Discord. Set it up again with another role."


async def test_a_role_deleted_in_discord_is_named(db, as_manager):
    server, run = await world(db)
    await run("town-hall", level=18, role=role(server, 90))
    await run("town-hall", level=17, role=server.roles[ELDER])
    for command, options in (("list", {}), ("refresh", {}), ("refresh", {"everyone": True})):
        assert "deleted" not in await run(command, **options)
    del server.roles[90]
    assert (await parts(run))["Town Hall"] == ["TH **18** → ⚠️ **a deleted role**", "TH **17** → <@&51>"]
    for command, options in (("list", {}), ("refresh", {}), ("refresh", {"everyone": True})):
        assert (await run(command, **options)).split("\n")[-1] == DELETED
    await run("town-hall", level=16, role=role(server, 91))
    del server.roles[91]
    assert (await run("list")).split("\n")[-1] == (
        "⚠️ **2** autoroles give roles that were deleted in Discord. Set them up again with other roles."
    )
    for level in (16, 18):
        await run("town-hall", level=level, role=server.roles[ELDER])
    assert "deleted" not in await run("list")


@pytest.mark.parametrize("name", ["*Stars*", "_x_", "~~gone~~"])
async def test_a_clans_name_cant_change_the_look_of_the_list(db, name):
    server, run = await world(db)
    await db.execute("UPDATE clans SET name = ? WHERE clan_tag = ?", (name, CLAN))
    await run("clan-roles", clan=CLAN, elder=server.roles[ELDER])
    first = (await parts(run))["Clan roles"][0]
    assert first == "**" + name.replace("*", "\\*").replace("_", "\\_").replace("~", "\\~") + "**"


# ------------------------------------------------------------------ /autorole disable


KIND = {value: app_commands.Choice(name=name, value=value) for value, name in cog_mod.KIND_LABEL.items()}


async def left(db):
    """What is still set up, as (kind, clan, key)."""
    return [(m["kind"], m["scope"], m["key"]) for m in await repo.get_mappings(db, 1)]


async def test_one_rank_of_one_clan_can_be_taken_off(db):
    server, run = await world(db)
    for clan in (CLAN, OTHER):
        await run("clan-roles", clan=clan, elder=server.roles[ELDER], everyone=server.roles[MEMBER])
    answer = await run("disable", kind=KIND["clan_role"], clan=CLAN, role=server.roles[ELDER])
    assert answer == "✅ Removed: **Alpha** · Elder → <@&51>"
    assert await left(db) == [
        ("clan_role", CLAN, "everyone"),
        ("clan_role", OTHER, "admin"),
        ("clan_role", OTHER, "everyone"),
    ]


async def test_one_family_role_can_be_taken_off(db):
    server, run = await world(db)
    await run("family", guest_role=server.roles[ELDER], family_role=server.roles[MEMBER])
    answer = await run("disable", kind=KIND["family"], role=server.roles[ELDER])
    assert answer == "✅ Removed: **Guest** → <@&51>"
    assert await left(db) == [("family", "", "family")]


async def test_a_war_role_taken_off_is_called_one(db):
    server, run = await world(db)
    await run("wars", clan=CLAN, role=server.roles[ELDER])
    answer = await run("disable", kind=KIND["war"])
    assert answer == "✅ Removed: **Alpha** · War lineup → <@&51>"


async def test_several_at_once_are_listed_like_in_the_list(db):
    server, run = await world(db)
    for clan in (CLAN, OTHER):
        await run("clan-roles", clan=clan, elder=server.roles[ELDER], everyone=server.roles[MEMBER])
    assert await run("disable", kind=KIND["clan_role"]) == (
        "✅ Removed **4** autoroles (Clan roles):\n**Alpha**, **Bravo**\nElder → <@&51>\nEvery rank → <@&50>"
    )
    assert await left(db) == []


async def test_a_great_many_at_once_are_only_counted(db):
    server, run = await world(db)
    for n, league in enumerate(ranked.LEAGUE_TIERS):
        await run("leagues", league=league, role=role(server, 200 + n))
    n = len(ranked.LEAGUE_TIERS)
    assert await run("disable", kind=KIND["league"]) == f"✅ Removed **{n}** autoroles (Leagues)."


async def test_the_autoroles_of_a_removed_clan_can_be_taken_off(db):
    server, run = await world(db)
    for clan in (CLAN, OTHER):
        await run("clan-roles", clan=clan, elder=server.roles[ELDER])
    await db.remove_guild_clan(1, OTHER)
    asking = NS(client=NS(db=db), guild_id=1)
    choices = await run.cog._disable_clan_autocomplete(asking, "")
    assert [(c.name, c.value) for c in choices] == [
        (f"Alpha ({CLAN})", CLAN),
        (f"Bravo ({OTHER}) (removed)", OTHER),
    ]
    assert [c.value for c in await run.cog._disable_clan_autocomplete(asking, "brav")] == [OTHER]
    answer = await run("disable", kind=KIND["clan_role"], clan=OTHER.lower())
    assert answer == "✅ Removed: **Bravo** (removed) · Elder → <@&51>"
    assert await left(db) == [("clan_role", CLAN, "admin")]


async def test_a_clan_nobody_set_up_is_still_refused(db):
    _, run = await world(db)
    with pytest.raises(ResolveError, match="isn't linked to this server"):
        await run("disable", kind=KIND["clan_role"], clan=OUTSIDE)


async def test_nothing_to_take_off_is_no_success(db):
    server, run = await world(db)
    await run("clan-roles", clan=CLAN, elder=server.roles[ELDER])
    for options in (
        {"kind": KIND["town_hall"]},
        {"kind": KIND["clan_role"], "clan": OTHER},
        {"kind": KIND["clan_role"], "role": server.roles[MEMBER]},
    ):
        with pytest.raises(ResolveError) as e:
            await run("disable", **options)
        assert str(e.value) == "There was nothing to remove."
    assert await left(db) == [("clan_role", CLAN, "admin")]
