from datetime import datetime, timedelta
from types import SimpleNamespace as NS

import discord
import pytest

from clashhero.cogs import autoroles as cog_mod
from clashhero.events import WarStateChanged
from clashhero.repos import autoroles as repo
from clashhero.repos.autoroles import Account, Mapping
from clashhero.utils.resolve import ResolveError


def acc(
    tag="#A",
    clan="#C",
    role="member",
    th=16,
    league="Legend League",
    trophies=5300,
    verified=False,
    default=False,
    bh=10,
    bleague=None,
    name="Alice",
):
    return Account(tag, name, verified, default, clan, role, th, bh, trophies, league, bleague)


MAPS = [
    Mapping("clan_role", "#C", "leader", 1),
    Mapping("clan_role", "#C", "member", 2),
    Mapping("clan_role", "#C", "everyone", 3),
    Mapping("town_hall", "", "16", 16),
    Mapping("league", "", "legend league", 20),
    Mapping("trophy_band", "", "5250-5499", 21),
    Mapping("builder_hall", "", "10", 30),
    Mapping("family", "", "family", 40),
    Mapping("family", "", "guest", 41),
    Mapping("family", "", "exclusive", 42),
    Mapping("family", "", "verified", 43),
    Mapping("family", "", "linked", 44),
    Mapping("family", "", "leaders", 45),
    Mapping("war", "#C", "war", 99),
]


def test_family_member_roles():
    roles = repo.desired_roles([acc()], {"#C"}, MAPS)
    assert roles == {2, 3, 16, 20, 21, 30, 40, 42, 44}


def test_guest_gets_no_th_unless_allowed():
    a = acc(clan="#OTHER")
    assert repo.desired_roles([a], {"#C"}, MAPS) == {41, 44}
    assert 16 in repo.desired_roles([a], {"#C"}, MAPS, allow_non_family=True)


def test_leader_verified_and_mixed_accounts():
    accounts = [acc(role="leader", verified=True), acc(tag="#B", clan=None)]
    roles = repo.desired_roles(accounts, {"#C"}, MAPS)
    assert {1, 3, 40, 43, 44, 45} <= roles
    assert 42 not in roles  # not every account is in the family


def test_only_verified_clan_roles():
    roles = repo.desired_roles([acc()], {"#C"}, MAPS, only_verified_clan_roles=True)
    assert 2 not in roles and 3 not in roles


def test_family_leaders_are_verified_when_the_setting_is_on():
    """The setting is there to keep the leaders' channels for people who proved who they are."""
    leader = acc(role="leader")
    assert 45 in repo.desired_roles([leader], {"#C"}, MAPS)
    assert 45 not in repo.desired_roles([leader], {"#C"}, MAPS, only_verified_clan_roles=True)
    # Their verified account in the family counts, not another one that isn't a leader's.
    proven = acc(role="coLeader", verified=True)
    assert 45 in repo.desired_roles([leader, proven], {"#C"}, MAPS, only_verified_clan_roles=True)
    other = acc(tag="#B", verified=True)
    assert 45 not in repo.desired_roles([leader, other], {"#C"}, MAPS, only_verified_clan_roles=True)


def test_no_accounts_no_roles():
    assert repo.desired_roles([], {"#C"}, MAPS) == set()


def test_role_diff_only_removes_managed():
    managed = repo.managed_roles(MAPS)
    assert 99 not in managed
    add, remove = repo.role_diff({2, 500, 99}, {3}, managed)
    assert add == {3} and remove == {2}


def test_pick_account():
    a = acc(tag="#A", th=14, default=True)
    b = acc(tag="#B", th=16)
    c = acc(tag="#X", th=17, clan="#OTHER")
    assert repo.pick_account([a, b, c], {"#C"}, "default") == (a, True)
    assert repo.pick_account([a, b, c], {"#C"}, "best") == (b, True)
    assert repo.pick_account([c], {"#C"}, "best") == (c, False)
    assert repo.pick_account([], {"#C"}) == (None, False)


def test_format_nickname():
    nick = repo.format_nickname("{NAME} | {ALIAS} {ROLE}", name="Alice", alias="AH", role="coLeader")
    assert nick == "Alice | AH Co-Lead"
    assert repo.format_nickname("{TH} {NAME}", name="Bob", th=16) == "16 Bob"
    long = repo.format_nickname("{NAME} {DISCORD}", name="A" * 30, discord="discorduser")
    assert len(long) <= 32
    assert repo.format_nickname("{NAME} | {ALIAS}", name="Solo") == "Solo"


def test_validate_format():
    assert repo.validate_format("{NAME} | {CLAN}", family=True) is None
    assert "include" in repo.validate_format("{TH}", family=True)
    assert "Non-family" in repo.validate_format("{NAME} {ALIAS}", family=False)
    assert "Unknown" in repo.validate_format("{NAME} {FOO}", family=True)


def test_parse_band():
    assert repo.parse_band("5200-5249") == (5200, 5249)
    assert repo.parse_band("x") is None


async def test_storage(db):
    await db.add_guild_clan(1, "#C")
    await repo.set_mapping(db, 1, "town_hall", "", "16", 5)
    await repo.set_mapping(db, 1, "town_hall", "", "16", 6)
    await repo.set_mapping(db, 1, "war", "#C", "war", 7)
    rows = await repo.get_mappings(db, 1)
    assert [(r["kind"], r["role_id"]) for r in rows] == [("town_hall", 6), ("war", 7)]
    assert len(await repo.guilds_with_war_role(db, "#C")) == 1
    assert await repo.delete_kind(db, 1, "town_hall") == 1
    await repo.set_mapping(db, 1, "war", "#C", "war", None)
    assert await repo.get_mappings(db, 1) == []

    s = await repo.get_settings(db, 1)
    assert s["auto_update"] == 1
    await repo.update_settings(db, 1, removal_delay_hours=5, nick_enabled=None)
    assert (await repo.get_settings(db, 1))["removal_delay_hours"] == 5


# ------------------------------------------------------------------ a made-up server


MEMBER, ELDER, INTEGRATION, OWN, LEADER, CO_LEADER = 50, 51, 52, 60, 70, 71


class ServerRole(discord.Role):
    __slots__ = ()

    @property
    def members(self):
        return [m for m in self.guild.members if self in m.roles]


class Person:
    """``refused``: what Discord answers to every change, after the first ``taken`` of them."""

    def __init__(self, user_id, server, *role_ids, bot=False, refused=None, taken=0):
        self.id, self.guild, self.bot, self.refused, self.taken = user_id, server, bot, refused, taken
        self.mention = f"<@{user_id}>"
        self.roles = [server.get_role(rid) for rid in role_ids]
        self.nick, self.name, self.global_name = None, "alex", None

    @property
    def top_role(self):
        return max([self.guild.get_role(1), *self.roles])

    def _ask_discord(self):
        if self.refused is not None and self.taken <= 0:
            raise self.refused
        self.taken -= 1

    # One request to Discord for each role, as discord.py does it.
    async def add_roles(self, *roles, reason=None):
        for role in roles:
            self._ask_discord()
            self.roles = [r for r in self.roles if r != role] + [role]

    async def remove_roles(self, *roles, reason=None):
        for role in roles:
            self._ask_discord()
            self.roles = [r for r in self.roles if r != role]

    async def edit(self, *, nick, reason=None):
        self._ask_discord()
        self.nick = nick


class Server:
    """Server 1, its roles from the lowest to the highest: @everyone, Member, Elder, another
    bot's own role, ClashHero's own role, Leader and Co-Leader (both above ClashHero's)."""

    def __init__(self, *, manage_roles=True, manage_nicknames=True):
        self.id, self.owner_id, self.members = 1, 5, []
        ids = (1, MEMBER, ELDER, INTEGRATION, OWN, LEADER, CO_LEADER)
        self.roles = {
            rid: ServerRole(
                guild=self,
                state=None,
                data={"id": rid, "name": f"role {rid}", "position": n, "managed": rid in (INTEGRATION, OWN)},
            )
            for n, rid in enumerate(ids)
        }
        permissions = discord.Permissions(manage_roles=manage_roles, manage_nicknames=manage_nicknames)
        self.me = NS(id=999, top_role=self.roles[OWN], guild_permissions=permissions)

    def get_role(self, rid):
        return self.roles.get(rid)

    def get_member(self, uid):
        return next((m for m in self.members if m.id == uid), None)

    def add(self, user_id, *role_ids, **kw):
        self.members.append(Person(user_id, self, *role_ids, **kw))
        return self.members[-1]


def role_ids(member):
    return sorted(r.id for r in member.roles)


async def test_war_role_follows_only_the_latest_war(db):
    from types import SimpleNamespace as NS

    from clashhero.cogs.autoroles import Autoroles
    from clashhero.events import WarStateChanged

    async def war(prep, state):
        war_id = await db.execute(
            "INSERT INTO wars (clan_tag, preparation_start, war_type, state) VALUES ('#C', ?, 'random', ?)",
            (prep, state),
        )
        await db.execute(
            "INSERT INTO war_members (war_id, player_tag, name, is_opponent) VALUES (?, '#A', 'Alice', 0)",
            (war_id,),
        )
        return dict(await db.fetchone("SELECT * FROM wars WHERE id = ?", (war_id,)))

    await db.add_guild_clan(1, "#C")
    await repo.set_mapping(db, 1, "war", "#C", "war", MEMBER)
    await db.link_player("#A", 10)
    server = Server()
    alice = server.add(10, MEMBER)
    cog = Autoroles(NS(db=db, get_guild=lambda gid: server))
    old = await war("2026-11-28T10:00:00+00:00", "warEnded")
    current = await war("2026-12-03T10:00:00+00:00", "inWar")
    # The earlier war's end, found late (the bot missed it), after the current war began.
    await cog.on_clash_war_state(WarStateChanged("#C", old, "inWar", "warEnded"))
    assert role_ids(alice) == [MEMBER]  # Alice is in the current war's lineup: she keeps the role
    await cog.on_clash_war_state(WarStateChanged("#C", {**current, "state": "warEnded"}, "inWar", "warEnded"))
    assert role_ids(alice) == []


async def test_pending_removals(db):
    await repo.schedule_removal(db, 1, 10, 5, "2026-01-02T00:00:00")
    assert await repo.due_removals(db, 1, 10, "2026-01-01T00:00:00") == set()
    assert await repo.due_removals(db, 1, 10, "2026-01-03T00:00:00") == {5}
    await repo.cancel_removals(db, 1, 10, [5])
    assert await repo.due_removals(db, 1, 10, "2026-01-03T00:00:00") == set()


async def test_accounts_by_user(db):
    await db.link_player("#A", 10, verified=True)
    await db.link_player("#B", 10)
    await db.execute(
        "INSERT INTO players (player_tag, name, town_hall, clan_tag, clan_role, updated_at) "
        "VALUES ('#A', 'Alice', 16, '#C', 'leader', 'x')"
    )
    out = await repo.accounts_by_user(db, [10])
    accounts = out[10]
    assert [a.tag for a in accounts] == ["#A", "#B"]
    assert accounts[0].verified and accounts[0].is_default and accounts[0].clan_role == "leader"
    assert accounts[1].name == "#B" and accounts[1].town_hall == 0
    assert await repo.accounts_by_user(db, []) == {}


async def test_accounts_of_more_people_than_one_question_takes(db):
    """A role that a very big server gives everybody has more holders than SQLite takes at once."""
    for user_id in (0, 39_999):
        await db.link_player(f"#A{user_id}", user_id)
    assert sorted(await repo.accounts_by_user(db, range(40_000))) == [0, 39_999]


def test_settings_read_like_sentences():
    s = {
        "auto_update": 1,
        "removal_delay_hours": 24,
        "allow_not_linked": 0,
        "allow_non_family": 0,
        "only_verified_clan_roles": 1,
    }
    assert cog_mod.settings_lines(s) == [
        "Take away a role that no longer fits: **after 24 hours**",
        "People without a linked account keep their roles: **off**",
        "Town Hall and league roles also for accounts outside your clans: **off**",
        "Clan and family leader roles only for verified accounts: **on**",
    ]
    assert cog_mod.settings_lines(s | {"removal_delay_hours": 0})[0].endswith("**at once**")
    assert cog_mod.settings_lines(s | {"removal_delay_hours": 1})[0].endswith("**after 1 hour**")
    assert cog_mod.update_line(s) == "✅ Roles update by themselves every 10 minutes."
    assert cog_mod.update_line(s | {"auto_update": 0}) == (
        "⚠️ Updates are off: roles only change when somebody links an account or you run "
        "`/autorole refresh everyone:True`. To switch them on: `/autorole config auto_update:True`"
    )


def test_autorole_result_text():
    from clashhero.cogs.autoroles import sync_text

    assert sync_text(2, 1) == "Roles synced.\n▲ **2** added · ▼ **1** removed"
    assert (
        sync_text(0, 0, "<@1>", True)
        == "Roles synced for <@1>.\n▲ **0** added · ▼ **0** removed · nickname updated"
    )


def test_autorole_list_lines(monkeypatch):
    from clashhero.cogs.autoroles import _mapping_order, mapping_line
    from clashhero.services.emojis import EMOJIS

    monkeypatch.setattr(EMOJIS, "_by_name", {"th16": "<:th16:1>", "lt_crystal_league_ii": "<:lt_c2:2>"})
    names = {"#C": "Alpha"}

    def lines(*maps):
        return [mapping_line(m, names) for m in sorted(maps, key=_mapping_order)]

    assert lines(
        Mapping("town_hall", "", "9", 1), Mapping("town_hall", "", "16", 2), Mapping("town_hall", "", "10", 3)
    ) == [
        "<:th16:1>**16** → <@&2>",
        "TH **10** → <@&3>",
        "TH **9** → <@&1>",
    ]
    assert lines(Mapping("clan_role", "#C", "member", 1), Mapping("clan_role", "#C", "coLeader", 2)) == [
        "**Alpha** · Co-Leader → <@&2>",
        "**Alpha** · Member → <@&1>",
    ]
    assert lines(Mapping("clan_role", "#GONE", "everyone", 4)) == ["**#GONE** · Everyone → <@&4>"]
    assert (
        mapping_line(Mapping("league", "", "crystal league ii", 5), names)
        == "<:lt_c2:2> **Crystal League II** → <@&5>"
    )
    assert mapping_line(Mapping("trophy_band", "", "5200-5249", 6), names) == "🏆 **5,200–5,249** → <@&6>"
    assert mapping_line(Mapping("builder_hall", "", "10", 7), names) == "BH **10** → <@&7>"
    assert mapping_line(Mapping("family", "", "linked", 8), names) == "**Account linked** → <@&8>"
    assert mapping_line(Mapping("war", "#C", "war", 9), names) == "⚔️ **Alpha** → <@&9>"


# ------------------------------------------------------------------ instant updates on clan changes


async def clan_world(db, *, auto_update=True):
    """A server tracking #C, giving role 50 to every member and 51 to its leader; Alex (user 10)
    linked #A. The clan read stores a member's clan and rank before announcing the change."""
    from clashhero.cogs.autoroles import Autoroles

    await db.add_guild_clan(1, "#C")
    await repo.set_mapping(db, 1, "clan_role", "#C", "everyone", 50)
    await repo.set_mapping(db, 1, "clan_role", "#C", "leader", 51)
    await repo.update_settings(db, 1, auto_update=int(auto_update))
    await db.link_player("#A", 10)
    server = Server()
    alex, _ = server.add(10), server.add(20)
    return Autoroles(NS(db=db, guilds=[server], get_guild=lambda gid: server)), alex


async def store_player(db, clan=None, role=None):
    await db.execute(
        "INSERT INTO players (player_tag, name, town_hall, clan_tag, clan_role, updated_at) "
        "VALUES ('#A', 'Alex', 16, ?, ?, 'x') ON CONFLICT (player_tag) DO UPDATE SET "
        "clan_tag = excluded.clan_tag, clan_role = excluded.clan_role",
        (clan, role),
    )


def snap(tag="#A", role="member"):
    from clashhero.services.snapshots import MemberSnap

    return MemberSnap(tag, "Alex", role, 16, 5000, None, 0, 0)


async def test_joining_leaving_and_promotion_update_roles_at_once(db):
    from clashhero.events import MemberJoined, MemberLeft, RoleChanged

    cog, alex = await clan_world(db)
    await store_player(db, "#C", "member")
    await cog.on_clash_member_join(MemberJoined("#C", "Clan", snap(), 30))
    assert role_ids(alex) == [50]  # not ten minutes later at the next full sync
    await store_player(db, "#C", "leader")
    await cog.on_clash_role_change(RoleChanged("#C", "Clan", "#A", "Alex", "member", "leader"))
    assert role_ids(alex) == [50, 51]
    await store_player(db, None, None)
    await cog.on_clash_member_leave(MemberLeft("#C", "Clan", snap(role="leader"), 29))
    assert role_ids(alex) == []


async def test_clan_changes_leave_others_alone(db):
    from clashhero.events import MemberJoined

    # Auto-update off: only the full sync or /autorole refresh change roles.
    cog, alex = await clan_world(db, auto_update=False)
    await store_player(db, "#C", "member")
    await cog.on_clash_member_join(MemberJoined("#C", "Clan", snap(), 30))
    assert role_ids(alex) == []
    # A player nobody linked: nothing to do, and no error.
    cog, alex = await clan_world(db)
    await cog.on_clash_member_join(MemberJoined("#C", "Clan", snap(tag="#UNLINKED"), 31))
    assert role_ids(alex) == []


# ------------------------------------------------------------------ setting roles up


CLAN = "#C2Y"


class RoleCommands:
    """Runs /autorole commands ("nickname config": a /nickname one) as the owner of ``server``
    (which has the clan) and keeps the answers' texts, and the last answer's embeds."""

    def __init__(self, db, server):
        self.db, self.server, self.answers, self.embeds = db, server, [], []
        self.cog = cog_mod.Autoroles(NS(db=db, guilds=[server], get_guild=lambda gid: server))

    async def __call__(self, command, **options):
        await self.db.add_guild_clan(1, CLAN)

        async def answer(embed=None, embeds=(), **kw):
            self.embeds = [embed] if embed else list(embeds)
            self.answers += [e.description for e in self.embeds]

        async def defer(**kw):
            pass

        interaction = NS(
            client=NS(db=self.db),
            guild=self.server,
            guild_id=1,
            channel_id=None,
            user=Person(5, self.server),
            response=NS(send_message=answer, defer=defer, is_done=lambda: False),
            followup=NS(send=answer),
        )
        *group, name = command.split()
        commands = self.cog.nickname if group else self.cog.autorole
        await commands.get_command(name).callback(self.cog, interaction, **options)
        return self.answers[-1]


# Every /autorole command that takes a role: (command, the option with the role, other options).
ROLE_OPTIONS = [
    ("clan-roles", "leader", {"clan": CLAN}),
    ("town-hall", "role", {"level": 18}),
    ("builder-hall", "role", {"level": 10}),
    ("leagues", "role", {"league": "Legend League I"}),
    ("leagues", "role", {"min_trophies": 5000, "max_trophies": 5200}),
    ("builder-leagues", "role", {"league": "Emerald League I"}),
    ("family", "family_role", {}),
    ("wars", "role", {"clan": CLAN}),
]


@pytest.mark.parametrize(("command", "option", "others"), ROLE_OPTIONS)
async def test_a_role_above_the_bots_own_is_refused(db, command, option, others):
    server = Server()
    with pytest.raises(ResolveError) as e:
        await RoleCommands(db, server)(command, **{option: server.roles[LEADER]}, **others)
    assert str(e.value) == (
        "I can't give <@&70>: it's above my own role <@&60>. Move my role above it in Server Settings, "
        "Roles, then try again."
    )
    assert await repo.get_mappings(db, 1) == []


@pytest.mark.parametrize(("role_id", "name"), [(1, "@everyone"), (INTEGRATION, "<@&52>"), (OWN, "<@&60>")])
async def test_a_role_nobody_can_be_given_is_refused(db, role_id, name):
    server = Server()
    with pytest.raises(ResolveError) as e:
        await RoleCommands(db, server)("town-hall", level=18, role=server.roles[role_id])
    assert str(e.value) == f"{name} can't be given to people. Pick another role."
    assert await repo.get_mappings(db, 1) == []


async def test_a_role_is_refused_without_the_permission_to_give_it(db):
    server = Server(manage_roles=False)
    with pytest.raises(ResolveError) as e:
        await RoleCommands(db, server)("town-hall", level=18, role=server.roles[MEMBER])
    assert str(e.value) == "I need the Manage Roles permission to give roles."
    assert await repo.get_mappings(db, 1) == []


async def test_one_bad_role_of_several_saves_none(db):
    server = Server()
    roles = {"member": MEMBER, "leader": LEADER, "co_leader": CO_LEADER, "everyone": 1}
    with pytest.raises(ResolveError) as e:
        await RoleCommands(db, server)(
            "clan-roles", clan=CLAN, **{k: server.roles[rid] for k, rid in roles.items()}
        )
    assert str(e.value).split("\n") == [
        "@everyone can't be given to people. Pick another role.",
        "I can't give <@&70>, <@&71>: they're above my own role <@&60>. Move my role above them in "
        "Server Settings, Roles, then try again.",
    ]
    assert await repo.get_mappings(db, 1) == []


@pytest.mark.parametrize(("command", "option", "others"), ROLE_OPTIONS)
async def test_a_role_the_bot_can_give_is_saved(db, command, option, others):
    server = Server()
    answer = await RoleCommands(db, server)(command, **{option: server.roles[MEMBER]}, **others)
    assert answer.startswith("✅ ")
    assert [m["role_id"] for m in await repo.get_mappings(db, 1)] == [MEMBER]


MOVED = (
    "⚠️ I can't give <@&50>: it's above my own role <@&60>. Move my role above it in Server Settings, "
    "Roles, then try again."
)


@pytest.fixture
def as_manager(monkeypatch):
    async def allowed(interaction, scope="bot"):
        return None

    monkeypatch.setattr(cog_mod, "require", allowed)


@pytest.mark.parametrize(
    ("command", "options"), [("refresh", {"everyone": True}), ("refresh", {}), ("list", {})]
)
async def test_a_role_moved_above_the_bots_own_later_is_named(db, as_manager, command, options):
    server = Server()
    run = RoleCommands(db, server)
    await run("wars", clan=CLAN, role=server.roles[MEMBER])
    await run("town-hall", level=18, role=server.roles[ELDER])
    assert "can't" not in (await run(command, **options) or "")
    server.roles[MEMBER].position = 20
    assert (await run(command, **options)).split("\n")[-1] == MOVED


@pytest.mark.parametrize(
    ("command", "options"), [("refresh", {"everyone": True}), ("refresh", {}), ("list", {})]
)
async def test_without_autoroles_the_answer_says_how_to_start(db, as_manager, command, options):
    start = "No autoroles yet. Start with `/autorole clan-roles` or `/autorole town-hall`."
    run = RoleCommands(db, Server())
    if command == "refresh":  # "0 added" would look as if it had worked
        with pytest.raises(ResolveError) as said:
            await run(command, **options)
        assert str(said.value) == start
    else:
        assert await run(command) == start


async def test_everyone_saved_as_a_role_earlier_is_left_alone(db):
    """It could be picked before; Discord refuses to take it from anybody."""
    server = Server()
    person = server.add(10, 1, MEMBER)
    await repo.set_mapping(db, 1, "town_hall", "", "18", 1)
    await repo.set_mapping(db, 1, "family", "", "family", MEMBER)
    await RoleCommands(db, server).cog.sync_guild(server)
    assert role_ids(person) == [1]


# ------------------------------------------------------------------ who loses a role just set up

REFRESH = "`/autorole refresh everyone:True`"


async def role_world(db, **settings):
    """Two people without a linked account have @Member, one with a link and a bot have it too."""
    server = Server()
    for user_id in (10, 11, 12):
        server.add(user_id, MEMBER)
    server.add(13, MEMBER, bot=True)
    await db.link_player("#A", 12)
    if settings:
        await repo.update_settings(db, 1, **settings)
    return server, RoleCommands(db, server)


@pytest.mark.parametrize(("command", "option", "others"), ROLE_OPTIONS[:-1])
async def test_setting_a_role_up_says_who_will_lose_it(db, command, option, others):
    """How many exactly, for every kind and setting: tests/test_autorole_counts.py."""
    server, run = await role_world(db)
    answer = await run(command, **{option: server.roles[MEMBER]}, **others)
    assert answer.split("\n\n")[1].split("\n") == [
        "⚠️ People who lose a role within 10 minutes:",
        "<@&50> **3** of 3",
        "**2** have no linked account. To let them keep theirs: `/autorole config allow_not_linked:True`",
    ]


@pytest.mark.parametrize(
    ("settings", "when"),
    [
        ({"removal_delay_hours": 24}, "after **24h**"),
        ({"auto_update": 0}, f"at the next {REFRESH}"),
        (
            {"auto_update": 0, "removal_delay_hours": 24},
            f"when you run {REFRESH} twice, at least **24h** apart",
        ),
    ],
)
async def test_the_warning_says_when_they_lose_it(db, settings, when):
    server, run = await role_world(db, **settings)
    answer = await run("town-hall", level=18, role=server.roles[MEMBER])
    assert f"\n\n⚠️ People who lose a role {when}:\n" in answer


class Tomorrow(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime.now(tz) + timedelta(hours=24)


async def test_with_a_delay_and_no_auto_update_the_second_refresh_takes_the_role(db, monkeypatch, as_manager):
    server, run = await role_world(db, auto_update=0, removal_delay_hours=24)
    await run("town-hall", level=18, role=server.roles[MEMBER])
    await run("refresh", everyone=True)
    assert role_ids(server.get_member(10)) == [MEMBER]
    monkeypatch.setattr(cog_mod, "datetime", Tomorrow)
    await run("refresh", everyone=True)
    assert role_ids(server.get_member(10)) == []


async def test_people_who_keep_their_role_without_a_link_arent_counted(db):
    server, run = await role_world(db, allow_not_linked=1)
    answer = await run("town-hall", level=18, role=server.roles[MEMBER])
    # The one with a link has another Town Hall and loses it all the same.
    assert answer.split("\n\n")[1:] == ["⚠️ People who lose a role within 10 minutes:\n<@&50> **1** of 3"]


async def test_no_warning_when_nobody_has_the_role(db):
    server, run = await role_world(db)
    assert "⚠️" not in await run("town-hall", level=18, role=server.roles[ELDER])


@pytest.mark.parametrize(
    ("command", "options", "label"),
    [
        ("town-hall", {"level": 18}, "TH **18**"),
        ("builder-hall", {"level": 10}, "BH **10**"),
        ("leagues", {"league": "Titan League 25"}, "Titan League 25"),
        ("builder-leagues", {"league": "Emerald League I"}, "Emerald League I"),
    ],
)
async def test_taking_off_a_role_that_isnt_set_up_says_so(db, command, options, label):
    with pytest.raises(ResolveError) as e:
        await RoleCommands(db, Server())(command, **options)
    assert str(e.value) == f"There was no role for {label}."


@pytest.mark.parametrize(
    ("command", "options", "answer"),
    [
        ("clan-roles", {"clan": CLAN}, "Nothing changed. Pick at least one role."),
        ("family", {}, "Nothing changed. Pick at least one role."),
        ("config", {}, "Nothing changed. Fill in at least one option."),
    ],
)
async def test_a_command_without_options_doesnt_claim_to_have_saved(db, command, options, answer):
    with pytest.raises(ResolveError) as e:
        await RoleCommands(db, Server())(command, **options)
    assert str(e.value).split("\n\n")[0] == answer


async def test_the_settings_are_shown_when_they_are_saved(db):
    answer = await RoleCommands(db, Server())("config", removal_delay_hours=24, only_verified=True)
    s = await repo.get_settings(db, 1)
    assert (s["removal_delay_hours"], s["only_verified_clan_roles"]) == (24, 1)
    assert answer.split("\n") == [
        "✅ Autorole settings saved.",
        "",
        cog_mod.update_line(s),
        *cog_mod.settings_lines(s),
    ]


async def test_only_verified_alone_doesnt_claim_to_have_changed_the_clans_roles(db):
    answer = await RoleCommands(db, Server())("clan-roles", clan=CLAN, only_verified=True)
    assert answer.split("\n\n")[0] == (
        "✅ Clan and family leader roles only for verified accounts: **on**. This counts for every clan here."
    )


async def test_family_roles_are_named_as_in_the_list(db):
    server = Server()
    roles = {"family_role": server.roles[MEMBER], "family_leaders_role": server.roles[ELDER]}
    answer = await RoleCommands(db, server)("family", **roles)
    assert answer == "✅ Family roles updated: Family, Family leaders."


async def test_the_warning_names_each_role_once(db):
    server, run = await role_world(db)
    server.add(14, ELDER)
    server.roles[LEADER].position = 0  # below the bot's own role
    server.add(15, LEADER)
    roles = {"leader": LEADER, "elder": ELDER, "member": MEMBER, "everyone": MEMBER}
    answer = await run("clan-roles", clan=CLAN, **{k: server.roles[rid] for k, rid in roles.items()})
    assert answer.split("\n\n")[1].split("\n")[1:4] == [
        "<@&50> **3** of 3",
        "<@&51> **1** of 1",
        "<@&70> **1** of 1",
    ]


async def test_the_people_warned_about_are_the_ones_who_lose_the_role(db):
    server, run = await role_world(db)
    await run("family", guest_role=server.roles[MEMBER])
    await run.cog.sync_guild(server)
    assert [m.id for m in server.members if role_ids(m) == [MEMBER]] == [12, 13]


@pytest.mark.parametrize(
    ("auto_update", "text"),
    [
        (1, f"Roles update by themselves every 10 minutes; {REFRESH} does it now."),
        (0, f"Auto update is off: run {REFRESH} to apply them."),
    ],
)
async def test_clan_roles_says_when_they_are_given(db, auto_update, text):
    await repo.update_settings(db, 1, auto_update=auto_update)
    server = Server()
    answer = await RoleCommands(db, server)("clan-roles", clan=CLAN, member=server.roles[MEMBER])
    assert answer == f"✅ Clan roles updated for `{CLAN}`.\n\n{text}"


async def test_the_refresh_the_answer_names_gives_everybody_their_role(db, as_manager):
    server, _ = await three_members(db)
    for m in server.members:
        m.refused = None
    await db.execute("UPDATE players SET clan_tag = ?", (CLAN,))
    await repo.update_settings(db, 1, auto_update=0)
    run = RoleCommands(db, server)
    assert REFRESH in await run("clan-roles", clan=CLAN, everyone=server.roles[MEMBER])
    await run("refresh", everyone=True)
    assert [role_ids(m) for m in server.members] == [[MEMBER]] * 3


async def test_a_war_role_says_who_will_lose_it(db):
    server, run = await role_world(db)
    assert await run("wars", clan=CLAN, role=server.roles[MEMBER]) == (
        f"✅ War role for `{CLAN}` → <@&50>. People with <@&50> who aren't in the lineup lose it when the "
        "next war starts."
    )
    assert await run("wars", clan=CLAN) == f"✅ War role for `{CLAN}` → removed."


# ------------------------------------------------------------------ one member's trouble


def left_the_server():
    """What Discord answers when somebody left in the middle of the round."""
    return discord.NotFound(NS(status=404, reason="Not Found"), "Unknown Member")


async def three_members(db):
    """Users 10, 11 and 12, each with a linked account in the clan; Discord refuses every change
    to the first."""
    server = Server()
    server.add(10, refused=left_the_server())
    server.add(11)
    server.add(12)
    await db.add_guild_clan(1, "#C")
    for user_id in (10, 11, 12):
        await db.link_player(f"#A{user_id}", user_id)
        await db.execute(
            "INSERT INTO players (player_tag, name, town_hall, clan_tag, updated_at) "
            "VALUES (?, ?, 18, '#C', 'x')",
            (f"#A{user_id}", f"Player {user_id}"),
        )
    return server, cog_mod.Autoroles(NS(db=db, get_guild=lambda gid: server))


async def test_one_member_discord_refuses_doesnt_stop_the_roles_of_the_others(db, caplog):
    server, cog = await three_members(db)
    await repo.set_mapping(db, 1, "town_hall", "", "18", MEMBER)
    with caplog.at_level("INFO"):
        result = await cog.sync_guild(server)
    assert [role_ids(m) for m in server.members] == [[], [MEMBER], [MEMBER]]
    assert result.added == 2
    assert "Couldn't change the roles of member 10 in server 1" in caplog.text
    assert "alex" not in caplog.text  # ids, no names


async def test_one_member_discord_refuses_doesnt_stop_the_nicknames_of_the_others(db, caplog):
    server, cog = await three_members(db)
    await repo.update_settings(db, 1, nick_enabled=1, family_format="{NAME}")
    with caplog.at_level("INFO"):
        await cog.sync_guild(server)
    assert [m.nick for m in server.members] == [None, "Player 11", "Player 12"]
    assert "Couldn't set the nickname of member 10 in server 1" in caplog.text


def server_error():
    """What discord.py raises when Discord itself has trouble."""
    return discord.DiscordServerError(NS(status=503, reason="Service Unavailable"), "")


@pytest.mark.parametrize("refused", [left_the_server(), server_error()])
async def test_refresh_says_when_discord_refused_the_person(db, as_manager, refused):
    server, _ = await three_members(db)
    await repo.set_mapping(db, 1, "town_hall", "", "18", MEMBER)
    mia = server.get_member(10)
    mia.refused = refused
    assert await RoleCommands(db, server)("refresh", user=mia) == (
        "❌ Discord refused the change for <@10>. Try again in a few minutes."
    )


async def test_refresh_says_when_discord_refused_the_nickname(db, as_manager):
    server, _ = await three_members(db)
    await repo.update_settings(db, 1, nick_enabled=1, family_format="{NAME}")
    assert await RoleCommands(db, server)("refresh", user=server.get_member(10)) == (
        "❌ Discord refused the change for <@10>. Try again in a few minutes."
    )


async def test_refresh_counts_what_went_through_before_discord_refused(db, as_manager):
    server, _ = await three_members(db)
    await repo.set_mapping(db, 1, "town_hall", "", "18", MEMBER)
    await repo.set_mapping(db, 1, "family", "", "family", ELDER)
    mia = server.get_member(10)
    mia.taken = 1
    answer = await RoleCommands(db, server)("refresh", user=mia)
    assert answer.split("\n") == [
        "❌ Discord refused the change for <@10>. Try again in a few minutes.",
        "▲ **1** added · ▼ **0** removed",
    ]
    assert len(role_ids(mia)) == 1


async def test_refreshing_everyone_says_how_many_discord_refused(db, as_manager):
    server, _ = await three_members(db)
    await repo.set_mapping(db, 1, "town_hall", "", "18", MEMBER)
    answer = await RoleCommands(db, server)("refresh", everyone=True)
    assert answer.split("\n") == [
        "✅ Roles synced for everyone.",
        "▲ **2** added · ▼ **0** removed",
        "⚠️ Discord refused the change for **1** person. Try again in a few minutes.",
    ]


async def test_refreshing_everyone_is_no_success_when_discord_refused_them_all(db, as_manager):
    server, _ = await three_members(db)
    await repo.set_mapping(db, 1, "town_hall", "", "18", MEMBER)
    for m in server.members:
        m.refused = server_error()
    assert await RoleCommands(db, server)("refresh", everyone=True) == (
        "❌ Discord refused the change for **3** people. Try again in a few minutes."
    )


async def a_war(db, state, *player_tags):
    """A war of clan #C with these players in the lineup, as the event about ``state``."""
    war_id = await db.execute(
        "INSERT INTO wars (clan_tag, preparation_start, war_type, state) VALUES ('#C', 'x', 'random', ?)",
        (state,),
    )
    for tag in player_tags:
        await db.execute(
            "INSERT INTO war_members (war_id, player_tag, name, is_opponent) VALUES (?, ?, 'x', 0)",
            (war_id, tag),
        )
    return WarStateChanged("#C", {"id": war_id}, "preparation", state)


@pytest.mark.parametrize(("state", "before", "after"), [("inWar", (), [MEMBER]), ("warEnded", (MEMBER,), [])])
async def test_one_member_discord_refuses_doesnt_stop_the_war_role_of_the_others(db, state, before, after):
    server, cog = await three_members(db)
    for m in server.members:
        m.roles = [server.roles[rid] for rid in before]
    await repo.set_mapping(db, 1, "war", "#C", "war", MEMBER)
    await cog.on_clash_war_state(await a_war(db, state, "#A10", "#A11", "#A12"))
    assert [role_ids(m) for m in server.members] == [list(before), after, after]


# ------------------------------------------------------------------ nicknames without the permission


NO_NICKNAMES = "I need the Manage Nicknames permission to set nicknames."


@pytest.mark.parametrize(
    ("stored", "options"),
    [
        (0, {"enabled": True}),
        (0, {"enabled": True, "family_format": "{NAME} | {TH}"}),
        (1, {"family_format": "{NAME} | {TH}"}),
        (1, {"family_format": "none"}),
    ],
)
async def test_nicknames_are_refused_without_the_permission_to_set_them(db, stored, options):
    await repo.update_settings(db, 1, nick_enabled=stored, family_format="{NAME}")
    with pytest.raises(ResolveError) as e:
        await RoleCommands(db, Server(manage_nicknames=False))("nickname config", **options)
    assert str(e.value) == NO_NICKNAMES
    s = await repo.get_settings(db, 1)
    assert (s["nick_enabled"], s["family_format"]) == (stored, "{NAME}")


@pytest.mark.parametrize(
    ("permission", "options", "enabled"),
    [
        (True, {"enabled": True, "family_format": "{NAME}"}, 1),
        (False, {"enabled": False, "family_format": "{NAME}"}, 0),
        (False, {"family_format": "{NAME}"}, 0),  # nicknames stay off
    ],
)
async def test_nickname_settings_that_can_work_are_saved(db, permission, options, enabled):
    answer = await RoleCommands(db, Server(manage_nicknames=permission))("nickname config", **options)
    assert answer == "✅ Nickname settings saved. Use `/nickname preview` to check."
    s = await repo.get_settings(db, 1)
    assert (s["nick_enabled"], s["family_format"]) == (enabled, "{NAME}")


@pytest.mark.parametrize("everyone", [True, False])
async def test_refresh_says_when_the_permission_for_nicknames_is_gone(db, as_manager, everyone):
    server, _ = await three_members(db)
    server.me.guild_permissions = discord.Permissions(manage_roles=True)
    await repo.update_settings(db, 1, nick_enabled=1, family_format="{NAME}")
    options = {"everyone": True} if everyone else {"user": server.get_member(11)}
    answer = await RoleCommands(db, server)("refresh", **options)
    assert answer.split("\n")[-1] == f"⚠️ {NO_NICKNAMES}"
    assert "refused" not in answer  # nobody was asked about
    assert [m.nick for m in server.members] == [None, None, None]


# ------------------------------------------------------------------ a clan taken off the server


async def test_the_war_role_stops_with_the_clan_and_comes_back_with_it(db):
    server, cog = await three_members(db)
    await repo.set_mapping(db, 1, "war", "#C", "war", MEMBER)
    started = await a_war(db, "inWar", "#A11")
    await db.remove_guild_clan(1, "#C")
    await cog.on_clash_war_state(started)
    assert role_ids(server.get_member(11)) == []
    await db.add_guild_clan(1, "#C")
    await cog.on_clash_war_state(started)
    assert role_ids(server.get_member(11)) == [MEMBER]


async def test_the_list_marks_the_roles_of_a_removed_clan(db):
    for tag, name in ((CLAN, "Alpha"), ("#C8P", "Bravo")):
        await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES (?, ?, 'x')", (tag, name))
    # Alpha is on the server; Bravo and a clan the bot never read aren't any more.
    for tag in (CLAN, "#C8P", "#C9Q"):
        await repo.set_mapping(db, 1, "clan_role", tag, "everyone", MEMBER)
    await repo.set_mapping(db, 1, "war", "#C8P", "war", ELDER)
    run = RoleCommands(db, Server())
    await run("list")
    fields = {f.name: f.value for e in run.embeds for f in e.fields}
    assert fields["Clan roles (3)"].split("\n") == [
        "**Alpha** · Everyone → <@&50>",
        "**Bravo** (removed) · Everyone → <@&50>",
        "**#C9Q** (removed) · Everyone → <@&50>",
    ]
    assert fields["War lineup (1)"] == "⚔️ **Bravo** (removed) → <@&51>"
