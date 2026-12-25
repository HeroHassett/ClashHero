"""The numbers in the answers of /autorole are the people the next update really takes a role from.

Every kind of autorole and every setting is set here, the answer is read, the update runs, and the two
are compared: the bot must never say 2 when 10 people lose their role."""

import re
from collections import Counter
from datetime import datetime, timedelta

import pytest
from discord import app_commands
from test_autoroles import (
    CLAN,
    ELDER,
    MEMBER,
    RoleCommands,
    Server,
    ServerRole,
    Tomorrow,
    role_ids,
)

from clashhero.cogs import autoroles as cog_mod
from clashhero.repos import autoroles as repo

OTHER, OUTSIDE = "#C8P", "#C9Q"  # another clan of the server, and one that isn't on it
TH18, LEGENDS, GUEST = 80, 81, 82

# Discord user, account, clan, rank, Town Hall, trophies, verified. The leagues follow the trophies.
ACCOUNTS = [
    (11, "#A11", CLAN, "admin", 18, 5300, False),
    (12, "#A12", CLAN, "coLeader", 17, 5100, True),
    (13, "#A13", CLAN, "member", 18, 4000, False),
    (14, "#A14", OTHER, "admin", 18, 5300, True),
    (15, "#A15", OTHER, "leader", 17, 4000, False),
    (16, "#A16", OUTSIDE, "admin", 18, 5300, True),
    (17, "#A17", CLAN, "member", 16, 4000, False),  # two accounts, one in each clan
    (17, "#A18", OTHER, "admin", 18, 5300, False),
    (18, "#A19", None, None, 18, 5300, False),
]
PEOPLE = range(10, 20)  # 10 has no linked account, 19 is a bot


async def world(db, *roles):
    """Server 1 with two clans; everybody has these ``roles``, by hand."""
    server = Server()
    for rid in (TH18, LEGENDS, GUEST):
        server.roles[rid] = ServerRole(
            guild=server, state=None, data={"id": rid, "name": f"role {rid}", "position": 1, "managed": False}
        )
    for user_id in PEOPLE:
        server.add(user_id, *roles, bot=user_id == 19)
    for tag, name in ((CLAN, "Alpha"), (OTHER, "Bravo")):
        await db.add_guild_clan(1, tag)
        await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES (?, ?, 'x')", (tag, name))
    for user_id, tag, clan, rank, th, trophies, verified in ACCOUNTS:
        await db.link_player(tag, user_id, verified=verified)
        await db.execute(
            "INSERT INTO players (player_tag, name, clan_tag, clan_role, town_hall, builder_hall, trophies, "
            "league, builder_league, updated_at) VALUES (?, 'x', ?, ?, ?, 10, ?, ?, 'Emerald League I', 'x')",
            (tag, clan, rank, th, trophies, "Legend League I" if trophies > 5000 else "Titan League 25"),
        )
    return server, RoleCommands(db, server)


def numbers(answer):
    """({role: who loses it}, {role: who has it}, {role: who keeps it}), as the answer says."""
    lose = re.findall(r"^<@&(\d+)> \*\*(\d+)\*\* of (\d+)$", answer, re.M)
    keep = re.findall(r"^<@&(\d+)> \*\*(\d+)\*\*$", answer, re.M)
    keep += [(r, n) for n, r in re.findall(r"\*\*(\d+)\*\* (?:person keeps|people keep) <@&(\d+)>", answer)]
    return (
        {int(r): int(n) for r, n, _ in lose},
        {int(r): int(n) for r, _, n in lose},
        {int(r): int(n) for r, n in keep},
    )


def holders(server):
    """{role: how many people have it}; a bot is nobody."""
    return Counter(rid for m in server.members if not m.bot for rid in role_ids(m))


async def update(run, monkeypatch, delay=0):
    """The next update; with a removal delay also the one after it's over."""
    await run.cog.sync_guild(run.server)
    if delay:
        monkeypatch.setattr(cog_mod, "datetime", Tomorrow)
        await run.cog.sync_guild(run.server)


async def as_announced(run, monkeypatch, command, *, delay=0, **options):
    """Runs the command, then the update, and checks every number in the answer. Returns the answer."""
    before = holders(run.server)
    answer = await run(command, **options)
    lose, had, keep = numbers(answer)
    assert had == {rid: before[rid] for rid in lose}
    await update(run, monkeypatch, delay)
    after = holders(run.server)
    assert lose == {rid: n for rid in before if (n := before[rid] - after[rid]) > 0}
    managed = repo.managed_roles([repo.Mapping.from_row(r) for r in await repo.get_mappings(run.db, 1)])
    assert keep == {rid: after[rid] for rid in keep} and not keep.keys() & managed
    return answer


# Every kind of autorole that the update gives and takes: (command, the option with the role, others).
KINDS = [
    ("clan-roles", "leader", {"clan": CLAN}),
    ("clan-roles", "co_leader", {"clan": CLAN}),
    ("clan-roles", "elder", {"clan": CLAN}),
    ("clan-roles", "member", {"clan": CLAN}),
    ("clan-roles", "everyone", {"clan": CLAN}),
    ("town-hall", "role", {"level": 18}),
    ("builder-hall", "role", {"level": 10}),
    ("leagues", "role", {"league": "Legend League I"}),
    ("leagues", "role", {"min_trophies": 5000, "max_trophies": 5200}),
    ("builder-leagues", "role", {"league": "Emerald League I"}),
    ("family", "family_role", {}),
    ("family", "exclusive_family_role", {}),
    ("family", "guest_role", {}),
    ("family", "verified_role", {}),
    ("family", "account_linked_role", {}),
    ("family", "family_leaders_role", {}),
]
SETTINGS = [
    {},
    {"allow_not_linked": 1},
    {"allow_non_family": 1},
    {"only_verified_clan_roles": 1},
    {"removal_delay_hours": 24},
    {"allow_not_linked": 1, "allow_non_family": 1, "only_verified_clan_roles": 1},
]


@pytest.mark.parametrize("settings", SETTINGS, ids=lambda s: "+".join(s) or "as they come")
@pytest.mark.parametrize(("command", "option", "others"), KINDS)
async def test_the_number_is_the_people_who_lose_the_role(db, monkeypatch, command, option, others, settings):
    server, run = await world(db, MEMBER)
    await repo.update_settings(db, 1, **settings)
    delay = settings.get("removal_delay_hours", 0)
    options = {option: server.roles[MEMBER], **others}
    answer = await as_announced(run, monkeypatch, command, delay=delay, **options)
    if not settings:
        assert numbers(answer)[0]  # somebody loses it in every one of these
    assert ("no linked account" in answer) == ("allow_not_linked" not in settings)


# ------------------------------------------------------------------ settings, changed and removed autoroles


async def set_up(run):
    """Autoroles of several kinds, already given to the people they fit."""
    roles = run.server.roles
    await run("clan-roles", clan=CLAN, everyone=roles[MEMBER], elder=roles[ELDER])
    await run("clan-roles", clan=OTHER, everyone=roles[MEMBER])
    await run("town-hall", level=18, role=roles[TH18])
    await run("leagues", league="Legend League I", role=roles[LEGENDS])
    await run("family", guest_role=roles[GUEST])
    await run.cog.sync_guild(run.server)


@pytest.mark.parametrize(
    ("stored", "command", "options"),
    [
        ({"allow_not_linked": 1}, "config", {"allow_not_linked": False}),
        ({"allow_non_family": 1}, "config", {"allow_non_family": False}),
        ({}, "config", {"only_verified": True}),
        ({}, "clan-roles", {"clan": CLAN, "only_verified": True}),
        ({"allow_non_family": 1}, "config", {"allow_non_family": False, "only_verified": True}),
    ],
)
async def test_a_setting_that_takes_roles_away_says_so(db, monkeypatch, stored, command, options):
    server, run = await world(db, MEMBER)
    await repo.update_settings(db, 1, **stored)
    await set_up(run)
    assert numbers(await as_announced(run, monkeypatch, command, **options))[0]


@pytest.mark.parametrize(
    "options", [{"allow_not_linked": True}, {"allow_non_family": True}, {"removal_delay_hours": 48}]
)
async def test_a_setting_that_takes_nothing_doesnt_warn(db, monkeypatch, options):
    _, run = await world(db, MEMBER)
    await set_up(run)
    assert "⚠️" not in await as_announced(run, monkeypatch, "config", **options)


async def test_switching_updates_on_says_who_loses_a_role_then(db, monkeypatch):
    _, run = await world(db, MEMBER, TH18)
    await repo.update_settings(db, 1, auto_update=0)
    await run("town-hall", level=18, role=run.server.roles[TH18])
    lose, *_ = numbers(await as_announced(run, monkeypatch, "config", auto_update=True))
    assert lose == {TH18: 5}


async def test_a_shorter_delay_says_who_loses_a_role_now(db, monkeypatch):
    _, run = await world(db, TH18)
    await repo.update_settings(db, 1, removal_delay_hours=24)
    await run("town-hall", level=18, role=run.server.roles[TH18])
    await run.cog.sync_guild(run.server)  # the ones it doesn't fit have a day left
    lose, *_ = numbers(await as_announced(run, monkeypatch, "config", removal_delay_hours=0))
    assert lose == {TH18: 5}


@pytest.fixture
def later(monkeypatch):
    """Moves the update's clock on by so many hours."""

    class Clock(datetime):
        ahead = timedelta()

        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + cls.ahead

    def move(hours):
        Clock.ahead += timedelta(hours=hours)

    monkeypatch.setattr(cog_mod, "datetime", Clock)
    return move


async def somebody_waits(db, later):
    """@Member is for Town Hall 18 and goes a day after it stops fitting: five people have waited for 20
    hours of it."""
    server, run = await world(db, MEMBER)
    await repo.update_settings(db, 1, removal_delay_hours=24)
    await run("town-hall", level=18, role=server.roles[MEMBER])
    await run.cog.sync_guild(server)
    later(20)
    await run.cog.sync_guild(server)
    return run


@pytest.mark.parametrize(
    ("steps", "hours"),
    [
        ([("config", {"removal_delay_hours": 72})], 72),
        ([("config", {"removal_delay_hours": 12})], 12),
        ([("town-hall", {"level": 17, "role": MEMBER})], 24),
        ([("town-hall", {"level": 18}), 72, ("town-hall", {"level": 18, "role": MEMBER})], 24),
        ([("config", {"allow_not_linked": True}), 336, ("config", {"allow_not_linked": False})], 24),
    ],
    ids=["longer delay", "shorter delay", "another level", "off and on again", "left alone for two weeks"],
)
async def test_whoever_waits_already_loses_the_role_when_the_answer_says(db, later, steps, hours):
    """``steps``: commands, and the hours that pass between them."""
    run = await somebody_waits(db, later)
    for step in steps:
        if isinstance(step, int):
            await run.cog.sync_guild(run.server)
            later(step)
            await run.cog.sync_guild(run.server)
        else:
            command, options = step
            roles = {"role": run.server.roles[options["role"]]} if "role" in options else {}
            answer = await run(command, **options | roles)
    assert f"⚠️ People who lose a role after **{hours}h**:\n" in answer
    lose, had, _ = numbers(answer)
    await run.cog.sync_guild(run.server)
    later(hours - 1)
    await run.cog.sync_guild(run.server)
    assert holders(run.server) == had
    later(1)
    await run.cog.sync_guild(run.server)
    assert holders(run.server) == {MEMBER: had[MEMBER] - lose[MEMBER]}


async def test_whoever_waits_already_keeps_the_role_at_the_first_refresh_by_hand(db, later):
    run = await somebody_waits(db, later)
    answer = await run("config", auto_update=False)
    assert "⚠️ People who lose a role when you run `/autorole refresh everyone:True` twice, at least" in answer
    later(48)
    await run.cog.sync_guild(run.server)
    assert holders(run.server) == {MEMBER: 9}
    later(24)
    await run.cog.sync_guild(run.server)
    assert holders(run.server) == {MEMBER: 4}


@pytest.mark.parametrize("role", [LEGENDS, None])
async def test_a_role_nobody_looks_after_any_more_is_kept(db, monkeypatch, role):
    """Changed to another role, or taken off: the update leaves the old one with everybody who has it."""
    server, run = await world(db)
    await run("town-hall", level=18, role=server.roles[TH18])
    await run.cog.sync_guild(server)
    answer = await as_announced(run, monkeypatch, "town-hall", level=18, role=server.roles.get(role))
    assert answer.split("\n")[-1] == "⚠️ **4** people keep <@&80> until you take it from them."


async def test_one_person_keeps_a_role(db):
    server, run = await world(db)
    server.get_member(13).roles = [server.roles[TH18]]
    await run("town-hall", level=18, role=server.roles[TH18])
    answer = await run("town-hall", level=18)
    assert answer.split("\n")[-1] == "⚠️ **1** person keeps <@&80> until you take it from them."


async def test_several_roles_that_are_kept_share_one_heading(db, monkeypatch):
    server, run = await world(db)
    given = {"clan": CLAN, "elder": server.roles[ELDER], "everyone": server.roles[MEMBER]}
    await run("clan-roles", **given)
    await run.cog.sync_guild(server)
    new = {"clan": CLAN, "elder": server.roles[TH18], "everyone": server.roles[LEGENDS]}
    answer = await as_announced(run, monkeypatch, "clan-roles", **new)
    assert answer.split("\n\n")[1] == (
        "⚠️ People who keep a role until you take it from them:\n<@&50> **4**\n<@&51> **1**"
    )


@pytest.mark.parametrize("role", [LEGENDS, None])
async def test_a_role_another_autorole_still_gives_is_taken(db, monkeypatch, role):
    """@Member came with Town Hall 18 or with the clan: now only the clan gives it."""
    server, run = await world(db, MEMBER)
    await run("clan-roles", clan=CLAN, everyone=server.roles[MEMBER])
    await run("town-hall", level=18, role=server.roles[MEMBER])
    await run.cog.sync_guild(server)
    answer = await as_announced(run, monkeypatch, "town-hall", level=18, role=server.roles.get(role))
    lose, had, keep = numbers(answer)
    assert (lose, had, keep) == ({MEMBER: 1}, {MEMBER: 5}, {})


@pytest.mark.parametrize(("command", "option", "others"), KINDS)
async def test_disabling_says_who_keeps_the_role(db, monkeypatch, command, option, others):
    server, run = await world(db, MEMBER)
    await run(command, **{option: server.roles[MEMBER]}, **others)
    await run.cog.sync_guild(server)
    had = holders(server)[MEMBER]
    kind = (await repo.get_mappings(db, 1))[0]["kind"]
    choice = app_commands.Choice(name=cog_mod.KIND_LABEL[kind], value=kind)
    answer = await as_announced(run, monkeypatch, "disable", kind=choice)
    assert numbers(answer) == ({}, {}, {MEMBER: had} if had else {})


async def test_disabling_says_who_loses_a_role_that_comes_with_something_else_too(db, monkeypatch):
    """Only the clan of two that keeps its roles still gives @Member."""
    server, run = await world(db, MEMBER)
    for clan in (CLAN, OTHER):
        await run("clan-roles", clan=clan, everyone=server.roles[MEMBER])
    await run.cog.sync_guild(server)
    choice = app_commands.Choice(name="Clan roles", value="clan_role")
    answer = await as_announced(run, monkeypatch, "disable", kind=choice, clan=OTHER)
    assert numbers(answer) == ({MEMBER: 2}, {MEMBER: 6}, {})


async def test_nobody_who_has_the_role_no_line(db):
    server, run = await world(db)
    await run("town-hall", level=18, role=server.roles[TH18])
    assert await run("town-hall", level=18) == "✅ TH **18** → removed."


# ------------------------------------------------------------------ what helps them keep it

EVERY_RANK = "For a role that every rank gets, use the option `everyone`."
NOT_LINKED = "To let them keep theirs: `/autorole config allow_not_linked:True`"


async def hints(run, **options):
    """The lines below the numbers in the answer of /autorole clan-roles for the clan."""
    answer = await run("clan-roles", clan=CLAN, **options)
    warning = next((part for part in answer.split("\n\n") if part.startswith("⚠️ People who lose")), "")
    return [line for line in warning.split("\n")[1:] if not line.startswith("<@&")]


async def test_the_option_member_isnt_for_every_rank(db):
    """The trap: ``member`` is the rank Member. The Elder and the Co-Leader of the clan lose the role."""
    server, run = await world(db, MEMBER)
    lines = await hints(run, member=server.roles[MEMBER])
    assert lines[0] == f"**2** of them are Elders or higher in the clan. {EVERY_RANK}"
    # Not when every rank has a role already, or when they'd need a verified account too.
    assert EVERY_RANK not in " ".join(await hints(run, everyone=server.roles[ELDER]))


async def test_the_hint_counts_only_whom_it_helps(db):
    server, run = await world(db, MEMBER)
    await repo.update_settings(db, 1, only_verified_clan_roles=1)
    lines = await hints(run, member=server.roles[MEMBER])
    assert lines[0] == f"**1** of them is an Elder or higher in the clan. {EVERY_RANK}"


async def test_people_in_a_clan_without_autoroles_are_pointed_out(db):
    server, run = await world(db, MEMBER)
    lines = await hints(run, everyone=server.roles[MEMBER])
    assert lines == [
        "**2** of them play in another of your clans: set the roles up there too.",
        f"**1** has no linked account. {NOT_LINKED}",
    ]
    await run("clan-roles", clan=OTHER, everyone=server.roles[ELDER])  # now it's set up, differently
    assert await hints(run, everyone=server.roles[MEMBER]) == lines[1:]


async def test_only_the_rank_the_role_is_for_counts_in_another_clan(db):
    server, run = await world(db, ELDER)
    lines = await hints(run, elder=server.roles[ELDER])
    # 14 and 17 are Elders over there; 15 is the Leader, whom the same set-up wouldn't help.
    assert lines[0] == "**2** of them play in another of your clans: set the roles up there too."


async def test_people_who_may_keep_their_roles_arent_mentioned(db):
    server, run = await world(db, MEMBER)
    await repo.update_settings(db, 1, allow_not_linked=1)
    assert "no linked account" not in await run("town-hall", level=18, role=server.roles[MEMBER])
    answer = await run("config", allow_not_linked=False)
    assert numbers(answer)[0] == {MEMBER: 5} and NOT_LINKED not in answer  # it was just switched off


async def test_many_roles_are_cut_short(db):
    """Every role of the server at once: the answer has to fit into one message."""
    server, run = await world(db)
    everybody = [m for m in server.members if not m.bot]
    for i in range(100, 140):
        server.roles[i] = ServerRole(
            guild=server, state=None, data={"id": i, "name": f"role {i}", "position": 1, "managed": False}
        )
        await repo.set_mapping(db, 1, "trophy_band", "", f"{i}-{i}", i)
        for m in everybody[: 1 + i % 5]:
            m.roles.append(server.roles[i])
    await repo.update_settings(db, 1, auto_update=0)
    answer = await run("config", auto_update=True)
    lines = answer[answer.index("⚠️") :].split("\n")
    assert [n for *_, n in (line.split(" ") for line in lines[1:4])] == ["5", "5", "5"]  # the most first
    assert len([line for line in lines if line.startswith("<@&")]) == 20
    assert "and **20** more roles" in lines
