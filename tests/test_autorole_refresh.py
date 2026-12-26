"""/autorole refresh and /nickname preview: what was done, or why nothing was; and one update of a server
at a time, however long it takes."""

import asyncio
from datetime import datetime

import pytest
from discord import Permissions
from test_autorole_counts import LEGENDS, TH18, holders, world
from test_autoroles import CLAN, ELDER, LEADER, MEMBER, RoleCommands, Server, three_members

from clashhero.cogs import autoroles as cog_mod
from clashhero.repos import autoroles as repo
from clashhero.utils.resolve import ResolveError

NOBODY, MIA, OUTSIDER, BOT = 10, 11, 16, 19  # Mia is an Elder with Town Hall 18
OWNER = 5
NO_LINK = "No linked account, so no role fits. Link one with `/link create`."


@pytest.fixture(autouse=True)
def as_manager(monkeypatch):
    async def allowed(interaction, scope="bot"):
        return None

    monkeypatch.setattr(cog_mod, "require", allowed)


@pytest.fixture
async def run(db):
    """Elders and Town Hall 18 have a role."""
    server, run = await world(db)
    await run("clan-roles", clan=CLAN, elder=server.roles[ELDER])
    await run("town-hall", level=18, role=server.roles[TH18])
    return run


async def refresh(run, user_id):
    return (await run("refresh", user=run.server.get_member(user_id))).split("\n")


def give(run, user_id, *ids):
    run.server.get_member(user_id).roles = [run.server.roles[rid] for rid in ids]


# ------------------------------------------------------------------ one person


async def test_the_roles_given_and_taken_are_named(run):
    await run("town-hall", level=16, role=run.server.roles[MEMBER])
    give(run, MIA, MEMBER)
    assert await refresh(run, MIA) == ["✅ <@11> is up to date.", "▲ <@&51> <@&80>", "▼ <@&50>"]


async def test_roles_that_fit_already(run):
    await refresh(run, MIA)
    assert await refresh(run, MIA) == [
        "✅ Nothing to change for <@11>.",
        "The roles fit already: <@&51> <@&80>",
    ]


async def test_nobody_linked_an_account(run):
    assert await refresh(run, NOBODY) == ["✅ Nothing to change for <@10>.", NO_LINK]
    give(run, NOBODY, ELDER)
    assert await refresh(run, NOBODY) == ["✅ <@10> is up to date.", "▼ <@&51>", NO_LINK]
    await run("config", allow_not_linked=True)
    assert await refresh(run, NOBODY) == [
        "✅ Nothing to change for <@10>.",
        "No linked account, so the roles stay as they are.",
    ]


async def test_no_role_is_for_the_linked_accounts(run):
    assert await refresh(run, OUTSIDER) == [
        "✅ Nothing to change for <@16>.",
        "None of the roles set up fits the linked accounts.",
    ]


async def test_a_bot(run):
    assert await refresh(run, BOT) == [
        "✅ Nothing to change for <@19>.",
        "Bots don't get roles or nicknames from me.",
    ]


async def test_war_roles_dont_come_with_a_refresh(db):
    server, run = await world(db)
    await run("wars", clan=CLAN, role=server.roles[MEMBER])
    assert await refresh(run, MIA) == [
        "✅ Nothing to change for <@11>.",
        "War roles come with the clan's wars, not with a refresh.",
    ]


async def test_a_role_that_fits_but_cant_be_given_isnt_said_not_to_fit(run):
    """Both roles moved above the bot's own since: the reason is below, and it's the only one."""
    for role_id in (ELDER, TH18):
        run.server.roles[role_id].position = 20
    first, *notes = await refresh(run, MIA)
    assert first == "✅ Nothing I can change for <@11>."
    assert len(notes) == 1 and notes[0].startswith("⚠️ I can't give <@&51>, <@&80>")


@pytest.fixture
def cant_give(run):
    """The role for Town Hall 18 was moved above the bot's own. Returns the line that says so."""
    run.server.roles[TH18].position = 20
    return (
        "⚠️ I can't give <@&80>: it's above my own role <@&60>. Move my role above it in Server Settings, "
        "Roles, then try again."
    )


async def test_who_misses_a_role_the_bot_cant_give_isnt_up_to_date(run, cant_give):
    assert await refresh(run, MIA) == ["✅ I changed what I could for <@11>.", "▲ <@&51>", cant_give]
    assert await refresh(run, MIA) == [
        "✅ Nothing I can change for <@11>.",
        "The other roles fit already: <@&51>",
        cant_give,
    ]


async def test_a_role_the_bot_cant_take_is_no_reason_to_be_up_to_date(run, cant_give):
    give(run, NOBODY, TH18)
    assert await refresh(run, NOBODY) == ["✅ Nothing I can change for <@10>.", NO_LINK, cant_give]


async def test_a_role_that_cant_be_given_is_nothing_to_somebody_it_doesnt_fit(run, cant_give):
    assert await refresh(run, OUTSIDER) == [
        "✅ Nothing to change for <@16>.",
        "None of the roles set up fits the linked accounts.",
        cant_give,
    ]


async def test_somebody_who_had_the_role_before_it_was_moved_misses_nothing(run, cant_give):
    give(run, MIA, ELDER, TH18)
    assert await refresh(run, MIA) == [
        "✅ Nothing to change for <@11>.",
        "The roles fit already: <@&80> <@&51>",
        cant_give,
    ]


@pytest.mark.parametrize(
    ("auto_update", "line"),
    [(True, "⏱️ <@&51> goes <t:{}:R>"), (False, "⏱️ <@&51> can go <t:{}:R>: refresh again then")],
)
async def test_roles_that_wait_for_the_removal_delay_are_named(run, db, auto_update, line):
    await run("config", removal_delay_hours=24, auto_update=auto_update)
    give(run, NOBODY, ELDER)
    answer = await refresh(run, NOBODY)
    due = await db.fetchval("SELECT remove_after FROM autorole_pending_removals WHERE user_id = ?", (NOBODY,))
    waiting = line.format(int(datetime.fromisoformat(due).timestamp()))
    assert answer == ["✅ Nothing to change for <@10> yet.", waiting, NO_LINK]


async def test_a_waiting_role_isnt_said_to_fit(run):
    await run("config", removal_delay_hours=24)
    await run("town-hall", level=16, role=run.server.roles[MEMBER])
    give(run, MIA, MEMBER, ELDER, TH18)
    first, waiting, why = await refresh(run, MIA)
    assert first == "✅ Nothing to change for <@11> yet."
    assert waiting.startswith("⏱️ <@&50> goes <t:")
    assert why == "The other roles fit already: <@&51> <@&80>"


async def test_a_role_that_somebody_else_just_dealt_with_isnt_taken(run, monkeypatch):
    """Linking an account updates that person at the same time and calls the removal off."""
    await run("config", removal_delay_hours=24)
    give(run, NOBODY, ELDER, TH18)
    schedule = repo.schedule_removal

    async def then_called_off(db, guild_id, user_id, role_id, when):
        await schedule(db, guild_id, user_id, role_id, when)
        await repo.cancel_removals(db, guild_id, user_id, [ELDER])

    monkeypatch.setattr(repo, "schedule_removal", then_called_off)
    assert (await refresh(run, NOBODY))[1].startswith("⏱️ <@&80> goes <t:")


async def test_several_waiting_roles_go_together(run):
    await run("config", removal_delay_hours=24)
    give(run, NOBODY, ELDER, TH18)
    assert (await refresh(run, NOBODY))[1].startswith("⏱️ <@&51> <@&80> go <t:")


async def test_a_new_nickname_is_mentioned(run, db):
    await repo.update_settings(db, 1, nick_enabled=1, family_format="{NAME} | {TH}")
    give(run, MIA, ELDER, TH18)
    assert await refresh(run, MIA) == ["✅ <@11> is up to date.", "Nickname changed"]
    assert await refresh(run, MIA) == [
        "✅ Nothing to change for <@11>.",
        "The roles fit already: <@&51> <@&80>",
    ]


async def owner_with_an_account(run, db):
    owner = run.server.add(OWNER)
    await db.link_player("#A50", OWNER)
    await db.execute(
        "INSERT INTO players (player_tag, name, clan_tag, clan_role, town_hall, updated_at) "
        "VALUES ('#A50', 'Olga', ?, 'admin', 18, 'x')",
        (CLAN,),
    )
    return owner


STAYS = "⚠️ The nickname stays: "
OWNERS = STAYS + "Discord doesn't let bots rename the server's owner."
TOO_HIGH = STAYS + "I can only rename people whose highest role is below mine."


async def test_somebody_the_bot_cant_rename(run, db):
    await repo.update_settings(db, 1, nick_enabled=1, family_format="{NAME}")
    await owner_with_an_account(run, db)
    assert await refresh(run, OWNER) == ["✅ <@5> is up to date.", "▲ <@&51> <@&80>", OWNERS]
    assert await refresh(run, OWNER) == [
        "✅ Nothing to change for <@5>.",
        "The roles fit already: <@&51> <@&80>",
        OWNERS,
    ]
    give(run, MIA, LEADER, ELDER, TH18)
    assert (await refresh(run, MIA))[-1] == TOO_HIGH
    run.server.get_member(MIA).nick = "x"  # it's the right one already
    assert STAYS not in "".join(await refresh(run, MIA))


async def test_a_server_that_only_uses_nicknames(db):
    _, run = await world(db)
    await repo.update_settings(db, 1, nick_enabled=1, family_format="{NAME}")
    assert await refresh(run, MIA) == ["✅ <@11> is up to date.", "Nickname changed"]
    assert await refresh(run, MIA) == [
        "✅ Nothing to change for <@11>.",
        "The nickname fits already.",
    ]
    assert await refresh(run, NOBODY) == [
        "✅ Nothing to change for <@10>.",
        "No linked account, so the nickname stays as it is. Link one with `/link create`.",
    ]
    assert await refresh(run, OUTSIDER) == ["✅ Nothing to change for <@16>.", NO_FORMAT_FOR_OTHERS]
    give(run, 13, LEADER)
    assert await refresh(run, 13) == ["✅ Nothing to change for <@13>.", TOO_HIGH]


# ------------------------------------------------------------------ the preview of a nickname

NO_FORMAT_FOR_OTHERS = (
    "No format is set for people without an account in your clans: `/nickname config non_family_format:`"
)


async def preview(run, user_id):
    return (await run("nickname preview", user=run.server.get_member(user_id))).split("\n")


async def formats(db, **settings):
    await repo.update_settings(db, 1, **{"nick_enabled": 1, "family_format": "{NAME} | {TH}"} | settings)


async def test_the_preview_shows_the_name_as_it_will_be(run, db):
    """Signs that would change the look of the text have a backslash, which Discord doesn't show."""
    await formats(db)
    await db.execute("UPDATE players SET name = '*Mia*`_x_' WHERE player_tag = '#A11'")
    assert await preview(run, MIA) == ["<@11> → **\\*Mia\\*\\`\\_x\\_ \\| 18**"]
    await run("refresh", user=run.server.get_member(MIA))
    assert run.server.get_member(MIA).nick == "*Mia*`_x_ | 18"


async def test_the_preview_says_why_there_is_no_nickname(run, db):
    await repo.update_settings(db, 1, nick_enabled=1)
    assert await preview(run, MIA) == ["No format is set yet: `/nickname config`"]
    await formats(db)
    assert await preview(run, NOBODY) == [
        "<@10> has no linked account, so the nickname stays as it is.",
    ]
    assert await preview(run, OUTSIDER) == [NO_FORMAT_FOR_OTHERS]
    assert await preview(run, BOT) == ["Bots don't get roles or nicknames from me."]
    await db.execute("UPDATE autorole_settings SET family_format = NULL, non_family_format = '{NAME}'")
    assert await preview(run, MIA) == [
        "No format is set for people in your clans: `/nickname config family_format:`"
    ]


async def test_the_preview_doesnt_promise_a_nickname_discord_wont_let_it_set(run, db):
    await formats(db)
    await owner_with_an_account(run, db)
    assert await preview(run, OWNER) == ["<@5> → **Olga \\| 18**", OWNERS]
    give(run, MIA, LEADER)
    assert await preview(run, MIA) == ["<@11> → **x \\| 18**", TOO_HIGH]


async def test_the_preview_says_when_nicknames_are_off_or_not_allowed(run, db):
    await formats(db, nick_enabled=0)
    off = "Nicknames are **off**. To switch them on: `/nickname config enabled:True`"
    assert await preview(run, MIA) == ["<@11> → **x \\| 18**", off]
    await formats(db)
    run.server.me.guild_permissions = Permissions(manage_roles=True)
    assert await preview(run, MIA) == ["<@11> → **x \\| 18**", f"⚠️ {cog_mod.NO_NICKNAMES}"]


# ------------------------------------------------------------------ everybody


async def test_the_numbers_for_everybody_are_what_was_done(run, db):
    await repo.update_settings(db, 1, nick_enabled=1, family_format="{NAME}")
    for m in run.server.members:
        m.roles = [run.server.roles[ELDER]]
    before = holders(run.server)
    answer = (await run("refresh", everyone=True)).split("\n")
    after = holders(run.server)
    given = sum((after - before).values())
    taken = sum((before - after).values())
    renamed = sum(m.nick is not None for m in run.server.members)
    assert min(given, taken, renamed) > 1
    assert answer == [
        "✅ Everyone is up to date.",
        f"▲ **{given}** roles given · ▼ **{taken}** taken away",
        f"**{renamed}** nicknames changed",
    ]
    assert await run("refresh", everyone=True) == "✅ Everyone is up to date. There was nothing to change."


async def test_one_of_each_for_everybody(run, db):
    await run.cog.sync_guild(run.server)
    await repo.update_settings(db, 1, nick_enabled=1, family_format="{NAME}")
    for m in run.server.members:
        m.nick = "x"
    run.server.get_member(MIA).nick = None
    give(run, MIA, ELDER)
    assert (await run("refresh", everyone=True)).split("\n")[1:] == [
        "▲ **1** role given · ▼ **0** taken away",
        "**1** nickname changed",
    ]


@pytest.mark.parametrize("auto_update", [True, False])
async def test_waiting_roles_are_counted_for_everybody(run, auto_update):
    await run("config", removal_delay_hours=24, auto_update=auto_update)
    await run.cog.sync_guild(run.server)
    give(run, NOBODY, ELDER, TH18)
    answer = await run("refresh", everyone=True)
    assert answer.split("\n") == [
        "✅ Everyone is up to date.",
        "⏱️ **2** roles go when the removal delay is over."
        if auto_update
        else "⏱️ **2** roles can go when the removal delay is over: refresh again then.",
    ]


async def test_refreshing_everyone_says_how_many_discord_refused(db):
    server, _ = await three_members(db)
    await repo.set_mapping(db, 1, "town_hall", "", "18", MEMBER)
    answer = await RoleCommands(db, server)("refresh", everyone=True)
    assert answer.split("\n") == [
        "✅ Roles updated.",
        "▲ **2** roles given · ▼ **0** taken away",
        "⚠️ Discord refused the change for **1** person. Try again in a few minutes.",
    ]


def role_above(server):
    server.roles[TH18].position = 20


def role_deleted(server):
    del server.roles[TH18]


def no_manage_roles(server):
    server.me.guild_permissions = Permissions(manage_nicknames=True)


def no_manage_nicknames(server):
    server.me.guild_permissions = Permissions(manage_roles=True)


@pytest.mark.parametrize("trouble", [role_above, role_deleted, no_manage_roles, no_manage_nicknames])
async def test_not_everyone_is_up_to_date_while_the_bot_cant_do_something(run, db, trouble):
    await repo.update_settings(db, 1, nick_enabled=1, family_format="{NAME}")
    trouble(run.server)
    assert (await run("refresh", everyone=True)).startswith("✅ I changed what I could.\n")
    first, note = (await run("refresh", everyone=True)).split("\n")
    assert first == "✅ There was nothing I could change."
    assert note.startswith("⚠️ ")


async def test_nobody_is_up_to_date_with_nothing_set_up(db):
    run = RoleCommands(db, Server())
    for options in ({}, {"everyone": True}):
        with pytest.raises(ResolveError) as e:
            await run("refresh", **options)
        assert str(e.value) == cog_mod.NO_AUTOROLES


# ------------------------------------------------------------------ one update of a server at a time


class SlowDiscord:
    """Every role takes until ``go`` is set; counts what was asked for."""

    def __init__(self, server):
        self.go, self.asked = asyncio.Event(), []
        for m in server.members:
            m.add_roles = self.slowly(m, m.add_roles)

    def slowly(self, member, add_roles):
        async def change(*roles, reason=None):
            self.asked += [(member.id, r.id) for r in roles]
            await self.go.wait()
            await add_roles(*roles, reason=reason)

        return change


async def settle():
    for _ in range(50):
        await asyncio.sleep(0.001)


async def until(condition):
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.001)


async def test_a_refresh_that_takes_too_long_for_an_answer_gets_one_all_the_same(run, monkeypatch):
    monkeypatch.setattr(cog_mod, "ANSWER_WITHIN", 0.05)
    discord = SlowDiscord(run.server)
    answer = await asyncio.wait_for(run("refresh", everyone=True), 5)
    assert answer == (
        "⏱️ Still working: this server needs many role changes, and Discord takes them one after another. "
        "The rest follows on its own."
    )
    assert holders(run.server) == {}
    discord.go.set()
    await until(lambda: holders(run.server) == {ELDER: 1, TH18: 4})


async def test_the_ten_minute_update_leaves_out_a_server_being_refreshed(run):
    discord = SlowDiscord(run.server)
    refreshing = asyncio.create_task(run("refresh", everyone=True))
    await until(lambda: discord.asked)
    await asyncio.wait_for(run.cog.sync_loop.coro(run.cog), 10)
    assert len(discord.asked) == 1
    discord.go.set()
    await refreshing
    assert len(discord.asked) == len(set(discord.asked)) == 5  # each role was asked for once


async def test_a_refresh_waits_for_the_update_at_work_and_uses_the_settings_since(run):
    discord = SlowDiscord(run.server)
    updating = asyncio.create_task(run.cog.sync_loop.coro(run.cog))
    await until(lambda: discord.asked)
    await run("leagues", league="Legend League I", role=run.server.roles[LEGENDS])
    refreshing = asyncio.create_task(run("refresh", everyone=True))
    also = asyncio.create_task(run("refresh", everyone=True))  # another manager, or the same one again
    await settle()
    assert len(discord.asked) == 1
    discord.go.set()
    await asyncio.gather(updating, refreshing, also)
    assert holders(run.server) == {ELDER: 1, TH18: 4, LEGENDS: 4}
    assert len(discord.asked) == len(set(discord.asked)) == 9


async def test_a_refresh_that_fails_says_so_and_the_next_one_works(run, monkeypatch):
    works = run.cog.sync_guild

    async def fails(guild):
        raise RuntimeError("database")

    monkeypatch.setattr(run.cog, "sync_guild", fails)
    with pytest.raises(RuntimeError):
        await run("refresh", everyone=True)
    monkeypatch.setattr(run.cog, "sync_guild", works)
    assert (await run("refresh", everyone=True)).startswith("✅ Everyone is up to date.")


async def test_a_refresh_that_fails_after_the_answer_is_logged(run, monkeypatch, caplog):
    monkeypatch.setattr(cog_mod, "ANSWER_WITHIN", 0.01)
    go = asyncio.Event()

    async def fails(guild):
        await go.wait()
        raise RuntimeError("database")

    monkeypatch.setattr(run.cog, "sync_guild", fails)
    await asyncio.wait_for(run("refresh", everyone=True), 5)
    go.set()
    await until(lambda: "Autorole refresh failed for guild 1" in caplog.text)
